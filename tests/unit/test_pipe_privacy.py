"""The pipe's personal-data rules: the card question on uploaded files, the GLiNER pre-check before the plan, the
governance rule for knowledge bases, and the privacy record sent with the plan and the job."""

import asyncio

import pytest

from .test_pipe import AUTO_BODY, _browser, _pick, _steps_pipe, load_pipe

OWN = {"files": [{"name": "a.pdf", "text": "| Name |\n|---|\n| Hans Muster |"}], "collections": [], "notes": []}
FOUND = {"status": "found", "findings": [{"file": "a.pdf", "label": "Person", "text": "Hans Muster"}]}


def _web_answer(index: int) -> dict:
    return {"status": "answered", "answers": {"pii_web": {"type": "option", "option_index": index, "label": "x"}}}


def run(mod, pick: dict, rest=(), own=OWN, check=None, declarations=None, valves=None, monkeypatch=None):
    """Model "Deep Research": the card answered with `pick`, then `rest` (findings card, plan card) in order."""
    pipe, calls, asked, events, _call, emit = _steps_pipe(mod, [], own=own)
    for k, v in (valves or {}).items():
        setattr(pipe.valves, k, v)
    if declarations is not None:

        async def declaration(kb_id):
            return declarations[kb_id]

        monkeypatch.setattr(mod, "_owui_declaration", declaration)
    inner = pipe._api

    async def api(method, path, body=None):
        if path == "/privacy/check":
            calls.append((method, path, body))
            return check or {"status": "clean", "findings": []}
        return await inner(method, path, body)

    pipe._api = api
    browser = _browser([{"pii": "Nein, keine Personendaten", **pick}], list(rest))

    async def call(event):
        return await browser(event, asked)

    out = asyncio.run(pipe.pipe(AUTO_BODY, {"id": "u"}, emit, "c1", "m1", __event_call__=call))
    shown = "\n".join(e["data"]["content"] for e in events if e["type"] == "replace")  # the plan, then the queue text
    return out + shown, calls, asked, events


def sent(calls, path):
    return next((c[2] for c in calls if c[1] == path), None)


# ------------------------------------------------------------------------------------------- card answers
def test_personal_data_in_the_files_means_documents_only_without_a_precheck():
    mod = load_pipe()
    out, calls, asked, events = run(mod, {"pii": "Ja / möchte nicht pseudonymisieren"}, [_pick(0)])
    q = next(q for q in asked[0]["data"]["questions"] if q["id"] == "pii")
    assert q["question"].startswith("Enthalten die hochgeladenen Dateien Personendaten?")
    # Open WebUI marks the first option "Empfohlen": the protective answer, never "Nein"
    assert [o["label"] for o in q["options"]] == [
        "Ja / möchte nicht pseudonymisieren",
        "Nein, keine Personendaten",
        "Mit Anony-Mate pseudonymisiert und geprüft",
    ]
    assert sent(calls, "/options/resolve")["own"] == "only" and sent(calls, "/options/resolve")["web"] is False
    assert sent(calls, "/privacy/check") is None
    privacy = sent(calls, "/plans")["privacy"]
    assert privacy["answer"] == "personal" and privacy["own_only"] is True and privacy["files"] == ["a.pdf"]
    assert "*Datenschutz:* Es wird nur in Ihren eigenen Quellen recherchiert" in out
    assert sent(calls, "/jobs")["privacy"]["own_only"] is True  # approved in the same turn


def test_no_personal_data_runs_the_precheck_on_the_whole_text_and_keeps_web():
    mod = load_pipe()
    out, calls, asked, events = run(mod, {}, [_pick(0)])  # "Nein"
    check = sent(calls, "/privacy/check")
    assert check["files"] == [{"name": "a.pdf", "text": OWN["files"][0]["text"]}]
    privacy = sent(calls, "/plans")["privacy"]
    assert privacy["answer"] == "none" and privacy["precheck"] == "clean" and not privacy.get("own_only")
    assert sent(calls, "/options/resolve")["own"] == "prefer"
    assert [q["data"]["questions"][0]["id"] for q in asked] == ["src:grossrat", "plan"]  # no findings card


def test_findings_are_shown_and_documents_only_can_be_chosen():
    mod = load_pipe()
    out, calls, asked, events = run(
        mod, {"pii": "Mit Anony-Mate pseudonymisiert und geprüft"}, [_web_answer(0), _pick(0)], check=FOUND
    )
    card = asked[1]["data"]["questions"][0]
    assert card["id"] == "pii_web"
    assert card["question"].startswith("In Datei «a.pdf» erkannt: Person «Hans Muster». Trotzdem mit Websuche")
    assert [o["label"] for o in card["options"]] == ["Nur in den Dokumenten recherchieren", "Mit Websuche weiter"]
    privacy = sent(calls, "/plans")["privacy"]
    assert privacy["answer"] == "pseudonymized" and privacy["precheck"] == "found"
    assert privacy["own_only"] is True and privacy["continue_with_web"] is False
    assert privacy["findings"] == FOUND["findings"]
    assert "Personendaten erkannt" in out


def test_findings_and_continue_with_web():
    mod = load_pipe()
    out, calls, asked, events = run(mod, {}, [_web_answer(1), _pick(0)], check=FOUND)
    privacy = sent(calls, "/plans")["privacy"]
    assert privacy["continue_with_web"] is True and not privacy.get("own_only")


def test_no_answer_on_the_findings_starts_nothing():
    mod = load_pipe()
    out, calls, asked, events = run(mod, {}, [{"status": "cancelled"}], check=FOUND)
    assert "Keine Antwort zu den Personendaten" in out and sent(calls, "/plans") is None


def test_a_failed_precheck_is_shown_as_such():
    mod = load_pipe()
    out, calls, asked, events = run(mod, {}, [_web_answer(0), _pick(0)], check={"status": "unavailable"})
    assert asked[1]["data"]["questions"][0]["question"].startswith(
        "Die hochgeladenen Dateien konnten nicht auf Personendaten geprüft werden."
    )
    assert sent(calls, "/plans")["privacy"]["own_only"] is True


def test_the_anonymate_link_is_a_valve():
    mod = load_pipe()
    url = "https://anonymate.example"
    out, calls, asked, events = run(mod, {}, [_pick(0)], valves={"ANONYMATE_URL": url})
    q = next(q for q in asked[0]["data"]["questions"] if q["id"] == "pii")
    assert q["question"] == (
        "Enthalten die hochgeladenen Dateien Personendaten? Mit Personendaten wird nur in Ihren Dokumenten "
        f"recherchiert; pseudonymisieren Sie die Dateien sonst vorher mit Anony-Mate ({url}). "
        "Dateien ohne Personendaten werden vor dem Start automatisch geprüft."
    )
    assert q["options"][2]["description"] == f"Websuche und Fachdatenbanken sind erlaubt. Anony-Mate: {url}"


def test_without_files_there_is_no_question_and_no_record():
    mod = load_pipe()
    out, calls, asked, events = run(mod, {}, [_pick(0)], own=None)
    assert all(q["id"] != "pii" for q in asked[0]["data"]["questions"])
    assert "privacy" not in sent(calls, "/plans") and sent(calls, "/privacy/check") is None


def test_unused_files_are_not_checked(monkeypatch):
    mod = load_pipe()
    own = {**OWN, "collections": [{"id": "kb1", "name": "KB"}]}
    out, calls, asked, events = run(
        mod,
        {"files": "Nein"},
        [_pick(0)],
        own=own,
        declarations={"kb1": ("declared", False)},
        monkeypatch=monkeypatch,
    )
    assert sent(calls, "/privacy/check") is None and not sent(calls, "/plans")["privacy"].get("own_only")


# ----------------------------------------------------------------------------------------- knowledge bases
KB_OWN = {
    "files": [],
    "collections": [{"id": "kb1", "name": "Akten"}, {"id": "kb2", "name": "Merkblätter"}],
    "notes": [],
}


def test_undeclared_knowledge_is_dropped_with_a_note(monkeypatch):
    mod = load_pipe()
    out, calls, asked, events = run(
        mod,
        {},
        [_pick(0)],
        own=KB_OWN,
        declarations={"kb1": ("undeclared", None), "kb2": ("declared", False)},
        monkeypatch=monkeypatch,
    )
    plan = sent(calls, "/plans")
    assert plan["own_sources"]["collections"] == [{"id": "kb2", "name": "Merkblätter"}]
    assert "Wissensspeicher «Akten» ist nicht deklariert" in " ".join(plan["own_sources"]["notes"])
    assert "Wissensspeicher müssen vor der Nutzung im Bebbi Bot Governance Manager" in " ".join(
        plan["own_sources"]["notes"]
    )
    assert "«Akten»" not in asked[0]["data"]["questions"][4]["question"]  # dropped before the card
    kb = plan["privacy"]["knowledge"]
    assert kb == [
        {"name": "Akten", "declaration": "undeclared", "personal_data": None, "used": False},
        {"name": "Merkblätter", "declaration": "declared", "personal_data": False, "used": True},
    ]
    assert not plan["privacy"].get("own_only")


def test_knowledge_declared_with_personal_data_means_documents_only(monkeypatch):
    mod = load_pipe()
    out, calls, asked, events = run(
        mod,
        {},
        [_pick(0)],
        own=KB_OWN,
        declarations={"kb1": ("declared", True), "kb2": ("declared", False)},
        monkeypatch=monkeypatch,
    )
    privacy = sent(calls, "/plans")["privacy"]
    assert (
        privacy["own_only"] is True
        and "«Akten» ist als Wissensspeicher mit Personendaten deklariert" in privacy["reason"]
    )
    assert sent(calls, "/jobs")["privacy"]["own_only"] is True
    assert "*Datenschutz:* Es wird nur in Ihren eigenen Quellen recherchiert" in out


@pytest.mark.parametrize(
    ("valve", "used", "own_only"),
    [("only", True, True), ("allow", True, None), ("refuse", False, None)],
)
def test_governance_off_follows_the_valve(valve, used, own_only):
    mod = load_pipe()  # no Open WebUI around: the declaration is "unknown"
    own = {"files": [], "collections": [{"id": "kb1", "name": "Akten"}], "notes": []}
    kept, records = asyncio.run(mod.govern_knowledge(own, valve))
    assert bool(kept and kept["collections"]) is used and records[0]["declaration"] == "unknown"
    privacy = mod.Pipe._with_knowledge(None, records)
    assert privacy.get("own_only") is own_only


def test_declaration_lookup_reads_the_governance_table(monkeypatch):
    """Without the governance package: SQL on Open WebUI's database; no table: unknown."""
    import sys
    import types
    from contextlib import asynccontextmanager

    import sqlalchemy
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine("sqlite+aiosqlite://")

    @asynccontextmanager
    async def ctx():
        async with engine.begin() as con:
            from sqlalchemy.ext.asyncio import AsyncSession

            async with AsyncSession(bind=con) as s:
                yield s

    monkeypatch.setitem(sys.modules, "open_webui", types.ModuleType("open_webui"))
    monkeypatch.setitem(sys.modules, "open_webui.internal", types.ModuleType("open_webui.internal"))
    monkeypatch.setitem(sys.modules, "open_webui.internal.db", types.SimpleNamespace(get_async_db_context=ctx))
    monkeypatch.setitem(sys.modules, "bebbi_bot_governance", None)  # not importable
    mod = load_pipe()

    async def go():
        assert await mod._owui_declaration("kb1") == ("unknown", None)  # governance off: no table
        async with engine.begin() as con:
            await con.execute(
                sqlalchemy.text("CREATE TABLE bebbi_bot_gov_declaration (knowledge_id TEXT, personal_data BOOLEAN)")
            )
            await con.execute(sqlalchemy.text("INSERT INTO bebbi_bot_gov_declaration VALUES ('kb1', 1), ('kb2', 0)"))
        return [await mod._owui_declaration(k) for k in ("kb1", "kb2", "kb3")]

    assert asyncio.run(go()) == [("declared", True), ("declared", False), ("undeclared", None)]


# ----------------------------------------------------------------------------------- preset models, plan text
def test_a_preset_model_without_a_browser_goes_documents_only_on_findings():
    mod = load_pipe()
    pipe = mod.Pipe()
    calls = []

    async def api(method, path, body=None):
        calls.append((method, path, body))
        if path == "/clarify":
            return {"questions": [], "assumptions": []}
        if path.startswith("/options"):
            return {"selected": {"web": True, "mcp": [], "own": "prefer", "style": "kompakt"}}
        if path == "/privacy/check":
            return FOUND
        return {"draft_id": "d1", "plan": {"title": "T", "task_core": "K", "parts": [], "sub_questions": []}}

    async def collect(*a, **k):
        return OWN

    pipe._api, pipe._collect_own = api, collect
    asyncio.run(
        pipe.pipe({"model": "x.verwaltung_web", "messages": [{"role": "user", "content": "Frage"}]}, {"id": "u"})
    )
    privacy = sent(calls, "/plans")["privacy"]
    assert privacy["answer"] == "unasked" and privacy["own_only"] is True and privacy["continue_with_web"] is None


def test_a_documents_only_preset_needs_no_precheck():
    mod = load_pipe()
    pipe = mod.Pipe()
    calls = []

    async def api(method, path, body=None):
        calls.append((method, path, body))
        if path == "/clarify":
            return {"questions": [], "assumptions": []}
        if path.startswith("/options"):
            return {"selected": {"web": False, "mcp": [], "own": "only", "style": "kompakt"}}
        return {"draft_id": "d1", "plan": {"title": "T", "task_core": "K", "parts": [], "sub_questions": []}}

    async def collect(*a, **k):
        return OWN

    pipe._api, pipe._collect_own = api, collect
    asyncio.run(pipe.pipe({"model": "x.dokumente", "messages": [{"role": "user", "content": "Frage"}]}, {"id": "u"}))
    assert sent(calls, "/privacy/check") is None


def test_the_plan_says_outgoing_calls_are_checked_when_documents_are_attached():
    mod = load_pipe()
    plan = {"title": "T", "task_core": "K", "parts": [], "sub_questions": []}
    own = {"files": [{"name": "a.pdf", "chars": 10}], "collections": [], "notes": [], "mode": "prefer"}
    shown = mod._render_plan(plan, "quick", own, {"answer": "none"})
    assert "*Datenschutz:* Ausgehende Suchanfragen, Seitenabrufe und Datenbankabfragen werden automatisch" in shown
    assert "Datenschutz" not in mod._render_plan(plan, "quick", None, None)
    only = mod._render_plan(plan, "quick", own, {"own_only": True, "reason": "Sie haben es so angegeben"})
    assert "ohne Websuche und Fachdatenbanken. Grund: Sie haben es so angegeben." in only
    assert "Sie werden zuerst verwendet" not in only and "ausschliesslich" not in only  # one line says it
    label = "Quellen: Websuche, Grosser Rat Basel-Stadt, eigene Dokumente zuerst · Bericht: Kurze Verwaltungsantwort"
    assert mod._with_preset(only, label, own_only=True).endswith(
        "Quellen: nur eigene Dokumente · Bericht: Kurze Verwaltungsantwort"
    )
    assert mod._with_preset("Tiefe: **Schnell**.", "Recht", own_only=True).endswith(
        "Recherche: **Recht, nur eigene Dokumente**."
    )


def test_a_knowledge_base_without_a_readable_declaration_is_not_called_personal():
    mod = load_pipe()
    knowledge = [{"name": "xz", "declaration": "unknown", "personal_data": True, "used": True}]
    privacy = mod.Pipe._with_knowledge(None, knowledge)
    assert privacy["own_only"] is True and "Für Wissensspeicher «xz» kann nicht geprüft werden" in privacy["reason"]
    assert "enthält Personendaten" not in privacy["reason"].split("ob er")[0]
    assert privacy["reason"].endswith(
        "Wissensspeicher müssen vor der Nutzung im Bebbi Bot Governance Manager deklariert werden."
    )
    linked = mod.Pipe._with_knowledge(None, knowledge, "https://gov.example/manager")
    assert "im Bebbi Bot Governance Manager (https://gov.example/manager) deklariert werden." in linked["reason"]
    plan = {"title": "T", "task_core": "K", "parts": [], "sub_questions": []}
    own = {"files": [], "collections": [{"name": "xz"}], "notes": [], "mode": "only"}
    shown = mod._render_plan(plan, "quick", own, linked)
    assert "Governance Manager (https://gov.example/manager) deklariert werden." in shown  # not cut off
    pipe = mod.Pipe()
    pipe.valves.PUBLIC_URL = "https://bebbi.example/"
    assert asyncio.run(pipe._governance_url(None)) == "https://bebbi.example/bebbi-bot/governance"


def test_placeholders_and_findings_text():
    mod = load_pipe()
    many = [{"file": "a.pdf", "label": "Person", "text": f"Name {i}"} for i in range(10)]
    text = mod._findings_text(many)
    assert text.startswith("In Datei «a.pdf» erkannt: Person «Name 0»") and text.endswith("Und 2 weitere.")


def test_file_attached_on_clarify_reply_runs_precheck():
    mod = load_pipe()
    pipe, calls, asked, events, _call, emit = _steps_pipe(mod, [], own=OWN)
    inner = pipe._api

    async def api(method, path, body=None):
        if path == "/privacy/check":
            calls.append((method, path, body))
            return FOUND
        return await inner(method, path, body)

    pipe._api = api
    state = {"state": "clarify", "task": "Frage", "depth": "quick", "preset": "verwaltung_web", "label": "Web"}
    body = {
        "model": "bebbi_deep_research.auto",
        "messages": [
            {"role": "user", "content": "Frage"},
            {"role": "assistant", "content": "Rückfrage?" + mod._marker(state)},
            {"role": "user", "content": "Hier die Datei"},
        ],
    }
    browser = _browser([], [_web_answer(0), _pick(0)])

    async def call(event):
        return await browser(event, asked)

    asyncio.run(pipe.pipe(body, {"id": "u"}, emit, "c1", "m2", __event_call__=call))
    assert sent(calls, "/privacy/check") is not None
    assert sent(calls, "/plans")["privacy"]["own_only"] is True
    assert sent(calls, "/jobs")["privacy"]["own_only"] is True
