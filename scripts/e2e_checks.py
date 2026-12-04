#!/usr/bin/env python3
"""Asserting checks against a local Open WebUI stack (same .env and accounts as e2e_owui.py). Exit code 1 on a failure.

scripts/e2e_checks.py admin-key FILE.txt
    the service's admin API key (OWUI_API_KEY) still reads a knowledge base of a normal user
    (POST /api/v1/retrieval/query/collection, response documents/metadatas/distances with file_id and name) and a file
    date (GET /api/v1/files/{id}, created_at), and a normal user is still refused on another user's knowledge base.
    Needs the permission workspace.knowledge for the test user.
scripts/e2e_checks.py queued-message
    Open WebUI holds a message the user types while a reply is still running (0.13.5: only a request with
    `queue: true`, which the browser sends) and answers it after the reply. The pipe's reply is open for as long as its
    plan card is (a card has no free text), so the pipe polls for a held message and ends its turn at once, keeping the
    plan in its state marker. Two chats, each with two messages typed while the plan card is open (they arrive as one
    text, joined by a blank line): change requests ("Teil 3 weglassen", "Nur Basel-Stadt") must edit the plan and queue
    the job; a status question followed by "abbrechen" must discard it.
scripts/e2e_checks.py second-turn
    A turn posted without `queue: true` while the plan card is open (stale second tab, API client; 0.13.4 held it,
    0.13.5 does not) must not start a second research: the pipe answers "läuft bereits eine Antwort", the first
    reply goes on and exactly one job is queued.
scripts/e2e_checks.py night CHAT_ID [--pipe]
    After a night run was delivered into CHAT_ID (from `e2e_owui.py say --approve`): the stored message has the
    report, unique sources in order, no marker and an empty `output`; the Word action
    attaches one file the owner can download, a second click attaches nothing. With --pipe (daytime path: the service
    delivers nothing, the user asks again) the last answer is checked and the Word file must be attached already.
scripts/e2e_checks.py chat-saves CHAT_ID [--stale]
    Open WebUI 0.13.5 keeps messages in `chat_message` rows and merges a saved history into them (`update_chat_by_id`:
    only changed messages are written). On a chat whose queued message was delivered (`night`): a `{models, files}`
    save, an empty history patch, a full history of an up-to-date copy (what `saveChatHandler` sends) and a patch
    with one changed user message leave the delivered message (text, sources,
    `output`, files) as it is, the save's response carries the history, and the chat is readable with a normal
    `GET /api/v1/chats/{id}` (`chat.history`). With --stale (destroys the delivered text) a full-history save from a
    page that missed the delivery is checked too: the incoming copy replaces it (unchanged since 0.12.4).
scripts/e2e_checks.py hidden-context
    Open WebUI 0.13.1 appends hidden tool results (here: the knowledge base attached to the model) after the user's
    message, so the pipe sees a tool message last, and stores a queued message with hidden tool results only. Four
    turns: clarifying question, "weiter" (job queued), status question, "abbrechen". Fails if no hidden tool results
    occur (attach a knowledge base to bebbi_deep_research.auto and leave its builtin tools on; restart Open WebUI after
    changing the model: it caches the model list), if the queued message would render empty (`output` renders in
    preference to `content`), or if a later turn does not find the job.
"""

import re
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e2e_owui as e  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool) -> None:
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        FAILS.append(name)


def admin_key(path: str) -> None:
    env = e.load_env()
    user = e.Client(env)
    admin_user = e.Client(env, admin=True)
    created: list[tuple[e.Client, str]] = []
    try:
        kb = user.create_kb("E2E admin key", [path])["id"]
        created.append((user, kb))
        admin = httpx.Client(
            base_url=env.get("OWUI_PUBLIC_URL", "http://localhost:3000"),
            headers={"Authorization": "Bearer " + env["OWUI_API_KEY"]},
            timeout=60,
        )
        r = admin.post("/api/v1/retrieval/query/collection", json={"collection_names": [kb], "query": "Frist", "k": 3})
        check(f"admin key reads a user's knowledge base ({r.status_code})", r.status_code == 200)
        d = r.json() if r.status_code == 200 else {}
        check(
            "response has documents, metadatas, distances", all(k in d for k in ("documents", "metadatas", "distances"))
        )
        md = (d.get("metadatas") or [[]])[0]
        check("metadata has file_id and name", bool(md) and "file_id" in md[0] and "name" in md[0])
        if md:
            f = admin.get(f"/api/v1/files/{md[0]['file_id']}")
            ok = f.status_code == 200 and "created_at" in f.json()
            check(f"admin key reads a file record with created_at ({f.status_code})", ok)
        other = admin_user.create_kb("E2E admin only", [path])["id"]
        created.append((admin_user, other))
        r = user.http.post("/api/v1/retrieval/query/collection", json={"collection_names": [other], "query": "x"})
        check(f"a normal user is refused on another user's knowledge base ({r.status_code})", r.status_code == 403)
    finally:
        for owner, kb_id in created:  # leave the instance as found
            owner.http.delete(f"/api/v1/knowledge/{kb_id}/delete")


def _output_kinds(message: dict) -> list[str]:
    return [("hidden " if o.get("hidden") else "") + str(o.get("type")) for o in message.get("output") or []]


def hidden_context() -> None:
    """Three turns on a model with hidden tool results (knowledge base attached to the model, builtin tools on)."""
    env = e.load_env()
    cl = e.Client(env)
    model = "bebbi_deep_research.auto"
    cid = cl.new_chat(model)
    sio = cl.open_session()

    def turn(text: str) -> tuple[str, dict]:
        aid, answer = cl.say(cid, text, model, session_id=sio.session_id)
        return answer, cl.get_chat(cid)["chat"]["history"]["messages"][aid]

    try:
        first, m1 = turn("Welche Rechtsgrundlagen gelten für Videoüberwachung?")
        check("turn 1 asks clarifying questions", "Bevor ich den Rechercheplan erstelle" in first)
        hidden = any(k.startswith("hidden function_call") for k in _output_kinds(m1))
        check(f"hidden tool results were present (output: {_output_kinds(m1)})", hidden)
        second, m2 = turn("weiter")
        check("turn 2 goes on to the queued job", "Auftrag eingereiht" in second)
        kinds = _output_kinds(m2)
        # Open WebUI renders `output` in preference to `content` (ContentRenderer.svelte): a non-empty output without a
        # text item shows an empty bubble
        check(f"queued message renders: output is empty or has a text item ({kinds})", not kinds or "message" in kinds)
        third, m3 = turn("Ist der Bericht schon fertig?")
        check(
            "turn 3 reports the queued job (state survived the hidden tool results)",
            "Die Recherche läuft noch" in third,
        )
        fourth, _ = turn("abbrechen")
        check("turn 4 cancels the job", "abgebrochen" in fourth)
    finally:
        sio.disconnect()


def _post_turn(
    cl: "e.Client", chat_id: str, text: str, model: str, session_id: str, queue: bool = True
) -> httpx.Response:
    """A user turn sent like the browser does while a reply is running: parent is the open assistant message.

    Since Open WebUI 0.13.5 the backend queues a message only when the request says `queue: true` (the browser sets it
    for a message it shows as pending, `Chat.svelte`); 0.13.4 queued every message that arrived while a reply ran."""
    hist = cl.get_chat(chat_id)["chat"]["history"]
    parent = hist.get("currentId")
    uid, aid = str(uuid.uuid4()), str(uuid.uuid4())
    user = {
        "id": uid,
        "parentId": parent,
        "childrenIds": [],
        "role": "user",
        "content": text,
        "timestamp": int(time.time()),
        "models": [model],
    }
    msgs = [{"role": m["role"], "content": m["content"]} for m in cl.path(cl.get_chat(chat_id))]
    payload = {
        "model": model,
        "messages": msgs + [{"role": "user", "content": text}],
        "stream": True,
        "chat_id": chat_id,
        "id": aid,
        "message_ids": [{"model_id": model, "message_id": aid, "modelIdx": 0}],
        "session_id": session_id,
        "parent_id": parent,
        **({"queue": True} if queue else {}),
        "user_message": user,
        "background_tasks": {"follow_up_generation": False},
        "features": {},
        "params": {},
    }
    return cl.http.post("/api/chat/completions", json=payload)


def _wait(cond, timeout: float = 120.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(1)
    return False


def _queued_case(env: dict, model: str, held: list[str], label: str, check_turns) -> None:
    """First turn of a new chat with the plan card held open for 40 s; `held` are typed meanwhile, one after the other.
    The pipe must end its turn at once (not wait for the card), keeping the plan in its marker; `check_turns(first,
    second, sio)` then judges the answer to the held messages."""
    cl = e.Client(env)
    cid = cl.new_chat(model)
    sio = cl.open_session(delay=40)
    first: dict = {}

    def run_first() -> None:
        aid, text = cl.say(
            cid,
            "Welche Hitzeschutzmassnahmen hat die Stadt Basel beschlossen? Kurze, schnelle Recherche.",
            model,
            session_id=sio.session_id,
        )
        first.update(aid=aid, text=text)

    def messages() -> dict:
        return cl.get_chat(cid)["chat"]["history"]["messages"]

    def answered() -> bool:
        return any(
            m["role"] == "assistant" and m.get("done") and m["id"] != first.get("aid") and m.get("content")
            for m in messages().values()
        )

    t = threading.Thread(target=run_first)
    t.start()
    try:
        _wait(lambda: any("Rechercheplan" in c for c in sio.replaced), 240)  # the plan card is open
        time.sleep(3)
        started = time.time()
        for text in held:
            r = _post_turn(cl, cid, text, model, sio.session_id)
            body = r.json() if r.status_code == 200 else {}
            check(
                f"[{label}] {text!r} typed while the card is open is held ({r.status_code} {body})",
                body.get("queued") is True,
            )
        pending = [
            m for m in messages().values() if m["role"] == "user" and (m.get("meta") or {}).get("status") == "pending"
        ]
        check(
            f"[{label}] held messages are stored with meta.status=pending ({len(pending)})", len(pending) == len(held)
        )
        t.join(120)
        took = time.time() - started
        check(f"[{label}] the first reply ends without waiting for the card ({took:.0f} s of 40 s)", took < 25)
        check(
            f"[{label}] it keeps the plan for the held message ({first.get('text', '')[-60:]!r})",
            "Änderungswunsch" in first.get("text", ""),
        )
        check(f"[{label}] held messages are answered afterwards", _wait(answered, 90))
        h = messages()
        second = [m for m in h.values() if m["role"] == "assistant" and m["id"] != first.get("aid")]
        text = second[0]["content"] if second else ""
        check_turns(first, text, sio)
        check(
            f"[{label}] no message is left pending",
            not [m for m in h.values() if (m.get("meta") or {}).get("status") == "pending"],
        )
    finally:
        sio.disconnect()


def queued_message() -> None:
    env = e.load_env()
    model = "bebbi_deep_research.auto"

    def as_change(first: dict, text: str, sio) -> None:
        # two held messages arrive as one text, "A\n\nB". The scripted agent puts the instruction into the plan title; a
        # real model rewrites the plan, so a second, different plan text counts as well
        plans = [c for c in sio.replaced if "Rechercheplan" in c]
        edited = [c for c in plans if "Teil 3 weglassen" in c and "Nur Basel-Stadt" in c] or (
            len(plans) > 1 and len(set(plans)) > 1
        )
        check(f"[change request] the plan was edited and shown again ({len(set(plans))} plan texts)", bool(edited))
        check(
            f"[change request] the answer is the queued job, not a new research ({text[:60]!r})",
            "Auftrag eingereiht" in text,
        )

    _queued_case(env, model, ["Teil 3 weglassen", "Nur Basel-Stadt"], "change request", as_change)

    def as_discard(first: dict, text: str, sio) -> None:
        check(f"[cancel word] 'abbrechen' as the last paragraph discards the plan ({text[:60]!r})", "verworfen" in text)

    _queued_case(env, model, ["Wie ist der Stand?", "abbrechen"], "cancel word", as_discard)


def second_turn() -> None:
    """A turn posted without `queue: true` while the plan card is open (a stale second tab, an API client) must not
    start a second research: the pipe answers that it is busy, the open card is decided once, one job results."""
    env = e.load_env()
    model = "bebbi_deep_research.auto"
    cl = e.Client(env)
    cid = cl.new_chat(model)
    sio = cl.open_session(delay=40)
    first: dict = {}

    def run_first() -> None:
        aid, text = cl.say(
            cid,
            "Welche Hitzeschutzmassnahmen hat die Stadt Basel beschlossen? Kurze, schnelle Recherche.",
            model,
            session_id=sio.session_id,
        )
        first.update(aid=aid, text=text)

    def messages() -> dict:
        return cl.get_chat(cid)["chat"]["history"]["messages"]

    th = threading.Thread(target=run_first)
    th.start()
    try:
        _wait(lambda: any("Rechercheplan" in c for c in sio.replaced), 240)  # the plan card is open
        time.sleep(3)
        r = _post_turn(cl, cid, "Und was kostet das?", model, sio.session_id, queue=False)
        body = r.json() if r.status_code == 200 else {}
        check(
            f"a post without queue is not held ({r.status_code} {body})",
            r.status_code == 200 and not body.get("queued"),
        )
        busy = lambda: [  # noqa: E731
            m
            for m in messages().values()
            if m["role"] == "assistant" and "läuft bereits eine Antwort" in (m.get("content") or "")
        ]
        check("the second turn is answered with the busy note", _wait(lambda: bool(busy()), 120))
        th.join(300)
        check("the first reply goes on (the plan is decided once)", "research-agent:" in first.get("text", ""))
        jobs = [
            m
            for m in messages().values()
            if m["role"] == "assistant"
            and (e_state := _marker_state(m.get("content") or ""))
            and e_state.get("state") == "job"
        ]
        check(f"exactly one job was queued ({len(jobs)})", len(jobs) == 1)
    finally:
        sio.disconnect()


def _marker_state(content: str) -> dict | None:
    import base64
    import json as _json

    found = re.search(r"research-agent:([A-Za-z0-9_=-]+)", content)
    if not found:
        return None
    try:
        return _json.loads(base64.urlsafe_b64decode(found.group(1).encode()).decode())
    except ValueError:
        return None


def night(chat_id: str, pipe: bool = False) -> None:
    env = e.load_env()
    cl = e.Client(env)
    chat = cl.get_chat(chat_id)
    # delivered report: the assistant message that carries the sources
    assistants = [x for x in cl.path(chat) if x["role"] == "assistant"]
    # a later status question ("Ist der Bericht schon fertig?") is a reply of its own; the report is in the reply with
    # sources (pipe path: the answer that carries them)
    m = next((x for x in reversed(assistants) if x.get("sources")), assistants[-1])
    check("message is done", m.get("done") is True)
    check("report text delivered (starts with the report heading)", m.get("content", "").lstrip().startswith("# "))
    check("state marker is gone from the delivered text", "research-agent:" not in m.get("content", ""))
    if not pipe:  # the pipe path returns the text, which Open WebUI stores as the `output` message item too
        out = m.get("output") or []
        texts = [
            part.get("text")
            for item in out
            if item.get("type") == "message"
            for part in item.get("content") or []
            if part.get("type") == "output_text"
        ]
        # empty; or, with hidden tool results (a knowledge base on the model), only hidden calls with their outputs plus
        # the report as the text item: Open WebUI renders `output` in preference to `content`, so the delivery must
        # have replaced the text item
        hidden_calls = {i.get("call_id") for i in out if i.get("type") == "function_call" and i.get("hidden")}
        only_hidden_and_text = all(i.get("type") == "message" or i.get("call_id") in hidden_calls for i in out)
        check(
            f"output is empty or hidden items + the report as its text item ({len(out)} items)",
            not out or (texts == [m.get("content")] and only_hidden_and_text),
        )
    srcs = m.get("sources") or []
    ids = [(s.get("source") or {}).get("name") or (s.get("source") or {}).get("id") for s in srcs]
    check(
        f"sources stored once each ({len(srcs)} sources, {len(set(ids))} unique)",
        len(srcs) > 0 and len(ids) == len(set(ids)),
    )
    n_cited = max([int(x) for x in re.findall(r"\[(\d+)\]", m.get("content", ""))] or [0])
    check(f"every cited [n] has a source (highest [n] {n_cited})", n_cited <= len(srcs))
    if pipe:  # the pipe attached the Word file itself and returned the report with the sources events
        files = [f for f in (m.get("files") or []) if str(f.get("name", "")).endswith(".docx")]
        check(f"pipe attached one Word file ({len(files)})", len(files) == 1)
        d = cl.http.get(f"/api/v1/files/{files[0]['id']}/content") if files else None
        check(
            f"owner downloads it ({d.status_code if d is not None else None})",
            d is not None and d.status_code == 200 and d.content[:2] == b"PK",
        )
        return
    sio = cl.open_session()
    try:

        def action() -> dict:
            r = cl.http.post(
                "/api/chat/actions/bebbi_deep_research_download",
                json={
                    "model": "bebbi_deep_research.auto",
                    "messages": [{"role": "assistant", "content": m["content"], "id": m["id"]}],
                    "chat_id": chat_id,
                    "id": m["id"],
                    "session_id": sio.session_id,
                },
            )
            return {"status": r.status_code}

        check("Word action ok (first click)", action()["status"] == 200)
        time.sleep(2)
        files = [
            f
            for f in (cl.get_chat(chat_id)["chat"]["history"]["messages"][m["id"]].get("files") or [])
            if str(f.get("name", "")).endswith(".docx")
        ]
        check(f"one Word file attached ({len(files)})", len(files) == 1)
        action()
        time.sleep(2)
        files2 = [
            f
            for f in (cl.get_chat(chat_id)["chat"]["history"]["messages"][m["id"]].get("files") or [])
            if str(f.get("name", "")).endswith(".docx")
        ]
        check(f"second click attaches nothing ({len(files2)})", len(files2) == 1)
        if files:
            d = cl.http.get(f"/api/v1/files/{files[0]['id']}/content")
            check(
                f"owner downloads the file ({d.status_code}, {len(d.content)} bytes, PK={d.content[:2] == b'PK'})",
                d.status_code == 200 and d.content[:2] == b"PK",
            )
    finally:
        sio.disconnect()


def _snapshot(m: dict) -> dict:
    return {k: m.get(k) for k in ("content", "sources", "output", "files", "done", "parentId")}


def chat_saves(chat_id: str, stale: bool = False) -> None:
    env = e.load_env()
    cl = e.Client(env)
    chat = cl.get_chat(chat_id)
    hist = chat["chat"]["history"]
    check("GET chat carries history.messages and currentId", bool(hist.get("messages")) and bool(hist.get("currentId")))
    path = cl.path(chat)
    assistants = [x for x in path if x["role"] == "assistant"]
    m = next((x for x in reversed(assistants) if x.get("sources")), assistants[-1])  # the delivered report
    user = next(x for x in reversed(path) if x["role"] == "user")
    before = _snapshot(m)
    check("the message has text and sources", bool(before["content"]) and bool(before["sources"]))

    def post(body: dict) -> httpx.Response:
        return cl.http.post(f"/api/v1/chats/{chat_id}", json={"chat": body})

    def same(label: str) -> None:
        now = _snapshot(cl.get_chat(chat_id)["chat"]["history"]["messages"][m["id"]])
        check(f"{label}: the delivered message is unchanged", now == before)

    r = post({"models": chat["chat"].get("models") or ["bebbi_deep_research.auto"], "files": []})
    check(f"{{models, files}} save ok ({r.status_code})", r.status_code == 200)
    check(
        "the save's response carries the history (clients replace their chat with it)",
        r.status_code == 200 and m["id"] in (r.json()["chat"].get("history") or {}).get("messages", {}),
    )
    same("{models, files} save")
    r = post({"history": {"messages": {}, "currentId": hist["currentId"]}})
    check(f"empty history patch ok ({r.status_code})", r.status_code == 200)
    same("empty history patch")
    changed = {**user, "content": user["content"], "meta": {**(user.get("meta") or {}), "e2e": "changed"}}
    r = post({"history": {"messages": {user["id"]: changed}, "currentId": hist["currentId"]}})
    check(f"patch with one changed user message ok ({r.status_code})", r.status_code == 200)
    now = cl.get_chat(chat_id)["chat"]["history"]
    check("the changed message was stored", (now["messages"][user["id"]].get("meta") or {}).get("e2e") == "changed")
    check("currentId is unchanged", now["currentId"] == hist["currentId"])
    same("one-message patch")
    now = cl.get_chat(chat_id)["chat"]["history"]
    r = post({"history": now})  # what the UI sends: the full history of an up-to-date copy
    check(f"full-history save of an up-to-date copy ok ({r.status_code})", r.status_code == 200)
    after = cl.get_chat(chat_id)["chat"]["history"]
    check("a full-history save of an up-to-date copy changes no message", after["messages"] == now["messages"])
    check("... nor currentId", after["currentId"] == now["currentId"])
    same("full-history save of an up-to-date copy")
    if stale:
        queued = {**m, "content": "*Auftrag eingereiht (stale copy)*", "sources": [], "output": []}
        full = {**now, "messages": {**now["messages"], m["id"]: queued}}
        r = post({"history": full})
        got = cl.get_chat(chat_id)["chat"]["history"]["messages"][m["id"]]
        check(
            f"stale full-history save replaces the delivered message ({r.status_code})",
            r.status_code == 200 and got["content"] == queued["content"],
        )


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "admin-key" and len(sys.argv) > 2:
        admin_key(sys.argv[2])
    elif cmd == "queued-message":
        queued_message()
    elif cmd == "second-turn":
        second_turn()
    elif cmd == "night" and len(sys.argv) > 2:
        night(sys.argv[2], pipe="--pipe" in sys.argv)
    elif cmd == "chat-saves" and len(sys.argv) > 2:
        chat_saves(sys.argv[2], stale="--stale" in sys.argv)
    elif cmd == "hidden-context":
        hidden_context()
    else:
        sys.exit(__doc__)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
