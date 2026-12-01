"""Personal data: the GLiNER gate at the three egress choke points, the file pre-check, the job's privacy record."""

import gzip
import json
import re

import httpx2
import pytest

from bebbi_deep_research.engine import Result
from bebbi_deep_research.engine import tools as T
from bebbi_deep_research.engine.pii import (
    LABELS,
    PRECHECK_LABELS,
    Gliner,
    GlinerUnavailable,
    PiiBlocked,
    PiiGate,
    PiiSettings,
    findings_from,
    url_text,
)
from bebbi_deep_research.engine.tools import MCPClient, Tools
from bebbi_deep_research.models.research import PrecheckFile, PrecheckRequest
from bebbi_deep_research.services.privacy import blocked_note, precheck

from .conftest import FakeAgent, running, wait_status

REAL_CLIENT = httpx2.Client
NAMES = ("Hans Muster", "Sandra Bircher", "hans muster")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


class FakeGliner:
    """dcc-gliner-api stand-in: finds the names in NAMES and e-mail addresses; also tags Anony-Mate placeholders as
    their entity, as the real model sometimes does. Records every request body."""

    def __init__(self, status: int = 200, down: bool = False):
        self.status, self.down, self.bodies, self.paths, self.headers = status, down, [], [], []

    def entities(self, text: str) -> dict:
        out: dict[str, list] = {}
        for name in NAMES:
            for m in re.finditer(re.escape(name), text):
                out.setdefault("person", []).append({"text": m.group(), "confidence": 0.97})
        for m in EMAIL.finditer(text):
            out.setdefault("e-mail-adresse", []).append({"text": m.group(), "confidence": 0.9})
        for m in re.finditer(r"\[(person|e-mail-adresse):\d+\]", text):
            out.setdefault(m.group(1), []).append({"text": m.group(), "confidence": 0.89})
        return {"entities": out}

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if self.down:
            raise httpx2.ConnectError("gliner down")
        self.paths.append(request.url.path)
        self.headers.append(request.headers.get("authorization"))
        if request.url.path == "/extract_entities/async/upload":
            raw = request.content
            body = json.loads(gzip.decompress(raw[raw.index(b"\x1f\x8b") : raw.rindex(b"\r\n--")]))
            self.bodies.append(body)
            self.pending = body["text"]
            return httpx2.Response(202, json={"task_id": "t1"})  # dcc-gliner-api accepts a task with 202
        if request.url.path == "/task/t1":
            return httpx2.Response(200, json={"status": "finished", "resource_id": "r1"})
        if request.url.path == "/resource/r1":
            return httpx2.Response(200, json=self.entities(self.pending))
        if self.status != 200:
            return httpx2.Response(self.status)
        body = json.loads(request.content)
        self.bodies.append(body)
        return httpx2.Response(200, json=self.entities(body["text"]))


def gate_with(fake: FakeGliner, **kw) -> PiiGate:
    settings = PiiSettings(url="http://gliner", key="gkey", **kw)
    return PiiGate(Gliner(settings, transport=httpx2.MockTransport(fake)))


def tools_with(gate: PiiGate | None, sent: list) -> Tools:
    def handler(request):
        sent.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/search":
            return httpx2.Response(200, json={"organic": [{"title": "A", "link": "https://a.ch/x", "snippet": "s"}]})
        return httpx2.Response(200, json={"data": {"markdown": "Seite", "metadata": {"title": "T"}}})

    t = Tools("http://s/search", "skey", "http://fc", gate=gate)
    t.http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return t


# ------------------------------------------------------------------------------------------------ detection
def test_the_request_has_the_hooks_seven_labels_threshold_and_key():
    fake = FakeGliner()
    gate = gate_with(fake)
    gate.check_sync("mcp", "Stadtklima")
    body = fake.bodies[0]
    assert body["entity_types"] == LABELS and len(LABELS) == 7 and body["threshold"] == 0.5
    assert body["include_confidence"] is True and fake.headers == ["Bearer gkey"]
    assert len(LABELS["person"]) > 500 and LABELS["iban"] == "IBAN oder Kontonummer"  # long only for person


def test_findings_skip_placeholders_low_scores_and_get_display_names():
    text = "Hans Muster, AHV [ahv-nummer:1], 756.1234.5678.97"
    found = findings_from(
        {
            "entities": {
                "person": [
                    {"text": "Hans Muster", "confidence": 0.9, "start": 0, "end": 11},
                    {"text": "[person:1]", "confidence": 0.95},
                    {"text": "Herr [person:2]", "confidence": 0.95},
                    {"text": "Bircher", "confidence": 0.3},
                ],
                "ahv-nummer": [
                    {"text": "1", "confidence": 0.9, "start": 29, "end": 30},  # inside the placeholder (real model)
                    {"text": "756.1234.5678.97", "confidence": 0.8, "start": 33, "end": 49},
                ],
            }
        },
        0.5,
        text,
    )
    assert text[29:30] == "1" and text[33:49] == "756.1234.5678.97"
    assert [(f.label, f.text) for f in found] == [("Person", "Hans Muster"), ("AHV-Nummer", "756.1234.5678.97")]


def test_url_text_reads_names_out_of_paths():
    assert "hans muster" in url_text("https://example.ch/personen/hans-muster?x=Sandra%20Bircher")


# ----------------------------------------------------------------------------------- gate: search and fetch
async def test_a_search_with_a_name_is_not_sent_and_counted():
    sent, fake = [], FakeGliner()
    tools = tools_with(gate_with(fake), sent)
    with pytest.raises(PiiBlocked, match=r"contains personal data \(Person\)"):
        await tools.search("Baubewilligung Hans Muster Riehen")
    assert sent == [] and tools.gate.blocked == {"search": 1}
    assert [h["title"] for h in await tools.search("Baubewilligung Riehen")] == ["A"]
    assert [p for p, _ in sent] == ["/search"]


async def test_a_fetch_url_with_a_name_is_not_fetched():
    sent, fake = [], FakeGliner()
    tools = tools_with(gate_with(fake), sent)
    with pytest.raises(PiiBlocked):
        await tools.fetch_meta("https://www.example.ch/team/hans-muster")
    assert sent == [] and tools.gate.blocked == {"fetch": 1}
    assert (await tools.fetch_meta("https://www.bs.ch/stadtklima"))[1] == "Seite"


async def test_the_gate_fails_closed_and_open_on_request():
    sent = []
    closed = tools_with(gate_with(FakeGliner(down=True)), sent)
    with pytest.raises(PiiBlocked, match="unavailable"):
        await closed.search("Stadtklima")
    with pytest.raises(PiiBlocked):
        await closed.fetch_meta("https://www.bs.ch/stadtklima")
    assert sent == [] and closed.gate.unchecked == {"search": 1, "fetch": 1} and not closed.gate.blocked
    error = tools_with(gate_with(FakeGliner(status=500)), sent)
    with pytest.raises(PiiBlocked):
        await error.search("Stadtklima")
    unconfigured = tools_with(PiiGate(Gliner(PiiSettings(url=""))), sent)
    with pytest.raises(PiiBlocked):
        await unconfigured.search("Stadtklima")
    opened = tools_with(gate_with(FakeGliner(down=True), fail_closed=False), sent)
    assert await opened.search("Stadtklima") and sent
    off = tools_with(gate_with(FakeGliner(down=True), enabled=False), [])
    assert await off.search("Hans Muster")


async def test_a_repeated_query_asks_gliner_once():
    fake = FakeGliner()
    tools = tools_with(gate_with(fake), [])
    await tools.search("Stadtklima")
    await tools.search("Stadtklima")
    for _ in range(2):
        with pytest.raises(PiiBlocked):
            await tools.search("Hans Muster")
    assert len(fake.bodies) == 2 and tools.gate.blocked == {"search": 2}


# ------------------------------------------------------------------------------------------------- gate: MCP
@pytest.fixture
def mcp(monkeypatch):
    monkeypatch.setattr(T.time, "sleep", lambda s: None)
    calls = []

    def server(request):
        body = json.loads(request.content)
        calls.append(body.get("method"))
        if body.get("method") == "initialize":
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body.get("method") == "tools/call":
            text = {"content": [{"type": "text", "text": "Treffer"}]}
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": text})
        return httpx2.Response(202)

    def make(gate):
        transport = httpx2.MockTransport(server)
        monkeypatch.setattr(T.httpx2, "Client", lambda **k: REAL_CLIENT(transport=transport, **k))
        client = MCPClient("http://mcp/mcp", gate=gate)
        monkeypatch.setattr(T.httpx2, "Client", REAL_CLIENT)  # GLiNER's own client uses its MockTransport
        return client

    return make, calls


def test_mcp_arguments_with_a_name_are_not_sent(mcp):
    make, calls = mcp
    fake = FakeGliner()
    client = make(gate_with(fake))
    with pytest.raises(PiiBlocked, match="Person"):
        client.call("search", {"query": "Vorstoss", "filters": {"author": ["Sandra Bircher"]}, "limit": 5})
    assert "tools/call" not in calls and client.gate.blocked == {"mcp": 1}
    assert "Sandra Bircher" in fake.bodies[0]["text"]  # nested string values are checked
    assert client.call("search", {"query": "Stadtklima", "limit": 5}) == "Treffer"
    assert calls.count("tools/call") == 1


def test_mcp_fails_closed(mcp):
    make, calls = mcp
    client = make(gate_with(FakeGliner(down=True)))
    with pytest.raises(PiiBlocked, match="unavailable"):
        client.call("search", {"query": "Stadtklima"})
    assert "tools/call" not in calls


def test_trusted_mcp_servers_get_no_gate(monkeypatch):
    from bebbi_deep_research.engine import mcp as M
    from bebbi_deep_research.engine.config import Preset

    made = []

    class Client:
        def __init__(self, url, allow, retries, deadline, gate):
            made.append((url, gate))

    monkeypatch.setattr(M, "MCPClient", Client)
    cfg = type("Cfg", (), {"mcp_servers": {"grossrat": "http://gr/mcp", "opencaselaw": "http://ocl/mcp"}})()
    gate = gate_with(FakeGliner(), trusted_mcp=frozenset({"grossrat"}))
    pool = M.McpPool(cfg, gate)
    preset = Preset(name="p", description="", language="de", routes={})
    pool.client("grossrat", preset)
    pool.client("opencaselaw", preset)
    assert made == [("http://gr/mcp", None), ("http://ocl/mcp", gate)]


# ----------------------------------------------------------------------------------------- engine handling
async def test_the_pipeline_skips_a_blocked_query_and_a_blocked_fetch_and_keeps_the_rest():
    from bebbi_deep_research.engine.ledger import Ledger, SubQ
    from bebbi_deep_research.engine.pipeline import PipelineEngine

    from .test_own_engine import FakeTools
    from .test_pipeline import ScriptedLLM, agent_for

    class Gated(FakeTools):
        async def search(self, q, lang="de", num=8):
            if "Muster" in q:
                raise PiiBlocked("search", ["Person"])
            return await super().search(q, lang, num)

        async def fetch(self, url):
            raise PiiBlocked("fetch", ["Person"])

    tools = Gated()
    agent = agent_for(ScriptedLLM(), tools)
    engine = PipelineEngine(agent.ctx)

    async def queries(*a):
        return [("de", "Hans Muster Bewilligung"), ("de", "Stadtklima Basel")]

    engine._queries = queries
    led = Ledger()
    preset = agent.cfg.presets["verwaltung_web"]
    n = await engine._web(
        SubQ("q1", "p1", "Frage?", "primary"), {"task_core": "x"}, preset, agent.cfg.budgets["quick"], led
    )
    blocked = [e["tool"] for e in led.trail if e["kind"] == "pii_blocked"]
    assert n == 0 and "Stadtklima Basel" in tools.searched and set(blocked) == {"fetch", "search"}


# --------------------------------------------------------------------------------------------- pre-check
TABLE = """# Protokoll

| Name | Rolle | Kontakt |
|---|---|---|
| Hans Muster | Gesuchsteller | hans@example.ch |
| Amt für Umwelt | Fachstelle | |
"""
PSEUDONYMISED = "Das Gesuch von [person:1] ([e-mail-adresse:1]) wurde am 3. Mai bewilligt. Rückfragen an [person:2]."


async def test_precheck_finds_a_name_in_a_markdown_table_and_passes_pseudonymised_text():
    fake = FakeGliner()
    gliner = Gliner(PiiSettings(url="http://gliner"), transport=httpx2.MockTransport(fake))
    res = await precheck(
        gliner,
        PrecheckRequest(
            files=[PrecheckFile(name="protokoll.pdf", text=TABLE), PrecheckFile(name="anonym.md", text=PSEUDONYMISED)]
        ),
    )
    assert res["status"] == "found"
    assert {(f["file"], f["label"], f["text"]) for f in res["findings"]} == {
        ("protokoll.pdf", "Person", "Hans Muster"),
        ("protokoll.pdf", "E-Mail-Adresse", "hans@example.ch"),
    }
    assert all(set(b["entity_types"]) == set(PRECHECK_LABELS) for b in fake.bodies)
    assert fake.bodies[0]["text"] == TABLE  # the whole text as the model sees it
    clean = await precheck(gliner, PrecheckRequest(files=[PrecheckFile(name="anonym.md", text=PSEUDONYMISED)]))
    assert clean == {"status": "clean", "findings": []}


async def test_precheck_of_a_long_file_uses_the_task_api():
    fake = FakeGliner()
    gliner = Gliner(PiiSettings(url="http://gliner", poll_seconds=0), transport=httpx2.MockTransport(fake))
    long_text = ("Stadtklima und Bäume. " * 2000) + "Unterschrift: Sandra Bircher"
    res = await precheck(gliner, PrecheckRequest(files=[PrecheckFile(name="lang.docx", text=long_text)]))
    assert fake.paths == ["/extract_entities/async/upload", "/task/t1", "/resource/r1"]
    assert fake.bodies[0]["text"] == long_text and res["findings"][0]["text"] == "Sandra Bircher"


async def test_precheck_reports_an_unavailable_gliner():
    gliner = Gliner(PiiSettings(url="http://gliner"), transport=httpx2.MockTransport(FakeGliner(down=True)))
    res = await precheck(gliner, PrecheckRequest(files=[PrecheckFile(name="a.txt", text="Hallo")]))
    assert res == {"status": "unavailable", "findings": []}


# ----------------------------------------------------------------------------------- report and privacy record
def test_blocked_note_counts_in_german():
    gate = gate_with(FakeGliner())
    assert blocked_note(gate) == "" and blocked_note(None) == ""
    gate.blocked.update({"search": 3})
    assert blocked_note(gate) == "*Datenschutz: 3 Suchanfragen wurden wegen Personendaten nicht gesendet.*"
    gate.blocked.update({"fetch": 1, "mcp": 1})
    gate.unchecked.update({"search": 1})
    assert blocked_note(gate) == (
        "*Datenschutz: 3 Suchanfragen, 1 Seitenabruf und 1 Datenbankabfrage wurden wegen Personendaten nicht "
        "gesendet. 1 Suchanfrage wurde nicht gesendet, weil die Prüfung auf Personendaten nicht verfügbar war.*"
    )


async def test_the_report_lists_the_declined_queries_urls_and_calls_once_each(mcp):
    make, _ = mcp
    gate = gate_with(FakeGliner())
    tools = tools_with(gate, [])
    for q in (
        "Baubewilligung Hans Muster Riehen",
        "Baubewilligung Hans Muster Riehen",
        "Hans Muster [1] ![x](http://e)",
    ):
        with pytest.raises(PiiBlocked):
            await tools.search(q)
    with pytest.raises(PiiBlocked):
        await tools.fetch_meta("https://www.example.ch/team/hans-muster")
    with pytest.raises(PiiBlocked):
        make(gate).call("search_documents", {"query": "Anzug", "author": "Sandra Bircher", "limit": 3})
    await tools.search("Stadtklima")  # sent: not listed
    note = blocked_note(gate)
    assert note == (
        "*Datenschutz: 3 Suchanfragen, 1 Seitenabruf und 1 Datenbankabfrage wurden wegen Personendaten nicht "
        "gesendet.*\n\nNicht gesendet:\n\n"
        "- Suchanfrage: «Baubewilligung Hans Muster Riehen» (Person)\n"
        "- Suchanfrage: «Hans Muster \\[1\\] \\!\\[x\\](http://e)» (Person)\n"
        "- Seitenabruf: «https://www.example.ch/team/hans-muster» (Person)\n"
        "- Datenbankabfrage: «search\\_documents: Anzug, Sandra Bircher» (Person)"
    )


def test_past_the_limit_declined_values_are_counted():
    from bebbi_deep_research.engine.pii import MAX_DECLINED

    gate = gate_with(FakeGliner())
    for i in range(MAX_DECLINED + 2):
        with pytest.raises(PiiBlocked):
            gate.check_sync("search", f"Hans Muster {i}")
    note = blocked_note(gate)
    assert note.count("\n- Suchanfrage:") == MAX_DECLINED and note.endswith("\n- und 2 weitere")


class GatedAgent(FakeAgent):
    """A FakeAgent whose run blocks two searches and records `own_only`."""

    own_only: list = []

    def __init__(self, job_id, on_event=None):
        super().__init__(job_id, on_event)
        self.tools = type("Tools", (), {"gate": gate_with(FakeGliner())})()

    async def run(self, task, preset, depth, plan=None, requirements="", own=None, own_only=False):
        GatedAgent.own_only.append(own_only)
        self.tools.gate.blocked.update({"search": 2})
        res = await super().run(task, preset, depth, plan, requirements, own)
        return Result(report=res.report, plan=res.plan, ledger=res.ledger, usage=res.usage, stats=res.stats)


async def test_privacy_is_stored_and_own_only_reaches_plan_and_run_and_the_report_counts_blocks(tmp_path):
    from .conftest import make_container

    seen_presets = []

    class Agent(GatedAgent):
        async def plan(self, task, preset, budget, own=None):
            seen_presets.append(preset.own_sources)
            return await super().plan(task, preset, budget, own)

    GatedAgent.own_only = []
    from bebbi_deep_research.app import create_app

    from .conftest import H, make_settings

    app = create_app(make_container(make_settings(tmp_path), agent_factory=lambda j, on_event=None: Agent(j, on_event)))
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t", headers=H) as c:
            own = {"files": [{"id": "f1", "name": "a.pdf", "text": "Inhalt"}]}
            privacy = {
                "answer": "personal",
                "files": ["a.pdf"],
                "own_only": True,
                "reason": "Personendaten",
                "at": 1.0,
            }
            d = (
                await c.post(
                    "/plans",
                    json={
                        "task": "Frage",
                        "preset": "grossrat",
                        "depth": "quick",
                        "own_sources": own,
                        "privacy": privacy,
                    },
                )
            ).json()
            assert seen_presets == ["only"] and d["own_sources"]["mode"] == "only"
            # a submit that says otherwise (an edited marker) cannot relax the draft's decision
            relaxed = {**privacy, "answer": "none", "own_only": False}
            r = await c.post(
                "/jobs",
                json={
                    "draft_id": d["draft_id"],
                    "user_id": "u1",
                    "when": "now",
                    "own_sources": own,
                    "privacy": relaxed,
                },
            )
            job = await wait_status(c, r.json()["job_id"], {"done"})
            assert GatedAgent.own_only == [True]
            assert "*Datenschutz: 2 Suchanfragen wurden wegen Personendaten nicht gesendet.*" in job["report"]
            assert "Nicht gesendet:" not in job["report"]  # counted by hand in the fake: no values recorded
            assert job["stats"]["pii_blocked"] == {"search": 2}
            db = app.state.container.db()
            stored = json.loads((await db.run("select privacy from jobs"))[0]["privacy"])
            assert stored["own_only"] is True and stored["answer"] == "none" and stored["reason"] == "Personendaten"
            assert json.loads((await db.run("select privacy from drafts"))[0]["privacy"])["answer"] == "personal"


async def test_jobs_without_a_decision_run_as_before(tmp_path):
    GatedAgent.own_only = []
    async with running(tmp_path) as (c, app):
        from .conftest import submit

        job = await submit(c)
        assert (await wait_status(c, job["job_id"], {"done"}))["status"] == "done"
        assert (await app.state.container.db().run("select privacy from jobs"))[0]["privacy"] is None


async def test_the_precheck_endpoint(tmp_path, monkeypatch):
    async with running(tmp_path) as (c, app):
        service = app.state.container.research_service()
        service.gliner = Gliner(PiiSettings(url="http://gliner"), transport=httpx2.MockTransport(FakeGliner()))
        r = await c.post("/privacy/check", json={"files": [{"name": "t.md", "text": TABLE}], "user_id": "u1"})
        assert r.status_code == 200 and r.json()["status"] == "found"
        assert (await c.post("/privacy/check", json={"files": []})).json() == {"status": "clean", "findings": []}


def test_pii_settings_from_the_environment():
    from bebbi_deep_research.utils.app_config import AppConfig

    base = {
        "RA_TOKEN": "t",
        "HMAC_SECRET": "h",
        "RA_LLM_BASE_URL": "u",
        "RA_SEARCH_URL": "u",
        "RA_FIRECRAWL_URL": "u",
    }
    s = AppConfig.from_env(base)
    assert s.pii_enabled and s.pii_fail_closed and s.pii_threshold == 0.5 and s.pii_trusted_mcp == []
    s = AppConfig.from_env(
        {
            **base,
            "RA_PII_ENABLED": "false",
            "RA_PII_GLINER_URL": "http://gliner:8000/",
            "RA_PII_GLINER_KEY": "secret-gliner-key-123",
            "RA_PII_THRESHOLD": "0.6",
            "RA_PII_FAIL_CLOSED": "false",
            "RA_PII_TRUSTED_MCP": "grossrat, data-bs",
        }
    )
    assert not s.pii_enabled and not s.pii_fail_closed and s.pii_threshold == 0.6
    assert s.pii_gliner_url == "http://gliner:8000" and s.pii_trusted_mcp == ["grossrat", "data-bs"]
    assert "secret-gliner-key-123" not in str(s)


def test_blocked_note_survives_chat_and_docx_rendering_with_sources():
    import io

    import docx

    from bebbi_deep_research.services.docx_export import render_docx
    from bebbi_deep_research.services.privacy import attach_blocked_note
    from bebbi_deep_research.services.report import build_sources, ui_markdown

    gate = gate_with(FakeGliner())
    gate.blocked.update({"search": 2})
    gate.declined.append({"kind": "search", "value": "Hans Muster Basel", "labels": ["Person"]})
    note = blocked_note(gate)
    report = "# Bericht\n\nErgebnis [1].\n\n## Quellen\n\n[1] Beispiel. https://example.ch (Stand 2026; abgerufen am 2026-12-01)\n"
    combined = attach_blocked_note(report, note)
    sources = build_sources(combined)
    assert len(sources) == 1
    chat_md = ui_markdown(combined, sources)
    assert "*Datenschutz: 2 Suchanfragen wurden wegen Personendaten nicht gesendet.*" in chat_md
    assert "Hans Muster Basel" in chat_md
    assert chat_md.index("*Datenschutz:") < chat_md.index("## Quellen")

    doc = docx.Document(io.BytesIO(render_docx(combined, sources, task="Test", preset="verwaltung_web", depth="quick")))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "Datenschutz: 2 Suchanfragen wurden wegen Personendaten nicht gesendet." in text
    assert "Hans Muster Basel" in text


async def test_detect_long_handles_malformed_task_answers_and_quotes_ids():
    long_text = "Stadtklima. " * 2500

    # Non-dict JSON from upload or task endpoint raises GlinerUnavailable, not AttributeError.
    gliner_list = Gliner(
        PiiSettings(url="http://gliner", poll_seconds=0),
        transport=httpx2.MockTransport(lambda req: httpx2.Response(202, json=["not-a-dict"])),
    )
    with pytest.raises(GlinerUnavailable):
        await gliner_list.detect_long(long_text)

    # Finished task missing resource_id raises GlinerUnavailable instead of requesting /resource/None.
    def missing_res(req: httpx2.Request) -> httpx2.Response:
        if req.url.raw_path == b"/extract_entities/async/upload":
            return httpx2.Response(202, json={"task_id": "t/1"})
        if req.url.raw_path == b"/task/t%2F1":
            return httpx2.Response(200, json={"status": "finished"})
        return httpx2.Response(500)

    seen_paths = []

    def tracking_missing(req: httpx2.Request) -> httpx2.Response:
        seen_paths.append(req.url.raw_path.decode())
        return missing_res(req)

    gliner_missing = Gliner(
        PiiSettings(url="http://gliner", poll_seconds=0), transport=httpx2.MockTransport(tracking_missing)
    )
    with pytest.raises(GlinerUnavailable, match="resource id"):
        await gliner_missing.detect_long(long_text)
    assert seen_paths == ["/extract_entities/async/upload", "/task/t%2F1"]


async def test_precheck_respects_max_files():
    fake = FakeGliner()
    gliner = Gliner(PiiSettings(url="http://gliner"), transport=httpx2.MockTransport(fake))
    files = [PrecheckFile(name=f"f{i}.txt", text="Stadtklima") for i in range(6)]
    res = await precheck(gliner, PrecheckRequest(files=files), max_files=2)
    assert res == {"status": "clean", "findings": []} and len(fake.bodies) == 2
