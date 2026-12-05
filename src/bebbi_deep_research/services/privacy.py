"""Personal data in the service: the GLiNER client and gates of the jobs, the file pre-check, the audit record.

The rules (docs/privacy.md): the daytime card asks whether uploaded files hold personal data and reads the knowledge
bases' governance declarations (pipe); a decision for "documents only" reaches the service as `privacy.own_only` and
the research then runs without web search and MCP calls. Every job, whatever was answered, sends its searches, fetch
URLs and MCP arguments through the GLiNER gate (engine/pii.py); the report says how many were not sent.
"""

import asyncio
import json
import re
import time
from collections import Counter
from typing import Any

from dcc_backend_common.logger import get_logger

from bebbi_deep_research.engine.pii import PRECHECK_LABELS, Gliner, GlinerUnavailable, PiiGate, PiiSettings
from bebbi_deep_research.models.research import PrecheckRequest, PrivacyRequest
from bebbi_deep_research.services.report import SOURCES_HEADING
from bebbi_deep_research.utils.app_config import AppConfig

logger = get_logger(__name__)
MAX_FINDINGS_PER_FILE = 20
PRECHECK_CONCURRENCY = 4


def pii_settings(settings: AppConfig) -> PiiSettings:
    """The gate's settings from the service configuration (RA_PII_*)."""
    return PiiSettings(
        url=settings.pii_gliner_url,
        key=settings.pii_gliner_key,
        threshold=settings.pii_threshold,
        enabled=settings.pii_enabled,
        fail_closed=settings.pii_fail_closed,
        timeout=settings.pii_timeout_seconds,
        trusted_mcp=frozenset(settings.pii_trusted_mcp),
    )


def make_gate(gliner: Gliner) -> PiiGate | None:
    """A gate for one job (its own counters), or None when the check is switched off (RA_PII_ENABLED=false)."""
    return PiiGate(gliner) if gliner.settings.enabled else None


async def precheck(gliner: Gliner, request: PrecheckRequest, *, max_files: int | None = None) -> dict[str, Any]:
    """Check uploaded file texts once for persons, AHV numbers, IBANs and e-mail addresses.

    Returns ``{"status": "clean" | "found" | "unavailable", "findings": [{file, label, text}]}``. Anony-Mate
    placeholders ("[person:1]") are not findings. GLiNER down or not configured: "unavailable" (the card says so and
    lets the user choose; the gate still checks every outgoing call of the job).
    """
    files = [f for f in request.files if f.text.strip()]
    if max_files is not None:
        files = files[:max_files]
    if not files:
        return {"status": "clean", "findings": []}

    sem = asyncio.Semaphore(PRECHECK_CONCURRENCY)

    async def one(f):
        async with sem:
            return f.name, await gliner.detect_long(f.text, PRECHECK_LABELS)

    started = time.monotonic()
    try:
        results = await asyncio.gather(*(one(f) for f in files))
    except GlinerUnavailable as e:
        logger.error("pii precheck unavailable", error=str(e)[:200], files=len(files))
        return {"status": "unavailable", "findings": []}
    findings = [
        {"file": name, "label": f.label, "text": f.text[:200]}
        for name, found in results
        for f in found[:MAX_FINDINGS_PER_FILE]
    ]
    labels = Counter(f["label"] for f in findings)
    logger.info(  # never the found texts
        "pii precheck",
        files=len(files),
        chars=sum(len(f.text) for f in files),
        findings=dict(labels),
        seconds=round(time.monotonic() - started, 1),
    )
    return {"status": "found" if findings else "clean", "findings": findings}


def is_own_only(stored: str | None) -> bool:
    """Whether a stored privacy record (JSON) asks for "documents only"."""
    return bool((json.loads(stored or "null") or {}).get("own_only"))


def record(privacy: PrivacyRequest | None, prior: str | None = None) -> dict | None:
    """The stored privacy record: the request's, with `own_only` kept from the draft (a submit never relaxes it)."""
    before = json.loads(prior or "null") or {}
    if privacy is None:
        return before or None
    out = privacy.model_dump()
    if before.get("own_only"):
        out["own_only"] = True
        out["reason"] = out.get("reason") or before.get("reason", "")
    return out


def log_decision(event: str, user_id: str | None, privacy: dict | None, **ids: Any) -> None:
    """Log the user's personal-data decision (audit): who, which files, which answer, what the pre-check found.

    Found texts are not logged (they are personal data); they stay in the job's `privacy` column.
    """
    if not privacy:
        return
    logger.info(
        event,
        user_id=user_id,
        answer=privacy.get("answer"),
        files=privacy.get("files"),
        precheck=privacy.get("precheck"),
        findings=dict(Counter(f.get("label") for f in privacy.get("findings") or [])),
        continue_with_web=privacy.get("continue_with_web"),
        knowledge=[
            {k: kb.get(k) for k in ("name", "declaration", "personal_data", "used")}
            for kb in privacy.get("knowledge") or []
        ],
        own_only=privacy.get("own_only"),
        answered_at=privacy.get("at"),
        **ids,
    )


KINDS = {  # kind -> (singular, plural) in the report note
    "search": ("Suchanfrage", "Suchanfragen"),
    "fetch": ("Seitenabruf", "Seitenabrufe"),
    "mcp": ("Datenbankabfrage", "Datenbankabfragen"),
}


def _counted(counts: Counter[str] | dict[str, int]) -> str:
    parts = [f"{n} {KINDS[k][0] if n == 1 else KINDS[k][1]}" for k in KINDS if (n := counts.get(k, 0))]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " und " + parts[-1]


_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>!|~#])")


def _plain(value: str) -> str:
    """A declined value as plain text on one line: model-written, so no Markdown (link, image, citation) may render."""
    return _MD_SPECIAL.sub(r"\\\1", " ".join(value.split()))


def blocked_note(gate: PiiGate | None) -> str:
    """The report's section on what the gate did not send (German), "" when it sent everything.

    It names the declined values (the queries, URLs and database calls with personal data) so the user sees what the
    research could not ask; they come from the user's own documents and the report goes only to the user.
    """
    if gate is None:
        return ""
    lines = []
    if sum(gate.blocked.values()):
        n = sum(gate.blocked.values())
        lines.append(f"{_counted(gate.blocked)} {'wurde' if n == 1 else 'wurden'} wegen Personendaten nicht gesendet.")
    if sum(gate.unchecked.values()):
        n = sum(gate.unchecked.values())
        lines.append(
            f"{_counted(gate.unchecked)} {'wurde' if n == 1 else 'wurden'} nicht gesendet, weil die Prüfung auf "
            "Personendaten nicht verfügbar war."
        )
    if not lines:
        return ""
    note = "*Datenschutz: " + " ".join(lines) + "*"
    listed = [
        f"- {KINDS[d['kind']][0]}: «{_plain(d['value'])}» ({', '.join(d['labels'])})"
        for kind in KINDS
        for d in gate.declined
        if d["kind"] == kind
    ]
    if listed:
        note += "\n\nNicht gesendet:\n\n" + "\n".join(listed)  # a repeated value is listed once
        if gate.declined_more:
            note += f"\n- und {gate.declined_more} weitere"
    return note


def attach_blocked_note(report: str, note: str) -> str:
    """Insert `note` at the end of the report body, before `## Quellen` / `## Sources` if present.

    `services/report.py` (`split_report`, `ui_markdown`) and `services/docx_export.py` rebuild the source section from
    the `[n]` lines after `## Quellen`, so text placed after that heading would be dropped from chat and Word output.
    """
    if not note:
        return report
    matches = list(SOURCES_HEADING.finditer(report or ""))
    if matches:
        at = matches[-1].start()
        return f"{report[:at].rstrip()}\n\n{note}\n\n{report[at:]}"
    return f"{report.rstrip()}\n\n{note}\n"


def blocked_stats(gate: PiiGate | None) -> dict[str, dict[str, int]]:
    """The gate's counts for the job's stats."""
    if gate is None:
        return {}
    return {"pii_blocked": dict(gate.blocked), "pii_unchecked": dict(gate.unchecked)}
