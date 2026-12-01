"""Personal data (PII) check with GLiNER: the egress gate of a job and the pre-check of uploaded files.

A night job runs without anyone watching, so nothing it sends out can be approved by hand. Every value that leaves the
service goes through `PiiGate` first: search queries (`Tools.search`, also the plan's discovery search), the URLs of
page fetches (`Tools.fetch_meta`) and the string arguments of MCP calls (`MCPClient.call`). A value in which GLiNER
finds personal data is not sent; the caller gets `PiiBlocked`, whose text tells the model to rephrase, and the gate
counts it for the report. When GLiNER cannot be reached the gate blocks as well (fail closed, `RA_PII_FAIL_CLOSED`).

The same detector checks uploaded file texts once before a job is queued (`POST /privacy/check`, `Gliner.detect_long`).
Labels, descriptions and threshold are those of the Open WebUI hook (kdkp-open-web-ui `pii_tool_approval.py`,
`DEFAULT_TYPES`): anony-mate's long description for `person` only, short ones for the rest, all seven in one request.
"""

import asyncio
import gzip
import json
import re
import threading
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote_plus

import httpx2
from dcc_backend_common.logger import get_logger

from . import metrics

logger = get_logger(__name__)

# label -> (name shown to people, description GLiNER reads). Same as kdkp-open-web-ui pii_tool_approval.DEFAULT_TYPES.
TYPES: dict[str, tuple[str, str]] = {
    "person": (
        "Person",
        (
            "Name einer natürlichen Person, auch abgekürzt, verdreht oder fehlerhaft geschrieben: Vor- und "
            "Nachname z.B. 'Sandra Bircher', umgekehrt mit Komma z.B. 'Bircher, Sandra', abgekürzter Vorname als "
            "einzelner Buchstabe mit oder ohne Punkt plus Nachname z.B. 'R. Holzer' oder 'R Holzer', sowie "
            "Nachname allein z.B. 'gemäss Holzer'. Ein Nachname nach einer Anrede oder einem Titel ist immer zu "
            "erfassen, z.B. 'Mueller' in 'Herr Mueller', 'Holzer' in 'Frau Holzer', 'Kaeufer' in 'Frau Dr. "
            "Kaeufer', 'Bircher' in 'Herrn Bircher'. Das gilt auch ohne Vornamen und auch dann, wenn der Nachname"
            " sonst wie ein gewöhnliches Wort aussieht. Auch wenn der Name Tippfehler enthält, klein geschrieben "
            "ist oder ohne Leerzeichen am vorangehenden Wort klebt. Auch Namen in Unterschriftenblöcken und "
            "Absenderzeilen. Titel und Anreden wie Frau, Herr, Dr. gehören nicht zur Fundstelle. Keine Rollen- "
            "oder Funktionsbezeichnungen wie Klientin, Patientin, Klägerin, Gesuchstellerin, Mutter, Vater, "
            "Beistandsperson, Sachbearbeiter, auch dann nicht, wenn sie für eine bestimmte Person stehen."
        ),
    ),
    "e-mail-adresse": ("E-Mail-Adresse", "E-Mail-Adresse"),
    "telefonnummer": ("Telefonnummer", "Telefon- oder Mobilnummer"),
    "adresse": ("Adresse", "Postadresse mit Strasse und Hausnummer"),
    "ahv-nummer": ("AHV-Nummer", "Schweizer AHV-Nummer (756.xxxx.xxxx.xx)"),
    "iban": ("IBAN", "IBAN oder Kontonummer"),
    "geburtsdatum": ("Geburtsdatum", "Geburtsdatum einer Person"),
}
LABELS = {label: description for label, (_, description) in TYPES.items()}
DISPLAY = {label: name for label, (name, _) in TYPES.items()}
# what the pre-check of uploaded files looks for (documents legitimately name dates, office addresses, phone numbers)
PRECHECK_LABELS = ("person", "ahv-nummer", "iban", "e-mail-adresse")
GATE_MAX_CHARS = 20_000  # queries, URLs and tool arguments are short; a longer value is checked on its start
LONG_CHARS = 20_000  # longer texts (file pre-check) go through GLiNER's task API, so no proxy cuts the request off
# Anony-Mate's placeholders ("[person:1]", "[e-mail-adresse:2]"; anony-mate-api redact_service._redact_text): a
# pseudonymised text is full of them, and GLiNER sometimes tags one as the entity it stands for.
MAX_DECLINED = 30  # declined values the report lists per job
MAX_DECLINED_CHARS = 300
PLACEHOLDER = re.compile(r"\[[^\[\]\s:]{1,40}:\d{1,6}\]")


class GlinerUnavailable(RuntimeError):
    """GLiNER could not be asked (not configured, unreachable, error status, unexpected answer)."""


class PiiBlocked(RuntimeError):
    """An outgoing value was not sent: it contains personal data, or the check failed (fail closed).

    The message is what the model sees in place of the tool result.
    """

    def __init__(self, kind: str, labels: list[str], unavailable: bool = False):
        """`kind`: search | fetch | mcp; `labels`: display names of what was found (empty when unavailable)."""
        self.kind, self.labels, self.unavailable = kind, labels, unavailable
        if unavailable:
            text = (
                "blocked: not sent - the personal-data check is unavailable, so nothing leaves the service. "
                "Continue with the sources you have."
            )
        else:
            text = (
                f"blocked: not sent - contains personal data ({', '.join(labels)}). "
                "Rephrase without names or other personal data."
            )
        super().__init__(text)


@dataclass(frozen=True)
class Finding:
    """One entity GLiNER found: label (display name), the text, confidence."""

    label: str
    text: str
    score: float


@dataclass(frozen=True)
class PiiSettings:
    """GLiNER endpoint and the gate's rules (RA_PII_* in utils/app_config.py)."""

    url: str = ""
    key: str = ""
    threshold: float = 0.5
    enabled: bool = True
    fail_closed: bool = True
    timeout: float = 15.0
    trusted_mcp: frozenset[str] = field(default_factory=frozenset)  # MCP servers whose arguments are not checked
    task_timeout: float = 240.0  # the file pre-check through the task API (the pipe waits 300 s for the service)
    poll_seconds: float = 1.0


def strings(value: Any) -> Iterator[str]:
    """The string values in tool arguments (keys and numbers left out)."""
    if isinstance(value, str):
        if value.strip():
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from strings(item)


def url_text(url: str) -> str:
    """A URL as GLiNER reads it best: percent-decoded, separators as spaces ("hans-muster" -> "hans muster")."""
    return " ".join(re.split(r"[/_\-+=&?#:.,;]+", unquote_plus(url))).strip()


def findings_from(response: Any, threshold: float, text: str = "") -> list[Finding]:
    """GLiNER's ``{"entities": {label: [{"text", "confidence", ...}]}}`` as findings, best first, one per label/text.

    Anony-Mate placeholders are not findings: neither an entity that is or contains one, nor one whose span lies in
    one of `text` (GLiNER tags the "1" of "[ahv-nummer:1]" as an AHV number now and then).

    Raises:
        GlinerUnavailable: If the answer has no entities object.
    """
    entities = response.get("entities") if isinstance(response, dict) else None
    if not isinstance(entities, dict):
        raise GlinerUnavailable("GLiNER answered without an entities object")
    spans = [m.span() for m in PLACEHOLDER.finditer(text)]
    seen: dict[tuple[str, str], Finding] = {}
    for label, items in entities.items():
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                continue
            start, end = item.get("start"), item.get("end")
            if isinstance(start, int) and isinstance(end, int) and any(start < b and a < end for a, b in spans):
                continue
            found = item["text"].strip()
            score = item.get("confidence", 1.0)
            score = float(score) if isinstance(score, (int, float)) else 1.0
            if score < threshold or not found or PLACEHOLDER.search(found):
                continue
            name = DISPLAY.get(str(label), str(label))
            key = (name, found)
            if key not in seen or seen[key].score < score:
                seen[key] = Finding(name, found, score)
    return sorted(seen.values(), key=lambda f: -f.score)


def _encode_gzip(body: dict[str, Any]) -> bytes:
    """Serialize a GLiNER request body as gzipped UTF-8 JSON (run off the event loop for large files)."""
    return gzip.compress(json.dumps(body, ensure_ascii=False).encode())


class Gliner:
    """Client of dcc-gliner-api (the KIS GLiNER service): ``POST /extract_entities`` and its task API."""

    def __init__(self, settings: PiiSettings, transport: Any = None):
        """`transport`: an httpx2 transport for tests (MockTransport serves both the sync and the async client)."""
        self.settings, self.transport = settings, transport

    @property
    def configured(self) -> bool:
        """Whether a GLiNER URL is set."""
        return bool(self.settings.url)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.key}"} if self.settings.key else {}

    def _body(self, text: str, labels: Iterable[str] | None) -> dict:
        wanted = {k: LABELS[k] for k in labels} if labels is not None else LABELS
        return {"text": text, "entity_types": wanted, "threshold": self.settings.threshold, "include_confidence": True}

    def _client_kwargs(self) -> dict:
        return {"timeout": self.settings.timeout, **({"transport": self.transport} if self.transport else {})}

    def _answer(self, r) -> Any:
        if r.status_code not in (200, 202):  # 202: a task accepted
            raise GlinerUnavailable(f"GLiNER HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise GlinerUnavailable("GLiNER answered no JSON") from e

    def _dict_answer(self, r) -> dict[str, Any]:
        ans = self._answer(r)
        if not isinstance(ans, dict):
            raise GlinerUnavailable("GLiNER answered no JSON object")
        return ans

    async def detect(self, text: str, labels: Iterable[str] | None = None) -> list[Finding]:
        """Findings in a short text (one request).

        Raises:
            GlinerUnavailable: If GLiNER is not configured, unreachable or answers with an error.
        """
        if not self.configured:
            raise GlinerUnavailable("RA_PII_GLINER_URL not set")
        try:
            async with httpx2.AsyncClient(**self._client_kwargs()) as http:
                r = await http.post(
                    f"{self.settings.url}/extract_entities", json=self._body(text, labels), headers=self._headers()
                )
        except httpx2.HTTPError as e:
            raise GlinerUnavailable(type(e).__name__) from e
        return findings_from(self._answer(r), self.settings.threshold, text)

    def detect_sync(self, text: str, labels: Iterable[str] | None = None) -> list[Finding]:
        """`detect` for code in worker threads (MCP calls).

        Raises:
            GlinerUnavailable: If GLiNER is not configured, unreachable or answers with an error.
        """
        if not self.configured:
            raise GlinerUnavailable("RA_PII_GLINER_URL not set")
        try:
            with httpx2.Client(**self._client_kwargs()) as http:
                r = http.post(
                    f"{self.settings.url}/extract_entities", json=self._body(text, labels), headers=self._headers()
                )
        except httpx2.HTTPError as e:
            raise GlinerUnavailable(type(e).__name__) from e
        return findings_from(self._answer(r), self.settings.threshold, text)

    async def detect_long(self, text: str, labels: Iterable[str] | None = None) -> list[Finding]:
        """Findings in a text of any length (an uploaded file).

        Up to LONG_CHARS one request (GLiNER chunks the text itself); longer ones go through the task API
        (``/extract_entities/async/upload`` with the request as a gzipped file part, ``/task/{id}``,
        ``/resource/{id}``), as anony-mate's RedactService does, so a long scan is never one held-open request.

        Raises:
            GlinerUnavailable: If GLiNER is not configured, unreachable, fails or does not finish in time.
        """
        if len(text) <= LONG_CHARS:
            return await self.detect(text, labels)
        if not self.configured:
            raise GlinerUnavailable("RA_PII_GLINER_URL not set")
        s = self.settings
        payload = await asyncio.to_thread(_encode_gzip, self._body(text, labels))
        try:
            async with httpx2.AsyncClient(**self._client_kwargs()) as http:
                r = await http.post(
                    f"{s.url}/extract_entities/async/upload",
                    files={"file": ("request.json.gz", payload, "application/gzip")},
                    data={"charset": "utf-8"},
                    headers=self._headers(),
                )
                task = self._dict_answer(r).get("task_id")
                if not isinstance(task, str) or not task.strip():
                    raise GlinerUnavailable("GLiNER accepted no task")
                task_path = quote(task, safe="")
                deadline = time.monotonic() + s.task_timeout
                while True:
                    state = self._dict_answer(await http.get(f"{s.url}/task/{task_path}", headers=self._headers()))
                    if state.get("status") == "finished":
                        break
                    if state.get("status") == "failed":
                        raise GlinerUnavailable(f"GLiNER task failed: {str(state.get('error'))[:200]}")
                    if time.monotonic() > deadline:
                        raise GlinerUnavailable("GLiNER task did not finish in time")
                    await asyncio.sleep(s.poll_seconds)
                resource_id = state.get("resource_id")
                if not isinstance(resource_id, str) or not resource_id.strip():
                    raise GlinerUnavailable("GLiNER finished without a resource id")
                result = await http.get(f"{s.url}/resource/{quote(resource_id, safe='')}", headers=self._headers())
        except httpx2.HTTPError as e:
            raise GlinerUnavailable(type(e).__name__) from e
        return findings_from(self._answer(result), s.threshold, text)


class PiiGate:
    """The egress check of one job: blocks outgoing values with personal data and counts what it blocked.

    Attributes:
        blocked: Values not sent because they contain personal data, by kind (search, fetch, mcp).
        unchecked: Values not sent because GLiNER could not be asked (fail closed), by kind.
        declined: The values not sent because they contain personal data, in order, each once: ``{"kind", "value",
            "labels"}`` (at most MAX_DECLINED; the report lists them for the user, the log never names them).
    """

    def __init__(self, gliner: Gliner):
        """Create the gate of one job (one counter; the GLiNER client may be shared)."""
        self.gliner, self.settings = gliner, gliner.settings
        self.blocked: Counter[str] = Counter()
        self.unchecked: Counter[str] = Counter()
        self.declined: list[dict] = []
        self.declined_more = 0  # further distinct declined values past MAX_DECLINED
        self._cache: dict[str, tuple[str, ...]] = {}  # value -> labels found (a repeated query is asked once)
        self._lock = threading.Lock()  # MCP calls check from worker threads

    def trusts(self, server: str) -> bool:
        """Whether the arguments of an MCP server go out unchecked (RA_PII_TRUSTED_MCP)."""
        return server in self.settings.trusted_mcp

    def _decline(self, kind: str, shown: str, labels: tuple[str, ...]) -> None:
        shown = shown[:MAX_DECLINED_CHARS]
        with self._lock:
            if any(d["kind"] == kind and d["value"] == shown for d in self.declined):
                return
            if len(self.declined) < MAX_DECLINED:
                self.declined.append({"kind": kind, "value": shown, "labels": list(labels)})
            else:
                self.declined_more += 1

    def _decide(self, kind: str, value: str, found: list[Finding] | None, error: Exception | None, shown: str) -> None:
        if error is not None:
            metrics.inc("research_pii_check_errors_total", kind=kind)
            logger.error("pii check failed", kind=kind, error=str(error)[:200], fail_closed=self.settings.fail_closed)
            if not self.settings.fail_closed:
                return
            self._count(kind, "unavailable")
            raise PiiBlocked(kind, [], unavailable=True)
        labels = tuple(dict.fromkeys(f.label for f in found or []))
        with self._lock:
            self._cache[value] = labels
        if labels:
            self._count(kind, "pii")
            self._decline(kind, shown, labels)
            logger.warning("outgoing value blocked: personal data", kind=kind, labels=list(labels))  # never the value
            raise PiiBlocked(kind, list(labels))

    def _count(self, kind: str, reason: str) -> None:
        with self._lock:
            (self.blocked if reason == "pii" else self.unchecked)[kind] += 1
        metrics.inc("research_pii_blocked_total", kind=kind, reason=reason)

    def _cached(self, kind: str, value: str, shown: str) -> bool:
        """True when the value was checked before and is clean; raises PiiBlocked when it was found before."""
        with self._lock:
            labels = self._cache.get(value)
        if labels is None:
            return False
        if labels:
            self._count(kind, "pii")
            self._decline(kind, shown, labels)
            raise PiiBlocked(kind, list(labels))
        return True

    async def check(self, kind: str, value: str, shown: str | None = None) -> None:
        """Let `value` go out, or raise; `shown` is how the report lists a declined value (default: `value`).

        Raises:
            PiiBlocked: If the value contains personal data, or GLiNER failed and the gate fails closed.
        """
        value = value.strip()[:GATE_MAX_CHARS]
        shown = (shown or value).strip()
        if not self.settings.enabled or not value or self._cached(kind, value, shown):
            return
        try:
            found, error = await self.gliner.detect(value), None
        except GlinerUnavailable as e:
            found, error = None, e
        self._decide(kind, value, found, error, shown)

    def check_sync(self, kind: str, value: str, shown: str | None = None) -> None:
        """`check` for worker threads (MCP calls)."""
        value = value.strip()[:GATE_MAX_CHARS]
        shown = (shown or value).strip()
        if not self.settings.enabled or not value or self._cached(kind, value, shown):
            return
        try:
            found, error = self.gliner.detect_sync(value), None
        except GlinerUnavailable as e:
            found, error = None, e
        self._decide(kind, value, found, error, shown)
