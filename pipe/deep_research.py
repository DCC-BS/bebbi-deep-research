"""
title: Deep Research (Bebbi Bot)
description: Deep research with clarifying questions, plan approval and a night queue. Talks to the bebbi-deep-research job service.
version: 1.0.0
requirements: httpx
"""

# Open WebUI pipe function (manifold): one model "Deep Research" (id auto); the research preset (Recht, Grosser Rat,
# ...) is chosen per task. The valve PRESET_MODELS also lists one model per preset, which skips the choice.
# Conversation flow, tracked with a hidden state marker in the assistant message:
#   0. model "Deep Research": the service suggests a preset for the task; Open WebUI's ask-user card asks one question
#      at a time, recommendation first: each data source (MCP servers of the service), web search, the chat's files,
#      its knowledge bases, report style, depth. The service turns the answers into a preset (GET /options, POST
#      /options/resolve). No answer: no research. A service without choices: the one-question preset card.
#   1. user task -> clarifying questions (if needed)          state=clarify
#   2. answers / task -> research plan for approval            state=plan
#   3. the user decides in Open WebUI's ask-user card, in the same turn: Freigeben -> job queued for the night window
#      (state=job), Ändern -> input dialog, plan edited and shown again (max 3 rounds), Verwerfen -> no job. No answer
#      (card closed or timed out, browser gone): the plan is kept, the next message approves, cancels or changes it.
#   4. the service writes the report into this message when the job is done; a later message in the chat returns it
#      if that delivery failed, else a pointer to it (with the Word file).

import asyncio
import base64
import contextvars
import io
import json
import logging
import re
import time
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

# The state marker is a markdown link reference definition with a comment label: valid markdown, never rendered.
# (An HTML comment is shown as text by the Open WebUI renderer.) The payload is base64 so no markdown syntax can
# break it.
logger = logging.getLogger(__name__)
MARK = re.compile(r"^\[//\]: # \(research-agent:([A-Za-z0-9_=-]+)\)[ \t]*$", re.M)
ATTACHED = re.compile(
    r"\A\s*<attached_files>.*?</attached_files>\s*", re.S
)  # Open WebUI prepends this to messages with files
# The plan is approved, changed or discarded in Open WebUI's ask-user card (buttons, see Pipe._decide). No answer
# (card closed or timed out, browser gone) starts nothing; the plan is kept for the next message. Without a browser
# session there is no card: no job, no plan kept.
APPROVE, CHANGE, DISCARD = "Freigeben", "Ändern", "Verwerfen"
AUTO = "auto"  # id of the one model that lets the user choose the preset per task
CANCEL_WORDS = {"abbrechen", "recherche abbrechen", "stopp"}  # a whole line or paragraph of the message cancels a job
APPROVE_WORDS = {"freigeben", "ok", "ja", "starten", "los"}  # typed instead of the card: the plan is approved
OPEN_REPLY_MAX_AGE = 2400  # an open reply older than this is stale (one reply can show several cards in a row)
CARD_MAX_SECONDS = 240  # Open WebUI (socket/main.py) ends a request:user_input after 240 s, whatever timeout_ms says
HELD_POLL_SECONDS = 2.0  # how often an open card checks whether the user has typed a message meanwhile
HELD = object()  # a card ended because the user typed a message (Open WebUI 0.13.4 holds it until this reply is done)
CANCELLED = "Die Recherche wurde abgebrochen. Es wird kein Bericht erstellt."
# Version of the service API this pipe speaks (service: routers/contract.py). Sent with every call; the service refuses
# another version with a German message, so a pipe and a service that do not fit together fail visibly.
API_VERSION = "1"
# Correlation id of the current chat turn, sent as X-Request-ID: "<chat_id>:<message_id>". The service logs it with
# every request and stores it with the job, so the night run's log lines lead back to the chat message.
REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("dr_request_id", default="")
_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]")


def request_id(chat_id, message_id) -> str:
    """The X-Request-ID of a chat turn ("" without a chat, then the service makes its own)."""
    if not chat_id:
        return ""
    return _UNSAFE.sub("", f"{chat_id}:{message_id or ''}")[:200]


DEPTH_WORDS = {
    "quick": re.compile(r"\b(schnell|kurz|quick)\b", re.I),
    "deep": re.compile(r"\b(gründlich|gruendlich|tief|deep)\b", re.I),
}


async def store_user_file(request, user_id: str, filename: str, data: bytes, content_type: str) -> dict:
    """Store `data` in the Open WebUI file store as a file of the chat's user.

    In-process, like Open WebUI's own upload.
    A file uploaded with the service's admin key would belong to the admin and give the user a 404 on download; this
    code runs inside Open WebUI as the user. Returns the message-file item for a `files` event.
    (The same function is in the other file of pipe/; a test checks that both are identical.)"""
    from fastapi import UploadFile
    from open_webui.models.users import Users
    from open_webui.routers.files import upload_file_handler
    from starlette.datastructures import Headers

    user = await Users.get_user_by_id(user_id)
    upload = UploadFile(file=io.BytesIO(data), filename=filename, headers=Headers({"content-type": content_type}))
    stored = await upload_file_handler(
        request, file=upload, metadata={}, process=False, process_in_background=False, user=user
    )
    return {
        "type": "file",
        "id": stored.id,
        "url": stored.id,
        "name": filename,
        "size": len(data),
        "status": "uploaded",
        "meta": {"name": filename, "content_type": content_type, "size": len(data)},
    }


class UserError(RuntimeError):
    """A refusal with a message meant for the user as it is (no "nicht verfügbar" prefix)."""


class NotFound(RuntimeError):
    """The service answered 404 (job or draft is gone)."""


def _jpath(path: str, user_id: str) -> str:
    """Service path with the owner check of the chat user (`?user_id=`)."""
    return path + ("&" if "?" in path else "?") + "user_id=" + quote(str(user_id), safe="")


# ---------------------------------------------------------------------------------------------- own sources (A4)
# The chat's files and knowledge bases. Everything that needs Open WebUI internals is in the helpers below (imports
# inside the functions, so the module also loads outside Open WebUI and the tests can put fakes in their place).
# Checked against v0.13.3 (scripts/check_owui_internals.py; before: v0.12.3):
#   open_webui.models.users.Users.get_user_by_id           open_webui.models.files.Files.get_file_by_id
#   open_webui.utils.access_control.files.has_access_to_file
#   open_webui.retrieval.utils.filter_accessible_collections   (Open WebUI's own rule for knowledge bases)
#   open_webui.models.knowledge.Knowledges.get_knowledge_by_id open_webui.models.models.Models.get_model_by_id
#   open_webui.config.Config.get("webui.url")
#   open_webui.internal.db.get_async_db_context              (governance declarations, docs/privacy.md)
# What the user may read is decided here, inside Open WebUI, as the chat user; the service trusts the result.
OWN_MAX_FILES = 10
OWN_MAX_FILE_CHARS = 2_000_000


def _file_date(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.gmtime(int(ts)))
    except (TypeError, ValueError, OverflowError):
        return ""


async def _owui_user(user_id: str):
    from open_webui.models.users import Users

    return await Users.get_user_by_id(user_id)


async def _owui_file(user, file_id: str):
    """The file record if `user` may read the file (owner, admin, or access through a knowledge base, channel, shared
    chat or shared model: Open WebUI's `has_access_to_file`), else None."""
    from open_webui.models.files import Files
    from open_webui.utils.access_control.files import has_access_to_file

    file = await Files.get_file_by_id(file_id)
    if file and (file.user_id == user.id or user.role == "admin" or await has_access_to_file(file_id, "read", user)):
        return file
    return None


async def _owui_knowledge(user, kb_id: str):
    """The knowledge base (id, name) if `user` may read it, else None.

    Uses Open WebUI's `filter_accessible_collections`,
    the rule the retrieval endpoints apply; it checks the grants of the knowledge base and lets admins through."""
    from open_webui.models.knowledge import Knowledges
    from open_webui.retrieval.utils import filter_accessible_collections

    kb = await Knowledges.get_knowledge_by_id(kb_id)
    if kb and kb_id in await filter_accessible_collections({kb_id}, user):
        return kb
    return None


async def _owui_model_knowledge(model_id: str) -> list[dict]:
    """Knowledge items attached to the model itself (workspace model settings: meta.knowledge)."""
    from open_webui.models.models import Models

    info = await Models.get_model_by_id(model_id)
    items = (
        (info.meta.model_dump() if hasattr(info.meta, "model_dump") else dict(info.meta or {})).get("knowledge")
        if info and info.meta
        else None
    ) or []
    return [i for i in items if isinstance(i, dict)]


async def _owui_declaration(kb_id: str) -> tuple[str, bool | None]:
    """The governance declaration of a knowledge base (kdkp-open-web-ui `bebbi_bot_governance`, docs/governance.md).

    Returns ("declared", personal_data), ("undeclared", None), or ("unknown", None) when the governance tables are not
    there (governance off) or cannot be read; the GOVERNANCE_OFF valve decides then. Read with the governance
    package's store when it is importable, else from its table `bebbi_bot_gov_declaration` in Open WebUI's database."""
    from open_webui.internal.db import get_async_db_context

    try:
        from bebbi_bot_governance import store
    except ImportError:
        store = None
    try:
        async with get_async_db_context() as session:
            if store is not None:
                item = await store.knowledge(session, kb_id)
                decl = (item or {}).get("declaration")
                return ("declared", bool(decl["personal_data"])) if decl else ("undeclared", None)
            from sqlalchemy import text

            row = (
                await session.execute(
                    text("SELECT personal_data FROM bebbi_bot_gov_declaration WHERE knowledge_id = :id"), {"id": kb_id}
                )
            ).first()
            return ("declared", bool(row[0])) if row else ("undeclared", None)
    except Exception as e:  # no governance tables (governance off) or the database refused the read
        logger.warning("governance declaration not read (%s: %s)", type(e).__name__, str(e)[:200])
        return "unknown", None


GOVERNANCE_PATH = "/bebbi-bot/governance"  # the Governance Manager's page in Open WebUI (kdkp-open-web-ui)


def declare_hint(manager_url: str = "") -> str:
    """Who has to act when a knowledge base has no declaration (German, gender-neutral)."""
    where = f" ({manager_url.strip()})" if manager_url.strip() else ""
    return f"Wissensspeicher müssen vor der Nutzung im Bebbi Bot Governance Manager{where} deklariert werden."


async def govern_knowledge(
    own: dict | None, governance_off: str = "only", manager_url: str = ""
) -> tuple[dict | None, list[dict]]:
    """Apply the governance rule to the knowledge bases of `own`.

    Not declared: not usable in Deep Research (dropped, with a note). Declared with personal data: usable, the job
    runs on own sources only. Declared without personal data: normal. Governance tables missing ("unknown"):
    `governance_off` decides: "only" (default: usable, documents only), "allow" (normal) or "refuse" (not usable).
    Returns (own without the refused ones, one record per knowledge base for the privacy decision)."""
    if not own or not own.get("collections"):
        return own, []
    kept, records, notes = [], [], list(own.get("notes", []))
    for c in own["collections"]:
        try:
            state, personal = await _owui_declaration(str(c.get("id") or ""))
        except Exception:  # not inside Open WebUI
            state, personal = "unknown", None
        used = state == "declared" or (state == "unknown" and governance_off != "refuse")
        if state == "undeclared":
            notes.append(
                f"Wissensspeicher «{c['name']}» ist nicht deklariert und kann in Deep Research nicht verwendet werden. "
                + declare_hint(manager_url)
            )
        elif not used:
            notes.append(
                f"Wissensspeicher «{c['name']}» wird nicht verwendet: die Deklaration kann nicht geprüft werden."
            )
        if used:
            kept.append(c)
        records.append(
            {
                "name": str(c.get("name") or "")[:500],
                "declaration": state,
                # unknown under GOVERNANCE_OFF=only counts as personal data (documents only)
                "personal_data": personal
                if state == "declared"
                else (True if state == "unknown" and governance_off == "only" else None),
                "used": used,
            }
        )
    out = {**own, "collections": kept, "notes": notes}
    return (out if out["files"] or out["collections"] or out["notes"] else None), records


async def _public_base(request, override: str = "") -> str:
    """Public base URL of Open WebUI (links to files).

    The valve, else Open WebUI's WEBUI_URL setting, else the request.
    """
    if override:
        return override.rstrip("/")
    try:
        from open_webui.config import Config

        url = await Config.get("webui.url")
    except Exception:
        url = ""
    return str(url or getattr(request, "base_url", "") or "").rstrip("/")


async def collect_own_sources(
    request,
    user_id: str,
    model_id: str,
    chat_files: list,
    with_text: bool,
    public_url: str = "",
    max_files: int = OWN_MAX_FILES,
    max_chars: int = OWN_MAX_FILE_CHARS,
) -> dict | None:
    """The user's own sources of this chat turn for the service.

    Uploaded files (with extracted text) and knowledge bases,
    from the chat's attachments (`__files__`) and the model's own knowledge. Only what the user may read; the rest is
    named in `notes` (never with content). Returns None if there is nothing to report. `with_text=False` (plan step)
    sends only the first 1500 characters of each file."""
    wanted: list[tuple[str, str, str]] = []  # (kind, id, name)
    notes: list[str] = []
    for item in chat_files or []:
        if not isinstance(item, dict):
            continue
        kind, name = (
            item.get("type"),
            item.get("name") or (item.get("file") or {}).get("filename") or item.get("id") or "?",
        )
        if kind in ("file", "collection") and item.get("id"):
            wanted.append((kind, str(item["id"]), str(name)))
        elif kind not in ("image", "filesystem", None):
            notes.append(
                f"Anhang „{name}“ (Typ {kind}) wird nicht verwendet; unterstützt sind Dateien und Wissensspeicher."
            )
    try:
        for item in await _owui_model_knowledge(model_id):
            if item.get("type") in ("file", "collection") and item.get("id"):
                wanted.append((item["type"], str(item["id"]), str(item.get("name") or item["id"])))
    except Exception:
        pass  # no model entry or not inside Open WebUI: nothing attached to the model
    if not wanted and not notes:
        return None
    files, collections, seen = [], [], set()
    try:
        user = await _owui_user(user_id)
        if user is None:
            raise LookupError(user_id)
    except Exception:
        return {
            "files": [],
            "collections": [],
            "notes": ["Eigene Quellen konnten nicht geprüft werden und werden nicht verwendet."],
        }
    base = await _public_base(request, public_url) if any(k == "file" for k, _, _ in wanted) or wanted else ""
    for kind, ident, name in wanted:
        if (kind, ident) in seen:
            continue
        seen.add((kind, ident))
        try:
            if kind == "collection":
                kb = await _owui_knowledge(user, ident)
                if kb is None:
                    notes.append(f"Wissensspeicher „{name}“ ist für Sie nicht lesbar und wird nicht verwendet.")
                else:
                    collections.append({"id": kb.id, "name": kb.name})
                continue
            file = await _owui_file(user, ident)
        except Exception as e:
            notes.append(f"„{name}“ konnte nicht geprüft werden ({type(e).__name__}) und wird nicht verwendet.")
            continue
        if file is None:
            notes.append(f"Datei „{name}“ ist für Sie nicht lesbar und wird nicht verwendet.")
            continue
        data = file.data or {}
        text = (data.get("content") or "").strip()
        label = (file.meta or {}).get("name") or file.filename
        if not text:
            pending = data.get("status") in ("pending", "processing")
            notes.append(
                f"Datei „{label}“ "
                + (
                    "wird noch verarbeitet; bitte später erneut fragen."
                    if pending
                    else "enthält keinen lesbaren Text (die Texterkennung ist fehlgeschlagen) und wird nicht verwendet."
                )
            )
            continue
        if len(files) >= max_files:
            notes.append(f"Datei „{label}“ wird nicht verwendet: höchstens {max_files} Dateien pro Recherche.")
            continue
        files.append(
            {
                "id": file.id,
                "name": label,
                "chars": len(text),
                "date": _file_date(file.created_at),
                "url": f"{base}/api/v1/files/{file.id}/content" if base else "",
                "text": text[:1500] if not with_text else text[:max_chars],
            }
        )
    if not (files or collections or notes):
        return None
    return {"files": files, "collections": collections, "base_url": base, "notes": notes}


def _own_lines(info: dict | None, own_only: bool = False) -> list[str]:
    """The plan lines about the user's own sources (from the service's answer: names, sizes, what was cut, remarks).

    `own_only`: the personal-data decision limits the research to these sources; the privacy line says so and why."""
    if not info:
        return []
    parts = [
        f"Datei „{f['name']}“ ({f['chars']:,} Zeichen{', gekürzt' if f.get('cut') else ''})".replace(",", "'")
        for f in info.get("files", [])
    ]
    parts += [f"Wissensspeicher „{c['name']}“" for c in info.get("collections", [])]
    lines = []
    if parts:
        how = (
            ""
            if own_only
            else "Es werden ausschliesslich diese Quellen verwendet."
            if info.get("mode") == "only"
            else "Sie werden zuerst verwendet, Web und Fachdatenbanken ergänzen."
            if info.get("mode") != "off"
            else ""
        )
        lines.append(f"*Eigene Quellen:* {'; '.join(parts)}. {how}".strip())
    lines += [f"*Hinweis:* {n}" for n in info.get("notes", [])]
    return lines


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _filename(job: dict) -> str:
    """File name of the Word file: the one the service proposes, else a generic one."""
    return job.get("docx_name") or f"Bebbi-Deep-Research_{job.get('id', 'Bericht')}.docx"


STATE_KEYS = {"clarify": ("task",), "job": ("job",), "plan": ("draft", "depth")}
SERVICE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")  # job and draft ids: no "/", "#", "?" or "&" that change the path


def _marker(state: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(state, ensure_ascii=False).encode()).decode()
    return f"\n\n[//]: # (research-agent:{payload})"


def _decode(payload: str) -> dict:
    try:
        value = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _text(content) -> str:
    """Message content as text: a string, or the text parts of a multimodal list."""
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return content if isinstance(content, str) else ""


def _drop_regeneration(messages: list[dict], metadata: dict | None) -> list[dict]:
    """Guided regeneration: Open WebUI appends the reply to revise (an assistant message) and the user's instruction (a
    user message) after the turn (`regeneration_message_id` in the metadata; middleware.py). The pipe has no use for the
    instruction; the turn is the user message before the regenerated reply, and that reply's state is not current."""
    if not (metadata or {}).get("regeneration_message_id"):
        return messages
    # hidden tool results come after the instruction (middleware.py appends them last)
    end = len(messages)
    while end and (messages[end - 1].get("role") == "tool" or _tool_only(messages[end - 1])):
        end -= 1
    if not end or messages[end - 1].get("role") != "user":
        return messages
    rest = messages[: end - 1]
    while rest and rest[-1].get("role") in ("assistant", "tool"):
        rest = rest[:-1]
    return rest or messages


def _last_user(messages: list[dict]) -> int:
    """Index of the user's message, -1 if there is none (no turn). Open WebUI 0.13.1 appends hidden tool results after it
    (memory recall, skills list, attached knowledge list: an assistant message with `tool_calls` and `tool` messages),
    so the last message of the request can be a tool message; the pipe's own turn is the last `user` message."""
    return next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), -1)


def _hidden_results(messages: list[dict]) -> bool:
    """Did Open WebUI append hidden tool results after the user's message?"""
    turn = _last_user(messages)
    return turn >= 0 and any(m.get("role") == "tool" or m.get("tool_calls") for m in messages[turn + 1 :])


def _tool_only(m: dict) -> bool:
    return m.get("role") == "assistant" and bool(m.get("tool_calls")) and not _text(m.get("content")).strip()


def _previous(messages: list[dict]):
    """The last assistant message before the user's turn (tool results and a user message without an answer, e.g. a
    failed turn, are skipped): its dict; `"hidden"` if only hidden tool results are
    there (a queued message is stored with `output` of hidden tool results only, and Open WebUI rebuilds the history from
    `output`, so the text with our marker is not in the request); `None` if there is no assistant message before the
    turn."""
    turn = _last_user(messages)
    for m in reversed(messages[: max(turn, 0)]):
        if m.get("role") == "assistant":
            return "hidden" if _tool_only(m) else m
        # tool results, and a user message whose turn failed before an answer was stored: look further back
    return None


def _marker_state(content) -> dict:
    found = MARK.search(_text(content))
    st = _decode(found.group(1)) if found else {}
    # a forged or broken marker is no state; the user can edit the marker, so ids that go into a service path
    # must be plain ids (`<id>#` or `<id>?...` would cut off or replace the user_id owner check)
    ids_ok = all(isinstance(st[k], str) and SERVICE_ID.fullmatch(st[k]) for k in ("job", "draft") if k in st)
    return st if ids_ok and all(k in st for k in STATE_KEYS.get(st.get("state"), ("?",))) else {}


def _state(messages: list[dict]) -> dict:
    prev = _previous(messages)
    return _marker_state(prev.get("content")) if isinstance(prev, dict) else {}


# Open WebUI's NON_SAVED_CHAT_ID_PREFIXES (utils/chat_id.py, v0.13.3): temporary and channel chats are not stored
UNSAVED_CHAT_PREFIXES = ("temporary:", "local:", "channel:")
_MAX_PARENTS = 20  # user messages in a row without an answer (failed turns) that the lookup walks past


def _is_word(text: str, words: set[str]) -> bool:
    """Is the message, or its last paragraph, exactly one of `words`? Open WebUI 0.13.4 joins several messages that the
    user typed while a reply ran into one text with blank lines between them (`subagents.py`), so the word the user typed
    last is the last paragraph. A word inside a longer paragraph, or followed by more text, is not a command."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return bool(paragraphs) and paragraphs[-1].strip(".!").lower() in words


async def _has_queued_message(chat_id, message_id) -> bool:
    """Has the user typed a message while this reply runs? Open WebUI 0.13.4 holds it (meta.status "pending", child of
    this reply) until the reply is done; it is the condition of `ChatMessages.has_queued_message` (chat_messages.py)."""
    if not chat_id or not message_id or str(chat_id).startswith(UNSAVED_CHAT_PREFIXES):
        return False
    try:
        from open_webui.models.chat_messages import ChatMessages

        return bool(await ChatMessages.has_queued_message(chat_id, message_id))
    except Exception as e:  # no Open WebUI around, or the lookup failed: wait for the card as before
        logger.debug("held message not checked (%s: %s)", type(e).__name__, e)
        return False


DELIVERED = "Der Bericht steht weiter oben in diesem Chat. Eine neue Nachricht beginnt eine neue Recherche."
BUSY = (
    "*In diesem Chat läuft bereits eine Antwort (zum Beispiel eine offene Rückfrage oder ein Rechercheplan). "
    "Beantworten Sie zuerst diese; es wurde nichts gestartet.*"
)


async def _other_reply_running(chat_id, message_id, max_age: float) -> bool:
    """Is another assistant reply of this chat still open (`done: false`, started within `max_age` seconds)?

    Open WebUI 0.13.4 held every message that arrived while a reply ran; 0.13.5 holds only a request with `queue: true`
    (what the browser sends). A stale second tab or an API client without the flag starts a second turn next to the
    open plan card instead, which could decide the plan twice. Replies of the same parent are siblings of this one
    (several models answering together) and do not count; old open replies (a crashed turn) do not block the chat."""
    if not chat_id or not message_id or str(chat_id).startswith(UNSAVED_CHAT_PREFIXES):
        return False
    try:
        from open_webui.models.chats import Chats

        messages = await Chats.get_messages_map_by_chat_id(chat_id) or {}
    except Exception as e:  # no Open WebUI around, or the lookup failed: do not block the turn
        logger.debug("open replies not checked (%s: %s)", type(e).__name__, e)
        return False
    parent = (messages.get(message_id) or {}).get("parentId")
    now = time.time()

    def age(m: dict) -> float:
        """Seconds since the reply started; a millisecond timestamp (kept by the 0.13.5 migration when it differs from
        the normalised one) is converted, anything unusable counts as very old."""
        ts = m.get("timestamp")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return float("inf")
        return now - (ts / 1000 if ts > 10_000_000_000 else ts)

    return any(
        isinstance(m, dict)
        and m.get("role") == "assistant"
        and m.get("done") is False
        and mid != message_id
        and m.get("parentId") != parent
        and 0 <= age(m) <= max_age
        for mid, m in messages.items()
    )


async def _card(call, event: dict, timeout: float, held=None):
    """Run an event call (ask-user card, input dialog) and give it up when the user types a message instead.

    A card has no free text, so a message typed meanwhile is held by Open WebUI until this reply ends, which would be
    when the card times out. `held` (async, no arguments) is polled every HELD_POLL_SECONDS; when it says yes the call
    is cancelled and HELD returned. Without `held` this is `asyncio.wait_for`."""
    if held is None:
        return await asyncio.wait_for(call(event), timeout=timeout)
    task = asyncio.ensure_future(call(event))
    end = time.monotonic() + timeout
    try:
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError
            done, _ = await asyncio.wait({task}, timeout=min(HELD_POLL_SECONDS, left))
            if done:
                return task.result()
            if await held():
                if task.done():  # the click came in while `held` ran: it wins, the held text is answered afterwards
                    return task.result()
                return HELD
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _stored_parent(chat_id: str | None, metadata: dict | None) -> tuple[bool, dict | None]:
    """(known, message): the assistant message that the current user message answers, read from the chat in Open
    WebUI's database. `known` is False when the chat cannot tell (no saved chat, message not found); the caller then
    reads the request. (True, None): the chat has no answer before this message (its first message).

    The stored chat is the source of the state because the request is not: Open WebUI compacts it (0.12.4), rebuilds
    it from `output` with hidden tool results (0.13.1) and appends a regenerated reply and its instruction (0.13). The
    user message comes from `__metadata__["user_message"]`; when a reply is regenerated the browser sends none and Open
    WebUI sets `__metadata__["user_message_id"]` itself (main.py), so that message is read from the same chat. User
    messages without an answer (a failed turn) are walked past to the answer before them."""
    if not chat_id or chat_id.startswith(UNSAVED_CHAT_PREFIXES):
        return False, None
    from open_webui.models.chats import Chats

    metadata = metadata or {}
    user_message = metadata.get("user_message")
    if isinstance(user_message, dict) and "parentId" in user_message:
        parent = user_message.get("parentId")
    else:
        uid = metadata.get("user_message_id")
        stored = await Chats.get_message_by_id_and_message_id(chat_id, uid) if isinstance(uid, str) and uid else None
        if not isinstance(stored, dict):
            return False, None
        parent = stored.get("parentId")
    for _ in range(_MAX_PARENTS):
        if not (isinstance(parent, str) and parent):
            return True, None
        stored = await Chats.get_message_by_id_and_message_id(chat_id, parent)
        if not isinstance(stored, dict):
            return False, None
        if stored.get("role", "assistant") == "assistant":
            return True, stored
        parent = stored.get("parentId")
    return False, None


async def _state_of_chat(messages: list[dict], chat_id: str | None, metadata: dict | None) -> dict:
    """The chat state: from the stored answer before the user's message (`_stored_parent`), else (no saved chat, or
    the lookup failed) from the assistant message before the turn in the request."""
    try:
        known, stored = await _stored_parent(chat_id, metadata)
    except Exception as e:  # no Open WebUI around (script), or the lookup failed: read the request
        logger.warning("chat state not read from the stored chat (%s: %s)", type(e).__name__, e)
        known, stored = False, None
    if known:
        return _marker_state(stored.get("content")) if stored else {}
    prev = _previous(messages)
    return _marker_state(prev.get("content")) if isinstance(prev, dict) else {}


_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>!|~#])")


def _plain(value, limit: int = 1000) -> str:
    """LLM-written text (plan, clarifying questions) as plain text in the chat: one line, Markdown characters escaped.

    The planner sees web snippets, so its text is untrusted: an image (`![](https://...)` loads without a click and
    could carry the task away), a link or raw HTML must not render. Escaped, they show as the characters they are.
    """
    return _MD_SPECIAL.sub(r"\\\1", " ".join(str(value or "").split())[:limit])


def _privacy_lines(privacy: dict | None, own: dict | None) -> list[str]:
    """The plan line about personal data: documents only and why, or that outgoing calls are checked."""
    if privacy and privacy.get("own_only"):
        why = _plain(privacy.get("reason") or "", 500).rstrip(".")
        return [
            "*Datenschutz:* Es wird nur in Ihren eigenen Quellen recherchiert, ohne Websuche und Fachdatenbanken."
            + (f" Grund: {why}." if why else "")
        ]
    if own and (own.get("files") or own.get("collections")):
        return [
            "*Datenschutz:* Ausgehende Suchanfragen, Seitenabrufe und Datenbankabfragen werden automatisch auf "
            "Personendaten geprüft; was Personendaten enthält, wird nicht gesendet."
        ]
    return []


def _render_plan(plan: dict, depth: str, own: dict | None = None, privacy: dict | None = None) -> str:
    lines = [f"**Rechercheplan: {_plain(plan['title'], 200)}**", "", f"*Auftrag:* {_plain(plan['task_core'])}", ""]
    for p in plan["parts"]:
        lines += [
            f"**{_plain(p['title'], 200)}**: {_plain(p['goal'])}",
            "",
        ]  # blank lines: else the next part title becomes part of the last list item
        lines += [f"- {_plain(q['text'])}" for q in plan["sub_questions"] if q["part"] == p["id"]]
        lines.append("")
    if plan.get("must_name"):
        lines += ["", f"*Muss abgedeckt werden:* {', '.join(_plain(m, 200) for m in plan['must_name'])}"]
    own_only = bool(privacy and privacy.get("own_only"))
    own_lines = _own_lines(own, own_only) + _privacy_lines(privacy, own)
    if own_lines:
        lines += [""] + [ln + "  " for ln in own_lines[:-1]] + own_lines[-1:]
    lines += ["", f"Tiefe: **{DEPTH_TITLES.get(depth, depth)}**."]
    return "\n".join(lines)


def _only_own(label: str) -> str:
    """The selection line when the personal-data decision limits the research to own sources (the card's sources no
    longer apply): "Quellen: nur eigene Dokumente · Bericht: ..."."""
    _, sep, report = label.partition(" · Bericht: ")
    return "Quellen: nur eigene Dokumente" + (sep + report if sep else "")


def _with_preset(shown: str, label: str, own_only: bool = False) -> str:
    """The plan with the chosen preset named in its last line (model "Deep Research" only).

    `label` is a preset label ("Recht") or the selection line of the two-step card ("Quellen: ... · Bericht: ...").
    `own_only`: the selection line names only the own documents (a preset label gets "nur eigene Dokumente")."""
    if not label:
        return shown
    if own_only:
        label = _only_own(label) if label.startswith("Quellen:") else f"{label}, nur eigene Dokumente"
    if label.startswith("Quellen:"):
        return shown + "  \n" + _plain(label, 500)
    return shown[: -len(".")] + f", Recherche: **{label}**."


# The card for model "Deep Research" (Open WebUI's ask-user card, `request:user_input`, above the input field; one
# question at a time, "Zurück" to change an earlier answer, the answer to the last question submits): one question per
# data source (the enabled MCP servers, from the service, so a new server shows up by itself), web search, the chat's
# files, its knowledge bases, report style and depth. The first option of a question is the recommendation.
DEPTH_TITLES = {"quick": "Schnell", "standard": "Standard", "deep": "Gründlich"}
YES, NO = "Ja", "Nein"
FILES_HOWTO = (
    "Hängen Sie die Dateien über «+» im Eingabefeld an (oder ziehen Sie sie in den Chat) und senden Sie die Frage "
    "erneut: Anhänge gelten für die Nachricht, mit der sie gesendet werden."
)
KB_HOWTO = (
    "Tippen Sie im Eingabefeld «#», wählen Sie den Wissensspeicher aus und senden Sie die Frage erneut: Anhänge "
    "gelten für die Nachricht, mit der sie gesendet werden."
)
ATTACH_FIRST = "*Es wurde keine Recherche gestartet: {what} {howto}*"
# The personal-data question of the card (uploaded files only; knowledge bases follow their governance declaration).
# value, label, description; "personal" makes the research use the documents only (no web search, no MCP call).
PII_NONE, PII_PSEUDO, PII_PERSONAL = "none", "pseudonymized", "personal"
PII_CHOICES = [
    (PII_NONE, "Nein, keine Personendaten", "Websuche und Fachdatenbanken sind erlaubt."),
    (PII_PSEUDO, "Mit Anony-Mate pseudonymisiert und geprüft", "Websuche und Fachdatenbanken sind erlaubt."),
    (
        PII_PERSONAL,
        "Ja / möchte nicht pseudonymisieren",
        "Es wird nur in Ihren Dokumenten recherchiert, ohne Websuche und Fachdatenbanken.",
    ),
]
PII_REASONS = {  # the plan says "Grund: <reason>."
    "personal": "Sie haben angegeben, dass die hochgeladenen Dateien Personendaten enthalten",
    "found": "In den hochgeladenen Dateien wurden Personendaten erkannt",
    "unavailable": "Die hochgeladenen Dateien konnten nicht auf Personendaten geprüft werden",
    "knowledge": "Wissensspeicher {names} ist als Wissensspeicher mit Personendaten deklariert",
    "knowledge_unknown": "Für Wissensspeicher {names} kann nicht geprüft werden, ob er Personendaten enthält. "
    "{declare}",
}
WEB_ON, DOCS_ONLY = "Mit Websuche weiter", "Nur in den Dokumenten recherchieren"
MAX_SHOWN_FINDINGS = 8


def _findings_text(findings: list[dict]) -> str:
    """ "In Datei «a.pdf» erkannt: Person «Hans Muster», E-Mail-Adresse «…»." for the card, at most 8 findings."""
    by_file: dict[str, list[str]] = {}
    for f in findings[:MAX_SHOWN_FINDINGS]:
        by_file.setdefault(str(f.get("file")), []).append(f"{f.get('label')} «{str(f.get('text'))[:80]}»")
    parts = [f"In Datei «{name}» erkannt: {', '.join(items)}." for name, items in by_file.items()]
    more = len(findings) - MAX_SHOWN_FINDINGS
    return " ".join(parts) + (f" Und {more} weitere." if more > 0 else "")


def _yes_no(qid: str, header: str, question: str, yes: str, no: str, recommend_yes: bool) -> tuple[dict, list]:
    """A Ja/Nein question of the card, the recommended answer first; returns (question, values per option)."""
    options = [(True, {"label": YES, "description": yes}), (False, {"label": NO, "description": no})]
    if not recommend_yes:
        options.reverse()
    question = {
        "id": qid,
        "header": header[:48],
        "question": question,
        "options": [o for _, o in options],
        "allow_other": False,
    }
    return question, [v for v, _ in options]


def _choice(qid: str, header: str, question: str, items: list[tuple[str, str, str]], recommended: str):
    """A question with one option per (value, label, description), the recommended value first."""
    items = sorted(items, key=lambda it: it[0] != recommended)
    question = {
        "id": qid,
        "header": header[:48],
        "question": question,
        "options": [{"label": label, "description": d} for _, label, d in items],
        "allow_other": False,
    }
    return question, [v for v, _, _ in items]


def _depth_line(d: dict) -> str:
    """What a depth means, for the card (figures of the short answer; the analysis takes about twice as long)."""
    rounds = d.get("rounds", 1)
    return (
        f"{rounds} Recherche-Runde{'n' if rounds != 1 else ''}, bis {d.get('focus_calls', '?')} Abfragen, "
        f"Kurzantwort ca. {d.get('focus_words', '?')} Wörter."
    )


def _filter_own(own: dict | None, use: dict | None) -> dict | None:
    """The chat's own sources without what the user switched off in the card (files, knowledge bases)."""
    if not own or not use:
        return own
    out = {
        **own,
        "files": own.get("files", []) if use.get("files", True) else [],
        "collections": own.get("collections", []) if use.get("kb", True) else [],
    }
    return out if out["files"] or out["collections"] or out.get("notes") else None


def _privacy_of(st: dict) -> dict | None:
    """The privacy record kept in the chat state (the user can edit the marker; the service keeps `own_only` of the
    draft, and the knowledge bases are checked again on every step)."""
    value = st.get("privacy")
    return value if isinstance(value, dict) else None


DECISION_STATUS = {  # the user's answer on the plan, as a line of the status trail ("change" shows the request)
    "approve": "Plan freigegeben",
    "discard": "Plan verworfen",
    "open": "Keine Antwort auf den Plan",
    "none": "Keine Antwort auf den Plan",
    "held": "Nachricht statt Antwort auf den Plan",
}


def _plan_details(shown: str) -> str:
    """The approved plan as a collapsed block (`<details>`, Open WebUI renders it as an expandable section)."""
    if not shown.strip():
        return ""
    return "\n\n<details>\n<summary>Rechercheplan</summary>\n\n" + shown.strip() + "\n\n</details>"


def _decision_line(label: str, depth: str) -> str:
    """The user's choice of sources, report and depth as a line of the status trail."""
    label = label.removeprefix("Quellen: ")
    shown = f"Quellen: {label}" if " · Bericht: " in label else f"Recherche: {label}"
    return f"{shown} · Tiefe: {DEPTH_TITLES.get(depth, depth)}"


class Pipe:
    class Valves(BaseModel):
        SERVICE_URL: str = Field(
            default="http://bebbi-deep-research:8088", description="base URL of the bebbi-deep-research job service"
        )
        SERVICE_TOKEN: str = Field(
            default="", description="bearer token of the job service (= RA_TOKEN of the service)"
        )
        DEFAULT_DEPTH: str = Field(default="standard", description="quick | standard | deep")
        POLL_SECONDS: int = Field(default=10)
        DECISION_MINUTES: int = Field(
            default=4, description="how long a card waits for the user (Open WebUI allows 4 minutes at most)"
        )
        PRESETS: str = Field(
            default=(
                "rechtsrecherche:Recht,grossrat:Grosser Rat,statistik:Statistik,verwaltung_web:Verwaltung,"
                "web_survey:Web,dokumente:Eigene Dokumente"
            ),
            description="preset:label pairs offered in the preset choice (order of the card)",
        )
        PRESET_MODELS: bool = Field(
            default=False,
            description="also list one model per preset (Deep Research · Label), which skip the preset choice",
        )
        DEFAULT_PRESET: str = Field(
            default="verwaltung_web",
            description="preset when the service suggests none and no choice is possible (no browser session)",
        )
        OWN_SOURCES: bool = Field(
            default=True, description="use the chat's uploaded files and knowledge bases as sources"
        )
        PUBLIC_URL: str = Field(
            default="",
            description="public base URL of Open WebUI for links to uploaded files (empty = WEBUI_URL setting)",
        )
        OWN_MAX_FILES: int = Field(default=OWN_MAX_FILES, description="files per research")
        OWN_MAX_FILE_CHARS: int = Field(
            default=OWN_MAX_FILE_CHARS, description="extracted text per file sent to the service"
        )
        ANONYMATE_URL: str = Field(
            default="", description="link to Anony-Mate in the personal-data question of the card (empty: no link)"
        )
        GOVERNANCE_OFF: str = Field(
            default="only",
            description=(
                "knowledge bases when the governance tables are missing: only (usable, documents only), "
                "allow (usable, web too) or refuse (not usable)"
            ),
        )

    def __init__(self):
        self.type = "manifold"
        self.valves = self.Valves()

    def _labels(self) -> dict[str, str]:
        """preset name -> label from the PRESETS valve, in its order."""
        out = {}
        for pair in self.valves.PRESETS.split(","):
            name, _, label = pair.partition(":")
            if name.strip():
                out[name.strip()] = label.strip() or name.strip()
        return out

    def pipes(self) -> list[dict]:
        out = [{"id": AUTO, "name": "Deep Research"}]
        if self.valves.PRESET_MODELS:
            out += [{"id": name, "name": f"Deep Research · {label}"} for name, label in self._labels().items()]
        return out

    def _headers(self) -> dict[str, str]:
        rid = REQUEST_ID.get()
        return {
            "Authorization": f"Bearer {self.valves.SERVICE_TOKEN}",
            "X-DR-API-Version": API_VERSION,
            **({"X-Request-ID": rid} if rid else {}),
        }

    async def _api(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            async with httpx.AsyncClient(timeout=300) as http:
                r = await http.request(
                    method, self.valves.SERVICE_URL.rstrip("/") + path, json=body, headers=self._headers()
                )
        except httpx.TransportError as e:
            raise RuntimeError(
                f"Der Recherche-Dienst ist nicht erreichbar ({type(e).__name__}). Bitte später erneut versuchen."
            ) from e
        if r.status_code >= 400:
            is_json = r.headers.get("content-type", "").startswith("application/json")
            body = r.json() if is_json else {}
            # service errors: {"errorId", "status", "debugMessage"} (German text for the user);
            # request validation: "detail"
            detail = body.get("debugMessage") or body.get("detail") or r.text
            if r.status_code == 404:
                raise NotFound(detail)
            if r.status_code == 422 and not isinstance(detail, str):  # request validation: the API does not fit
                raise RuntimeError(
                    "Der Recherche-Dienst versteht die Anfrage nicht (die Versionen von Pipe und Dienst passen "
                    "nicht zusammen). Bitte wenden Sie sich an den Betrieb."
                )
            # 422: a refusal meant for the user; 409: another API version (German text of the service)
            raise (UserError if r.status_code in (409, 422) and isinstance(detail, str) else RuntimeError)(detail)
        return r.json()

    async def _download(self, path: str) -> bytes:
        try:
            async with httpx.AsyncClient(timeout=120) as http:
                r = await http.get(self.valves.SERVICE_URL.rstrip("/") + path, headers=self._headers())
        except httpx.TransportError as e:
            raise RuntimeError(f"Der Recherche-Dienst ist nicht erreichbar ({type(e).__name__})") from e
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.content

    @staticmethod
    def _task_reply(task: str, body: dict) -> str:
        """Answer Open WebUI's background tasks (chat title, tags, follow-ups) locally.

        Open WebUI sends them to the model of the chat. They must not start
        a research: answer them locally with the JSON the task expects."""
        if task == "title_generation":
            prompt = " ".join(str(m.get("content", "")) for m in body.get("messages", []))
            found = MARK.search(
                prompt
            )  # the chat history of the task carries our state marker (clarify state: the task)
            task_text = _decode(found.group(1)).get("task", "") if found else ""
            task_text = task_text if isinstance(task_text, str) else ""
            # plan state: the title of the plan (rendered escaped, see _plain)
            plan_title = re.search(r"\*\*Rechercheplan: ((?:\\.|[^*\\])+?)\*\*", prompt)
            shown = re.sub(r"\\(.)", r"\1", plan_title.group(1)) if plan_title else ""
            title = " ".join((task_text or shown).split())[:50] or "Deep Research"
            return json.dumps({"title": title}, ensure_ascii=False)
        if task == "tags_generation":
            return json.dumps({"tags": ["Recherche"]}, ensure_ascii=False)
        if task == "follow_up_generation":
            return json.dumps({"follow_ups": []})
        return ""

    async def _own(
        self, request, user: dict, body: dict, files: list, with_text: bool, use: dict | None = None
    ) -> tuple[dict | None, list[dict]]:
        """The chat's files and knowledge bases; `use` (from the card) leaves out files or knowledge bases.

        Returns (own sources, knowledge records): knowledge bases without a governance declaration are dropped
        (`govern_knowledge`), the records say what each declaration was for the privacy decision."""
        if not self.valves.OWN_SOURCES or not (user or {}).get("id"):
            return None, []
        own, records = await govern_knowledge(
            await self._collect_own(request, user, body, files, with_text),
            self.valves.GOVERNANCE_OFF,
            await self._governance_url(request),
        )
        if use and not use.get("kb", True):
            records = []
        return _filter_own(own, use), records

    async def _governance_url(self, request) -> str:
        """The Bebbi Bot Governance Manager (kdkp-open-web-ui), where knowledge bases are declared."""
        try:
            base = await _public_base(request, self.valves.PUBLIC_URL)
        except Exception:
            base = ""
        return base + GOVERNANCE_PATH if base else ""

    async def _collect_own(self, request, user: dict, body: dict, files: list, with_text: bool) -> dict | None:
        return await collect_own_sources(
            request,
            user["id"],
            body.get("model", ""),
            files,
            with_text,
            self.valves.PUBLIC_URL,
            self.valves.OWN_MAX_FILES,
            self.valves.OWN_MAX_FILE_CHARS,
        )

    def _card_seconds(self) -> int:
        return min(60 * max(1, self.valves.DECISION_MINUTES), CARD_MAX_SECONDS)

    async def _choose_preset(self, call, suggested: str | None, held=None):
        """Let the user confirm the suggested preset or pick another in Open WebUI's ask-user card.

        Returns the preset name, None when there is no answer (card closed or timed out, browser gone), HELD when the
        user typed a message instead (it is answered as a new question after this reply). Without a
        browser session (no card possible) the suggestion, else DEFAULT_PRESET, is taken."""
        labels = self._labels()
        if suggested not in labels:
            suggested = None
        if call is None:
            return suggested or self.valves.DEFAULT_PRESET
        try:
            descriptions = {p["name"]: p.get("description", "") for p in await self._api("GET", "/presets")}
        except Exception:
            descriptions = {}
        names = ([suggested] if suggested else []) + [n for n in labels if n != suggested]
        options = [
            {
                "label": labels[n] + (" (empfohlen)" if n == suggested else ""),
                "description": descriptions.get(n, ""),
            }
            for n in names
        ]
        seconds = self._card_seconds()
        question = {
            "id": "preset",
            "header": "Recherche",
            "question": "Wo soll recherchiert werden?",
            "options": options,
            "allow_other": False,
        }
        try:
            res = await _card(
                call,
                {
                    "type": "request:user_input",
                    "data": {"questions": [question], "allow_other": False, "timeout_ms": seconds * 1000},
                },
                seconds + 30,
                held,
            )
        except Exception:
            return None
        if res is HELD:
            return HELD
        answer = (
            ((res or {}).get("answers") or {}).get("preset")
            if isinstance(res, dict) and res.get("status") == "answered"
            else None
        )
        index = answer.get("option_index") if isinstance(answer, dict) and answer.get("type") == "option" else None
        return names[index] if isinstance(index, int) and 0 <= index < len(names) else None

    async def _choose(self, call, suggested: str | None, own: dict | None, depth: str, held=None):
        """The card for model "Deep Research": sources one by one, then report style and depth.

        Returns (preset, label, depth, use) with `use` = {"files": bool, "kb": bool}, a str (the reply that ends the
        turn, e.g. how to attach files), None when there is no answer, HELD when the user typed a message instead.
        Without a browser session the suggestion, else DEFAULT_PRESET, is taken. A service without `choices` (404 on
        /options) gets the one-question preset card of earlier versions."""
        try:
            opts = await self._api("GET", "/options" + (f"?preset={quote(suggested, safe='')}" if suggested else ""))
        except NotFound:
            opts = None
        if call is None or opts is None:
            picked = await self._choose_preset(call, suggested, held)
            if picked is None or picked is HELD:
                return picked
            return picked, self._labels().get(picked, picked), depth, None
        sel = opts["selected"]
        files = [f["name"] for f in (own or {}).get("files", [])]
        kbs = [c["name"] for c in (own or {}).get("collections", [])]
        asked: list[tuple[dict, list]] = []
        for src in [x for x in opts["sources"] if x["id"] != "web"] + [x for x in opts["sources"] if x["id"] == "web"]:
            on = sel["web"] if src["id"] == "web" else src["id"] in sel["mcp"]
            asked.append(
                _yes_no(
                    "src:" + src["id"],
                    src["label"],
                    f"{src['label']} verwenden? {src['description']}",
                    "In dieser Quelle suchen.",
                    "Diese Quelle nicht verwenden.",
                    bool(on) and sel["own"] != "only",
                )
            )
        asked.append(
            _yes_no(
                "files",
                "Hochgeladene Dateien",
                (
                    "Ihre hochgeladenen Dateien verwenden? Gefunden: " + ", ".join(files) + "."
                    if files
                    else "Hochgeladene Dateien verwenden? In diesem Chat sind keine Dateien hochgeladen. " + FILES_HOWTO
                ),
                "Die Dateien zuerst lesen." if files else "Ich hänge Dateien an.",
                "Ohne Dateien recherchieren." if not files else "Die Dateien nicht verwenden.",
                bool(files),
            )
        )
        if files:
            asked.append(self._pii_question())
        asked.append(
            _yes_no(
                "kb",
                "Wissensspeicher",
                (
                    "Die angehängten Wissensspeicher verwenden? Gefunden: " + ", ".join(f"«{k}»" for k in kbs) + "."
                    if kbs
                    else "Wissensspeicher verwenden? Weder an die Frage noch an das Modell ist einer angehängt. "
                    + KB_HOWTO
                ),
                "In den Wissensspeichern suchen." if kbs else "Ich hänge einen Wissensspeicher an.",
                "Ohne Wissensspeicher recherchieren." if not kbs else "Die Wissensspeicher nicht verwenden.",
                bool(kbs),
            )
        )
        styles = opts["styles"]
        asked.append(
            _choice(
                "style",
                "Art des Berichts",
                "Wie soll der Bericht aufgebaut sein? "
                + " ".join(f"{x['label']}: {x['description']}" for x in styles)
                + " Danach erstellt Deep Research einen Rechercheplan, den Sie freigeben, ändern oder verwerfen.",
                [(x["id"], x["label"], "") for x in styles],
                sel["style"],
            )
        )
        asked.append(
            _choice(
                "depth",
                "Tiefe",
                "Wie gründlich soll recherchiert werden? Die Recherche läuft nach der Freigabe im Nachtfenster. "
                + " ".join(f"{DEPTH_TITLES.get(d['id'], d['id'])}: {_depth_line(d)}" for d in opts["depths"]),
                [(d["id"], DEPTH_TITLES.get(d["id"], d["id"]), "") for d in opts["depths"]],
                depth,
            )
        )
        seconds = self._card_seconds()
        questions = [q for q, _ in asked]
        for _ in range(3):
            try:
                res = await _card(
                    call,
                    {
                        "type": "request:user_input",
                        "data": {"questions": questions, "allow_other": False, "timeout_ms": seconds * 1000},
                    },
                    seconds + 30,
                    held,
                )
            except Exception:
                return None
            if res is HELD:
                return HELD
            answers = (res or {}).get("answers") if isinstance(res, dict) and res.get("status") == "answered" else None
            if not isinstance(answers, dict):
                return None
            got = {}
            for q, values in asked:
                a = answers.get(q["id"])
                i = a.get("option_index") if isinstance(a, dict) and a.get("type") == "option" else None
                if not isinstance(i, int) or not 0 <= i < len(values):
                    return None
                got[q["id"]] = values[i]
            if got["files"] and not files:
                return ATTACH_FIRST.format(
                    what="Sie möchten Dateien verwenden, es sind aber keine angehängt.", howto=FILES_HOWTO
                )
            if got["kb"] and not kbs:
                return ATTACH_FIRST.format(
                    what="Sie möchten Wissensspeicher verwenden, es ist aber keiner angehängt.", howto=KB_HOWTO
                )
            on = {k[4:] for k, v in got.items() if k.startswith("src:") and v}
            own_on = got["files"] or got["kb"]
            if got.get("pii") == PII_PERSONAL and got["files"]:
                on = set()  # personal data in the files: documents only
            if on or own_on:
                break
            first = dict(questions[0])
            first["question"] = "Bitte wählen Sie mindestens eine Quelle. " + asked[0][0]["question"]
            questions = [first] + questions[1:]
        else:
            return None
        res = await self._api(
            "POST",
            "/options/resolve",
            {
                "web": "web" in on,
                "mcp": sorted(on - {"web"}),
                # nothing attached: the default mode (the selection can still match a preset of the file)
                "own": ("prefer" if on else "only") if own_on else ("off" if files or kbs else "prefer"),
                "style": got["style"],
                "own_attached": own_on,
            },
        )
        use = {"files": got["files"], "kb": got["kb"], "out": bool(on)}
        if got["files"] and "pii" in got:
            use["pii"] = got["pii"]
        return res["preset"], res["label"], got["depth"], use

    def _pii_question(self) -> tuple[dict, list]:
        """The card's question whether the uploaded files hold personal data (with the Anony-Mate link)."""
        link = self.valves.ANONYMATE_URL.strip()
        items = [
            (v, label, d + (f" Anony-Mate: {link}" if v == PII_PSEUDO and link else "")) for v, label, d in PII_CHOICES
        ]
        question, values = _choice(
            "pii",
            "Personendaten",
            "Enthalten die hochgeladenen Dateien Personendaten? Mit Personendaten wird nur in Ihren Dokumenten "
            "recherchiert; pseudonymisieren Sie die Dateien sonst vorher mit Anony-Mate"
            + (f" ({link})" if link else "")
            + ". Dateien ohne Personendaten werden vor dem Start automatisch geprüft.",
            items,
            PII_PERSONAL,  # the card marks the first option "Empfohlen": the protective answer, never "no data"
        )
        return question, values

    async def _precheck(self, request, user: dict, body: dict, chat_files: list, use: dict | None) -> dict:
        """Check the uploaded file texts for personal data in the service (GLiNER, `POST /privacy/check`).

        The text is the one the model sees (Open WebUI's extracted `content`, Markdown from Docling for PDF and
        Word). Returns {"status": "clean" | "found" | "unavailable", "findings": [...], "files": [names]}."""
        own = _filter_own(await self._collect_own(request, user, body, chat_files, True), use)
        files = [{"name": f["name"], "text": f.get("text", "")} for f in (own or {}).get("files", [])]
        if not files:
            return {"status": "clean", "findings": [], "files": []}
        try:
            res = await self._api("POST", "/privacy/check", {"files": files, "user_id": (user or {}).get("id")})
        except Exception as e:  # an older service, or the service is down: the user decides on the card
            logger.warning("personal-data pre-check failed (%s: %s)", type(e).__name__, str(e)[:200])
            res = {}
        status = res.get("status") if isinstance(res, dict) else None
        findings = [f for f in (res.get("findings") or []) if isinstance(f, dict)] if status == "found" else []
        return {
            "status": status if status in ("clean", "found") else "unavailable",
            "findings": findings,
            "files": [f["name"] for f in files],
        }

    async def _ask_web(self, call, text: str, held=None):
        """Findings (or a failed check) on the card: continue with web search? True, False, None (no answer), HELD."""
        seconds = self._card_seconds()
        question, values = _choice(
            "pii_web",
            "Personendaten",
            text + " Trotzdem mit Websuche und Fachdatenbanken recherchieren?",
            [
                (False, DOCS_ONLY, "Es wird nur in Ihren Dokumenten recherchiert."),
                (
                    True,
                    WEB_ON,
                    "Suchanfragen, Seitenabrufe und Datenbankabfragen werden geprüft und mit Personendaten "
                    "nicht gesendet.",
                ),
            ],
            False,
        )
        try:
            res = await _card(
                call,
                {
                    "type": "request:user_input",
                    "data": {"questions": [question], "allow_other": False, "timeout_ms": seconds * 1000},
                },
                seconds + 30,
                held,
            )
        except Exception:
            return None
        if res is HELD:
            return HELD
        answer = (
            ((res or {}).get("answers") or {}).get("pii_web")
            if isinstance(res, dict) and res.get("status") == "answered"
            else None
        )
        index = answer.get("option_index") if isinstance(answer, dict) and answer.get("type") == "option" else None
        return values[index] if isinstance(index, int) and 0 <= index < len(values) else None

    async def _sends_out(self, preset: str) -> bool:
        """Does the preset search the web or call MCP servers (a preset model; the card knows it from the answers)?"""
        try:
            sel = (await self._api("GET", "/options?preset=" + quote(preset, safe="")))["selected"]
            return sel.get("own") != "only" and bool(sel.get("web") or sel.get("mcp"))
        except Exception:  # an older service, or no choices configured: assume it does
            return True

    async def _privacy(
        self,
        call,
        request,
        user: dict,
        body: dict,
        chat_files: list,
        own: dict | None,
        use: dict | None,
        preset: str,
        held=None,
    ):
        """The personal-data decision of the card for the uploaded files (before the plan; docs/privacy.md).

        "Ja / nicht pseudonymisieren": documents only. "Nein" or "pseudonymisiert" (or no card: a preset model, no
        browser): GLiNER pre-check of the file texts; findings or a failed check are shown on the card ("continue
        with web?"); without a card they mean documents only. Returns the privacy record (knowledge bases are added
        by `_with_knowledge`; {} without files), None when there was no answer, HELD when the user typed a message
        instead."""
        files = [f["name"] for f in (own or {}).get("files", [])]
        if not files:
            return {}
        answer = (use or {}).get("pii") or "unasked"
        privacy = {"answer": answer, "files": files, "precheck": "skipped", "findings": [], "at": time.time()}
        if answer == PII_PERSONAL:
            return {**privacy, "own_only": True, "reason": PII_REASONS["personal"]}
        out = use.get("out", True) if use is not None else await self._sends_out(preset)
        if not out:  # documents only anyway: nothing leaves the service
            return privacy
        check = await self._precheck(request, user, body, chat_files, use)
        privacy.update(precheck=check["status"], findings=check["findings"][:20])
        if check["status"] == "clean":
            return privacy
        text = (
            _findings_text(check["findings"])
            if check["status"] == "found"
            else "Die hochgeladenen Dateien konnten nicht auf Personendaten geprüft werden."
        )
        web = await self._ask_web(call, text, held) if call is not None else False
        if web is None or web is HELD:
            return web
        privacy["continue_with_web"] = web if call is not None else None
        if not web:
            privacy.update(own_only=True, reason=PII_REASONS[check["status"]])
        return privacy

    @staticmethod
    def _with_knowledge(privacy: dict | None, knowledge: list[dict], manager_url: str = "") -> dict | None:
        """The privacy record with the knowledge bases' declarations: one with personal data means documents only."""
        if not privacy and not knowledge:
            return None
        out = {**(privacy or {"answer": "unasked", "files": [], "precheck": "skipped", "findings": []})}
        out["knowledge"] = knowledge
        personal = [k for k in knowledge if k.get("used") and k.get("personal_data")]
        if personal:
            declared = [k["name"] for k in personal if k.get("declaration") == "declared"]
            key, names = ("knowledge", declared) if declared else ("knowledge_unknown", [k["name"] for k in personal])
            out["own_only"] = True
            out["reason"] = out.get("reason") or PII_REASONS[key].format(
                names=", ".join(f"«{n}»" for n in names), declare=declare_hint(manager_url)
            )
        return out

    async def _decide(self, call, can_change: bool, held=None) -> tuple[str, str]:
        """Ask the user what happens with the plan.

        Open WebUI's ask-user card (`request:user_input`, buttons only, no free text), for "Ändern" followed by an
        input dialog for the change. Returns ("approve" | "change" | "discard", change text), ("open", "") when
        there is no answer (card cancelled or timed out, browser gone), or ("none", "") without a browser at all.
        """
        if call is None:
            return "none", ""
        seconds = self._card_seconds()
        options = [(APPROVE, "Die Recherche wird im Nachtfenster ausgeführt; der Bericht erscheint in diesem Chat.")]
        if can_change:
            options.append(
                (CHANGE, "Sie beschreiben, was anders sein soll; der Plan wird angepasst und erneut vorgelegt.")
            )
        options.append((DISCARD, "Keine Recherche starten."))
        question = {
            "id": "plan",
            "header": "Rechercheplan",
            "question": "Wie möchten Sie mit dem Plan fortfahren?",
            "options": [{"label": label, "description": d} for label, d in options],
            "allow_other": False,
        }

        async def ask(event: dict):
            try:
                return await _card(call, event, seconds + 30, held)  # the card closes itself after `seconds`
            except Exception:
                return None

        while True:
            res = await ask(
                {
                    "type": "request:user_input",
                    "data": {"questions": [question], "allow_other": False, "timeout_ms": seconds * 1000},
                }
            )
            if res is HELD:
                return "held", ""
            answer = (
                ((res or {}).get("answers") or {}).get("plan")
                if isinstance(res, dict) and res.get("status") == "answered"
                else None
            )
            index = answer.get("option_index") if isinstance(answer, dict) and answer.get("type") == "option" else None
            if not isinstance(index, int) or not 0 <= index < len(options):
                return "open", ""
            choice = options[index][0]
            if choice == APPROVE:
                return "approve", ""
            if choice == DISCARD:
                return "discard", ""
            change = await ask(
                {
                    "type": "input",
                    "data": {
                        "title": "Plan ändern",
                        "message": "Was soll am Plan geändert werden?",
                        "placeholder": "z. B. Teil 3 weglassen, nur Basel-Stadt, Zeitraum ab 2020",
                    },
                }
            )
            if change is HELD:
                return "held", ""
            if isinstance(change, str) and change.strip():
                return "change", change.strip()
            # dialog cancelled or empty: back to the choice

    async def pipe(
        self,
        body: dict,
        __user__: dict,
        __event_emitter__=None,
        __chat_id__=None,
        __message_id__=None,
        __task__=None,
        __request__=None,
        __files__=None,
        __metadata__=None,
        __event_call__=None,
    ):
        if __task__:
            return self._task_reply(str(__task__), body)
        REQUEST_ID.set(request_id(__chat_id__, __message_id__))  # this turn's task only (Open WebUI runs one per call)
        if await _other_reply_running(__chat_id__, __message_id__, OPEN_REPLY_MAX_AGE):
            return BUSY

        async def status(text: str, done: bool = False):
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": text, "done": done}})

        async def hold(text: str) -> str:
            """Text of a message that the service replaces with the report later. Open WebUI renders the stored `output`
            of a message in preference to its `content` (`ContentRenderer.svelte`), and the delivery writes `content`.
            So the text goes out as a `replace` event (stored as content, output stays empty) and the pipe returns
            nothing. Exception: with hidden tool results (0.13.1+, see `_hidden_results`) Open WebUI puts them into the
            message's `output`, so `output` is not empty and the bubble would render empty. Then the text is returned as
            the answer (the `output` has a text item, the bubble shows it, and the history rebuilt from `output` keeps
            our marker); the delivery must then replace `output` too (docs/integration.md section 9)."""
            if not __event_emitter__ or hidden:
                return text
            await __event_emitter__({"type": "replace", "data": {"content": text}})
            return ""

        async def held() -> bool:
            return await _has_queued_message(__chat_id__, __message_id__)

        messages = body.get("messages") or []
        hidden = _hidden_results(messages)
        messages = _drop_regeneration(messages, __metadata__)
        turn = _last_user(messages)
        text = _text(messages[turn].get("content")) if turn >= 0 else ""
        # Open WebUI rewrites the last message when files are attached (retrieval context, <attached_files> tags). The
        # user's own words are in the message object it received from the browser.
        typed = ((__metadata__ or {}).get("user_message") or {}).get("content")
        text = ATTACHED.sub("", typed if isinstance(typed, str) and typed.strip() else text)
        chat_files = list(__files__ or (__metadata__ or {}).get("files") or body.get("files") or [])
        preset = body.get("model", "").split(".")[-1]
        choose = preset not in self._labels()  # model "Deep Research": the preset is chosen per task
        st: dict = {}
        label = ""  # model "Deep Research": the chosen preset or selection, named in the plan
        use = None  # model "Deep Research": {"files": bool, "kb": bool}, what the user wants of the chat's own sources
        uid = (__user__ or {}).get("id") or "?"

        async def submit(st: dict, shown: str = "") -> str:
            """Queue the job of the approved plan for the night window (for now every research runs at night).

            `shown`: the approved plan as shown; it stays in the message as a collapsed block until the report."""
            use = st.get("use") if isinstance(st.get("use"), dict) else None
            own, knowledge = await self._own(__request__, __user__, body, chat_files, with_text=True, use=use)
            # the decision of the plan step, with the knowledge bases checked again (the service keeps own_only)
            privacy = self._with_knowledge(_privacy_of(st), knowledge, await self._governance_url(__request__))
            job = await self._api(
                "POST",
                "/jobs",
                {
                    "draft_id": st["draft"],
                    "user_id": uid,
                    "chat_id": __chat_id__,
                    "message_id": __message_id__,
                    "when": "night",
                    **({"own_sources": own} if own else {}),
                    **({"privacy": privacy} if privacy else {}),
                },
            )
            st.clear()
            st.update({"state": "job", "job": job["job_id"]})
            own_note = (
                "\n\n" + "\n".join(_own_lines(job.get("own_sources"))) if _own_lines(job.get("own_sources")) else ""
            )
            return await hold(
                f"Auftrag eingereiht für das Nachtfenster ({job['window']}). Der Bericht erscheint "
                "in diesem Chat, sobald er fertig ist." + own_note + _plan_details(shown) + _marker(st)
            )

        async def change(st: dict, instruction: str) -> tuple[dict, dict | None]:
            await status("Passe den Plan an")
            res = await self._api(
                "POST", f"/plans/{quote(st['draft'], safe='')}/edit", {"instruction": instruction, "user_id": uid}
            )
            st["edits"] = st.get("edits", 0) + 1
            await status("Plan angepasst", done=True)
            return res["plan"], res.get("own_sources")

        async def review(plan: dict, own_info: dict | None, st: dict) -> str:
            """Show the plan and let the user decide in the card: start, change (plan shown again) or discard."""
            while True:
                privacy = _privacy_of(st)
                shown = _with_preset(
                    _render_plan(plan, st["depth"], own_info, privacy),
                    st.get("label", ""),
                    bool(privacy and privacy.get("own_only")),
                )
                if __event_call__ is not None and __event_emitter__:
                    await __event_emitter__(
                        {"type": "replace", "data": {"content": shown}}
                    )  # visible while the card is open
                choice, instruction = await self._decide(__event_call__, st.get("edits", 0) < 3, held)
                await status(
                    DECISION_STATUS.get(choice, "") or f"Änderungswunsch: {_plain(instruction, 120)}", done=True
                )
                if choice in ("held", "open"):
                    # The user typed instead of clicking (Open WebUI answers that message after this reply, with this
                    # reply as its parent), or the card got no answer. The marker keeps the plan, so the next message
                    # approves, cancels or changes it.
                    return (
                        shown
                        + (
                            "\n\n*Ihre Nachricht wird als Änderungswunsch zum Plan behandelt."
                            if choice == "held"
                            else "\n\n*Keine Freigabe erhalten, es wurde noch keine Recherche gestartet. Eine "
                            "Nachricht mit Ihrem Änderungswunsch passt den Plan an."
                        )
                        + " Mit **freigeben** starten Sie die Recherche, mit **abbrechen** verwerfen Sie den Plan.*"
                        + _marker({**st, "state": "plan"})
                    )
                if choice == "none":  # no browser session, no card: no answer counts as no
                    return (
                        shown + "\n\n*Keine Freigabe erhalten, es wurde keine Recherche gestartet. "
                        "Stellen Sie die Frage erneut, um neu zu beginnen.*"
                    )
                if choice == "approve":
                    return await submit(st, shown)
                if choice == "discard":
                    return shown + "\n\n*Plan verworfen, es wurde keine Recherche gestartet.*"
                plan, own_info = await change(st, instruction)

        try:
            st = await _state_of_chat(messages, __chat_id__, __metadata__)
            # --- a plan that was not decided in the card because the user typed a message: that message answers it
            if st.get("state") == "plan":
                if _is_word(text, CANCEL_WORDS):
                    return "*Plan verworfen, es wurde keine Recherche gestartet.*"
                if _is_word(text, APPROVE_WORDS):
                    return await submit(st)
                if st.get("edits", 0) >= 3:
                    return (
                        "Der Plan wurde schon dreimal angepasst und kann nicht mehr geändert werden. Schreiben Sie "
                        "**freigeben** oder **abbrechen**." + _marker(st)
                    )
                plan, own_info = await change(st, text)
                return await review(plan, own_info, st)

            # --- running / finished job: report status or result
            if st.get("state") == "job":
                if _is_word(text, CANCEL_WORDS):
                    try:
                        await self._api("POST", _jpath(f"/jobs/{quote(st['job'], safe='')}/cancel", uid))
                        return CANCELLED
                    except UserError:
                        pass  # it has ended already: show what there is
                job = await self._api("GET", _jpath(f"/jobs/{quote(st['job'], safe='')}", uid))
                if job["status"] == "done":
                    return await self._publish(job, __event_emitter__, __user__, __request__)
                if job["status"] == "error":
                    return f"Die Recherche ist fehlgeschlagen: {_plain(job.get('error'), 500)}"
                if job["status"] == "cancelled":
                    return CANCELLED
                last = _plain(job["events"][-1]["text"], 300) if job["events"] else "wartet in der Warteschlange"
                return (
                    f"Die Recherche läuft noch ({job['status']}: {last}). Der Bericht erscheint in diesem Chat. "
                    "Schreiben Sie **abbrechen**, um sie abzubrechen." + _marker(st)
                )

            # --- new task (or answers to clarifying questions)
            depth = next((d for d, rx in DEPTH_WORDS.items() if rx.search(text)), self.valves.DEFAULT_DEPTH)
            own, knowledge = await self._own(
                __request__, __user__, body, chat_files, with_text=False
            )  # previews: enough to clarify and plan
            privacy = None
            if st.get("state") == "clarify":
                task, depth = st["task"] + "\n\nPräzisierungen: " + text, st.get("depth", depth)
                use = st.get("use") if isinstance(st.get("use"), dict) else None
                own = _filter_own(own, use)
                if use and not use.get("kb", True):
                    knowledge = []
                privacy = _privacy_of(st)
                if choose:  # the preset chosen before the questions (the service refuses an unknown one)
                    preset = st.get("preset") if isinstance(st.get("preset"), str) else self.valves.DEFAULT_PRESET
                    label = st.get("label") if isinstance(st.get("label"), str) else ""
                    if label:
                        await status(_decision_line(label, depth), done=True)
                await status("Antworten auf die Rückfragen übernommen", done=True)
                covered = set((privacy or {}).get("files") or [])
                current_files = [f["name"] for f in (own or {}).get("files", [])]
                if current_files and not (privacy and privacy.get("own_only")) and set(current_files) - covered:
                    if (use or {}).get("pii") != PII_PERSONAL and (use is None or use.get("out", True)):
                        await status("Prüfe die Dateien auf Personendaten")
                    privacy = await self._privacy(
                        __event_call__, __request__, __user__, body, chat_files, own, use, preset, held
                    )
                    if privacy is HELD or privacy is None:
                        return "*Keine Antwort zu den Personendaten erhalten, es wurde keine Recherche gestartet. " + (
                            "Ihre neue Nachricht wird als neue Frage behandelt.*"
                            if privacy is HELD
                            else "Stellen Sie die Frage erneut, um neu zu beginnen.*"
                        )
                    if privacy.get("own_only"):
                        await status("Nur Dokumente: Personendaten", done=True)
            else:
                task = text
                await status("Prüfe, ob Rückfragen nötig sind")
                c = await self._api(
                    "POST",
                    "/clarify",
                    {
                        "task": task,
                        **({"suggest_preset": True} if choose else {"preset": preset}),
                        "depth": depth,
                        **({"own_sources": own} if own else {}),
                    },
                )
                if choose:
                    await status("Wählen Sie Quellen und Bericht", done=True)
                    picked = await self._choose(__event_call__, c.get("preset"), own, depth, held)
                    if picked is HELD:
                        return (
                            "*Keine Auswahl erhalten, es wurde keine Recherche gestartet. Ihre neue Nachricht wird als "
                            "neue Frage behandelt.*"
                        )
                    if picked is None:
                        return (
                            "*Keine Auswahl erhalten, es wurde keine Recherche gestartet. "
                            "Stellen Sie die Frage erneut, um neu zu beginnen.*"
                        )
                    if isinstance(picked, str):  # e.g. files wanted but none attached: how to attach them
                        return picked
                    preset, label, depth, use = picked
                    own = _filter_own(own, use)
                    if use and not use.get("kb", True):
                        knowledge = []
                    await status(_decision_line(label, depth), done=True)  # the choice stays visible in the trail
                if (
                    own
                    and own.get("files")
                    and (use or {}).get("pii") != PII_PERSONAL
                    and (use is None or use.get("out", True))
                ):
                    await status("Prüfe die Dateien auf Personendaten")
                privacy = await self._privacy(
                    __event_call__, __request__, __user__, body, chat_files, own, use, preset, held
                )
                if privacy is HELD or privacy is None:
                    return "*Keine Antwort zu den Personendaten erhalten, es wurde keine Recherche gestartet. " + (
                        "Ihre neue Nachricht wird als neue Frage behandelt.*"
                        if privacy is HELD
                        else "Stellen Sie die Frage erneut, um neu zu beginnen.*"
                    )
                if privacy.get("own_only"):
                    await status("Nur Dokumente: Personendaten", done=True)
                if c["questions"]:
                    await status("Rückfragen", done=True)
                    qs = "\n".join(f"{i}. {_plain(q)}" for i, q in enumerate(c["questions"], 1))
                    assume = (
                        ("\n\nOhne Antwort gehe ich davon aus: " + "; ".join(_plain(a) for a in c["assumptions"]))
                        if c["assumptions"]
                        else ""
                    )
                    return (
                        f"Bevor ich den Rechercheplan erstelle:\n\n{qs}{assume}\n\nAntworten Sie kurz "
                        "(oder mit **weiter**, um mit diesen Annahmen fortzufahren)."
                    ) + _marker(
                        {
                            "state": "clarify",
                            "task": task,
                            "depth": depth,
                            **({"preset": preset, "label": label} if choose else {}),
                            **({"use": use} if use else {}),
                            **({"privacy": privacy} if privacy else {}),
                        }
                    )
            privacy = self._with_knowledge(privacy, knowledge, await self._governance_url(__request__))
            await status("Erstelle Rechercheplan")
            res = await self._api(
                "POST",
                "/plans",
                {
                    "task": task,
                    "preset": preset,
                    "depth": depth,
                    "user_id": uid,
                    **({"own_sources": own} if own else {}),
                    **({"privacy": privacy} if privacy else {}),
                },
            )
            await status("Plan erstellt", done=True)
            st = {
                "state": "plan",
                "draft": res["draft_id"],
                "depth": depth,
                **({"use": use} if use else {}),
                **({"privacy": privacy} if privacy else {}),
            }
            if choose:
                st["label"] = label
            return await review(res["plan"], res.get("own_sources"), st)
        except Exception as e:
            if isinstance(e, NotFound):
                st = {}  # job or draft vanished: drop the marker so the next message starts anew
                msg = "Die Recherche wurde im Dienst nicht gefunden. Bitte stellen Sie die Frage neu."
            else:
                msg = str(e) if isinstance(e, UserError) else f"Deep Research ist nicht verfügbar: {e}"
            await status("Hinweis" if isinstance(e, UserError) else "Fehler", done=True)
            if st.get("state") == "job":  # a job exists: the service delivers its report into this message later
                return await hold(msg + _marker(st))
            return msg + (_marker(st) if st.get("state") == "clarify" else "")  # a plan without an answer is not kept

    async def _publish(self, job: dict, emitter, user: dict, request) -> str:
        """The report of a finished job for this message: one `source` event per source (Open WebUI shows `[n]` as a
        citation badge of the n-th source and lists the sources under the message) and the Word file as a message file.
        Returns the report text, or DELIVERED when the service wrote it into the job's message already. Sources and
        file are best effort; the text is always returned."""
        text = job.get("ui_report") or job["report"]
        if emitter:
            # The service delivers the report into the same message through the image's delivery route. If it did,
            # the sources are there already; stored twice they would double the list and shift nothing but confuse.
            for _ in range(10):
                if job.get("delivery") or not job.get("id"):
                    break
                await asyncio.sleep(min(self.valves.POLL_SECONDS, 2))
                job = await self._api("GET", _jpath(f"/jobs/{job['id']}", (user or {}).get("id") or "?"))
            delivered = job.get("delivery") == "ok"
            if delivered:  # the report is in the job's own message: point there, do not repeat it
                text = DELIVERED
            for event in [] if delivered else job.get("owui_events") or []:  # [n] is the n-th event
                await emitter(event)
            if job.get("docx") and request is not None and (user or {}).get("id"):
                try:
                    data = await self._download(_jpath(job["docx"], user["id"]))
                    name = _filename(job)
                    item = await store_user_file(request, user["id"], name, data, DOCX)
                    await emitter({"type": "files", "data": {"files": [item]}})
                except Exception as e:  # the report is more important than the file
                    text += f"\n\n*Die Word-Datei konnte nicht angehängt werden ({type(e).__name__}).*"
        return text
