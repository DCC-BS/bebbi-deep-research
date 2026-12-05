"""Job runner: claims queued jobs, runs them, re-queues stale ones, applies retention, delivers into the chat.

The night window and the daytime rule are in `services/policy.py`.
"""

import asyncio
import json
import time
import uuid
from collections.abc import Callable

import httpx2
from dcc_backend_common.logger import get_logger
from structlog.contextvars import bind_contextvars, bound_contextvars

from bebbi_deep_research.engine import LLM, ResearchAgent, Tools
from bebbi_deep_research.engine.config import MIX
from bebbi_deep_research.engine.llm import LlmSettings, llm_limiter
from bebbi_deep_research.engine.pii import Gliner
from bebbi_deep_research.services.db import DB
from bebbi_deep_research.services.own_sources import to_engine, without_texts
from bebbi_deep_research.services.policy import describe_error, in_window, runs_by_day
from bebbi_deep_research.services.privacy import (
    attach_blocked_note,
    blocked_note,
    blocked_stats,
    make_gate,
    pii_settings,
)
from bebbi_deep_research.services.report import (
    build_sources,
    fit_delivery,
    limit_sources,
    owui_source_events,
    ui_markdown,
)
from bebbi_deep_research.utils.app_config import AppConfig

logger = get_logger(__name__)
LIVE = ("starting", "running")
MAX_ATTEMPTS = 3  # a job that was interrupted (pod killed, stalled) this often is given up with an error
FINISHED = ("done", "error", "cancelled")
CANCELLED_TEXT = "Die Recherche wurde abgebrochen. Es wird kein Bericht erstellt."
DRAFT_DAYS = 14


def log_context(job: dict):
    """Bind the job id and the request id it was submitted with (pipe: "<chat_id>:<message_id>") to every log line."""
    return bound_contextvars(job_id=job["id"], request_id=job.get("request_id"))


def _no_texts(raw: str | None) -> str | None:
    """The stored own sources of a job (JSON) without the file texts."""
    stored = without_texts(json.loads(raw or "null"))
    return json.dumps(stored, ensure_ascii=False) if stored else None


def make_agent_factory(cfg, settings: AppConfig) -> Callable[..., ResearchAgent]:
    """Return ``make_agent(job_id, on_event=None)``, which builds a research agent with its own LLM and tools.

    "{job}" in the LLM and search keys is replaced by the job id (gateway metering). All agents of the factory share
    one limiter, so the process sends at most ``RA_LLM_CONCURRENCY`` requests to the LLM endpoint at a time.
    Every agent gets its own personal-data gate (engine/pii.py) on one shared GLiNER client.
    """
    limiter = llm_limiter(settings.llm_concurrency)
    gliner = Gliner(pii_settings(settings))
    if settings.pii_enabled and not settings.pii_gliner_url:
        logger.error("RA_PII_GLINER_URL not set: every search, fetch and MCP call is blocked (RA_PII_FAIL_CLOSED)")

    def make_agent(job_id: str, on_event=None) -> ResearchAgent:
        llm = LLM(
            LlmSettings(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key.replace("{job}", job_id),
                embed_base_url=settings.llm_embed_base_url,
                embed_api_key=settings.llm_embed_api_key.replace("{job}", job_id),
                models={"think": settings.model_think, "fast": settings.model_fast, "embed": settings.model_embed},
                extra_body={
                    r: b for r, b in (("think", settings.extra_body_think), ("fast", settings.extra_body_fast)) if b
                },
                timeout=settings.llm_timeout_seconds,
                max_retries=settings.llm_max_retries,
            ),
            limiter=limiter,
        )
        tools = Tools(
            search_url=settings.search_url,
            search_key=settings.search_key.replace("{job}", job_id),
            firecrawl_url=settings.firecrawl_url,
            firecrawl_key=settings.firecrawl_key,
            gate=make_gate(gliner),
        )
        return ResearchAgent(cfg, llm, tools, on_event=on_event)

    return make_agent


async def close_agent(agent) -> None:
    """Release HTTP connections of one agent (MCP sessions, search/fetch client)."""
    for c in list(getattr(agent, "_mcp_clients", {}).values()):
        try:
            c.http.close()
        except Exception:
            pass
    llm = getattr(agent, "llm", None)
    if llm is not None and hasattr(llm, "aclose"):
        try:
            await llm.aclose()
        except Exception as e:  # closing is best effort; the job result is already stored
            logger.warning("llm clients not closed", error=e)
    http = getattr(getattr(agent, "tools", None), "http", None)
    if http is not None:
        try:
            await http.aclose()
        except Exception:
            pass


class JobRunner:
    """Worker loop: claims queued jobs (night window, daytime rule), runs them, re-queues stale ones, delivers."""

    def __init__(
        self,
        settings: AppConfig,
        db: DB,
        cfg,
        agent_factory: Callable[..., ResearchAgent],
        http_factory=None,
        usage=None,
    ):
        """Create the runner (the loop starts with `start`).

        Args:
            settings: Service configuration.
            db: Jobs database.
            cfg: Presets and budgets.
            agent_factory: ``agent_factory(job_id, on_event)`` builds the research agent of a job.
            http_factory: Returns the HTTP client for Open WebUI calls (tests pass a fake).
            usage: Usage events (`research.done`, `research.failed`); None logs none.
        """
        self.settings, self.db, self.cfg, self.make_agent = settings, db, cfg, agent_factory
        self.usage = usage
        self.http_factory = http_factory or (lambda: httpx2.AsyncClient(timeout=30))
        self.tasks: dict[str, asyncio.Task] = {}
        # job id -> claim token of this run (only the claiming run may write the final status)
        self.owners: dict[str, str] = {}
        self.day: set[str] = set()  # running jobs that took a daytime slot
        self._bg: set[asyncio.Task] = set()  # re-deliveries, cancel notices
        self._cancelled: set[str] = set()  # local runs stopped because their job was cancelled
        self._loop_task: asyncio.Task | None = None
        self._stopping = False
        self._last_sweep = 0.0
        self.retry_delay = 2.0
        self.sweep_after = 300.0  # a finished job whose delivery failed or is missing is delivered again after this

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Start the worker loop."""
        self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Graceful shutdown: stop claiming, cancel running jobs and put them back into the queue."""
        self._stopping = True
        if self._loop_task:
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
        pending = list(self.tasks.values()) + list(self._bg)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    # ---------------------------------------------------------------- loop
    async def _loop(self) -> None:
        last_purge = 0.0
        while True:
            try:
                await self.tick()
                if time.time() - last_purge > 3600:
                    last_purge = time.time()
                    await self.purge(last_purge)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("worker loop error", error=e)
            await asyncio.sleep(self.settings.poll_seconds)

    async def purge(self, now: float) -> None:
        """Apply the retention rules (run hourly by the worker loop).

        Drafts are deleted after 14 days, finished jobs (report, evidence, own sources) after RA_JOB_RETENTION_DAYS.
        File texts that finished jobs of older versions still carry are removed.
        """
        await self.db.execute("delete from drafts where created < :t", t=now - DRAFT_DAYS * 86400)
        finished = ", ".join(f"'{s}'" for s in FINISHED)
        n = await self.db.execute(
            f"delete from jobs where status in ({finished}) and coalesce(finished, created) < :t",
            t=now - self.settings.job_retention_days * 86400,
        )
        if n:
            logger.info("finished jobs deleted", count=n, retention_days=self.settings.job_retention_days)
        rows = await self.db.run(
            f"select id, own_sources from jobs where status in ({finished}) and own_sources like :p limit 100",
            p='%"text":%',
        )
        for r in rows:
            await self.db.execute(
                f"update jobs set own_sources=:o where id=:i and status in ({finished})",
                o=_no_texts(r["own_sources"]),
                i=r["id"],
            )
        if rows:
            logger.info("file texts of finished jobs removed", count=len(rows))

    async def tick(self) -> None:
        """Run one loop step: heartbeats, stale jobs, claiming new jobs, the delivery sweep."""
        s = self.settings
        now = time.time()
        # heartbeat for our jobs; jobs of dead replicas (no heartbeat) go back to the queue
        for jid in list(self.tasks):
            alive = await self.db.execute(
                "update jobs set heartbeat=:h where id=:i and owner=:o and status in ('starting','running')",
                h=now,
                i=jid,
                o=self.owners.get(jid, ""),
            )
            if not alive and not self.tasks[jid].done():  # cancelled through another replica: stop our run
                rows = await self.db.run("select status from jobs where id=:i", i=jid)
                if rows and rows[0]["status"] == "cancelled":
                    self._stop_run(jid)
        stale = "status in ('starting','running') and coalesce(heartbeat, created) < :t"
        for r in await self.db.run(
            "select id, user_id, chat_id, message_id, own_sources, request_id, preset, depth, created, started "
            f"from jobs where {stale} "
            "and coalesce(attempts,0) >= :m",
            t=now - s.stale_seconds,
            m=MAX_ATTEMPTS,
        ):
            msg = (
                f"Die Recherche wurde {MAX_ATTEMPTS} Mal unterbrochen und abgebrochen. "
                "Bitte versuchen Sie es erneut oder wenden Sie sich an den Betrieb."
            )
            if await self.db.execute(
                "update jobs set status='error', finished=:f, error=:e, owner=null, own_sources=:o where id=:i and "
                + stale,
                f=now,
                e=msg,
                o=_no_texts(r["own_sources"]),
                i=r["id"],
                t=now - s.stale_seconds,
            ):
                with log_context(r):
                    logger.error("job given up after repeated interruptions", attempts=MAX_ATTEMPTS)
                    self._outcome("research.failed", r, reason="interrupted", error_type="Interrupted")
                    await self._safe_deliver(r, f"Die Recherche ist fehlgeschlagen. {msg}")
        n = await self.db.execute(f"update jobs set status='queued', owner=null where {stale}", t=now - s.stale_seconds)
        if n:
            logger.warning("re-queued stale jobs", count=n)
        for k in [k for k, t in self.tasks.items() if t.done()]:
            self.tasks.pop(k), self.owners.pop(k, None), self.day.discard(k)
        window_ok = in_window(s)
        # in the window all workers count; outside only daytime jobs (a night job still running takes no daytime slot)
        free = s.workers - len(self.tasks) if window_ok else s.day_workers - len(self.day)
        if free > 0 and not self._stopping:
            rows = await self.db.run(
                "select id, preset, depth, run_when from jobs where status='queued' "
                "and (run_when='now' or :w = 1) order by created limit 200",
                w=1 if window_ok else 0,
            )
            for r in rows:
                if free <= 0:
                    break
                by_day = runs_by_day(self.cfg, r["preset"], r["depth"])
                if (
                    not window_ok and not by_day
                ):  # the daytime rule is checked when the job starts, not only when it was submitted
                    continue
                # atomic claim: with several replicas only one wins
                token = uuid.uuid4().hex
                if await self.db.execute(
                    "update jobs set status='starting', heartbeat=:h, owner=:o, attempts=coalesce(attempts,0)+1 "
                    "where id=:i and status='queued'",
                    h=now,
                    o=token,
                    i=r["id"],
                ):
                    old = self.tasks.get(r["id"])
                    if (
                        old and not old.done()
                    ):  # a run of this job that another replica gave up on: it must not write any more
                        old.cancel()
                    self.tasks[r["id"]], self.owners[r["id"]] = asyncio.create_task(self.run_job(r["id"], token)), token
                    if by_day:
                        self.day.add(r["id"])
                    free -= 1
        if now - self._last_sweep > 60:
            self._last_sweep = now
            await self._sweep_deliveries(now)

    def _stop_run(self, job_id: str) -> None:
        task = self.tasks.get(job_id)
        if task is not None and not task.done():
            self._cancelled.add(job_id)
            task.cancel()

    async def cancel(self, job: dict) -> bool:
        """Cancel a queued or running job: status `cancelled`, the run stops, the chat is told in German.

        `job` is the job's row (id, own_sources and the delivery fields). Returns False if the job had already ended.
        """
        if not await self.db.execute(
            "update jobs set status='cancelled', finished=:f, error=:e, owner=null, own_sources=:o "
            "where id=:i and status in ('queued','starting','running')",
            f=time.time(),
            e=CANCELLED_TEXT,
            o=_no_texts(job.get("own_sources")),
            i=job["id"],
        ):
            return False
        with log_context(job):
            logger.info("job cancelled")
            self._stop_run(job["id"])  # a run on another replica stops at its next heartbeat
            t = asyncio.create_task(self._safe_deliver(job, CANCELLED_TEXT))
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return True

    async def _sweep_deliveries(self, now: float) -> None:
        """Deliver finished jobs again whose delivery failed or was cut off by a shutdown (up to 3 times)."""
        rows = await self.db.run(
            "select * from jobs where status='done' and finished < :a and finished > :b "
            "and coalesce(delivery_tries,0) < 3 and (delivery is null or delivery like 'failed%') "
            "order by finished limit 1",
            a=now - self.sweep_after,
            b=now - 86400,
        )
        for job in rows:
            if await self.db.execute(
                "update jobs set delivery_tries=coalesce(delivery_tries,0)+1 "
                "where id=:i and coalesce(delivery_tries,0)=:k",
                i=job["id"],
                k=job.get("delivery_tries") or 0,
            ):
                with log_context(job):  # the task copies the context: its delivery lines carry the ids too
                    logger.info("delivering again", previous=(job.get("delivery") or "none")[:60])
                    t = asyncio.create_task(
                        self._deliver_done(job, job["report"] or "", json.loads(job["evidence"] or "null"))
                    )
                self._bg.add(t)
                t.add_done_callback(self._bg.discard)

    # ----------------------------------------------------------------- job
    async def run_job(self, job_id: str, owner: str = "") -> None:
        """Run one claimed job and deliver its report; `owner` is the claim token of this run.

        Every log line of the run (engine included) carries `job_id` and the `request_id` stored with the job.
        """
        with log_context({"id": job_id}):
            await self._run_job(job_id, owner)

    async def _run_job(self, job_id: str, owner: str) -> None:
        guard = (
            "id=:i and owner=:o and status in ('starting','running')"  # only the run that claimed the job may change it
        )
        job = res = None
        events: list[dict] = []

        async def on_event(kind: str, text: str) -> None:
            events.append({"t": round(time.time(), 1), "kind": kind, "text": text})
            try:  # progress is nice to have: a database hiccup must not abort hours of research
                await self.db.execute(
                    "update jobs set events=:e, heartbeat=:h where id=:i and owner=:o",
                    e=json.dumps(events[-50:], ensure_ascii=False),
                    h=time.time(),
                    i=job_id,
                    o=owner,
                )
            except Exception as e:
                logger.warning("progress not stored", error=e)

        started = time.time()
        daytime = job_id in self.day
        agent = None
        try:
            job = (await self.db.run("select * from jobs where id=:i", i=job_id))[0]
            bind_contextvars(request_id=job.get("request_id"))  # reset when run_job's log context ends
            if not await self.db.execute(
                "update jobs set status='running', started=:t where " + guard, t=started, i=job_id, o=owner
            ):
                logger.warning("job no longer ours")
                return
            logger.info("job started", preset=job["preset"], depth=job["depth"])
            agent = self.make_agent(job_id, on_event)
            own = to_engine(json.loads(job.get("own_sources") or "null"), self.settings, self.http_factory)
            own_only = bool((json.loads(job.get("privacy") or "null") or {}).get("own_only"))
            async with asyncio.timeout(self.settings.job_timeout_seconds):
                res = await agent.run(
                    job["task"],
                    job["preset"],
                    job["depth"],
                    plan=json.loads(job["plan"]),
                    **({"own": own} if own else {}),
                    **({"own_only": True} if own_only else {}),
                )
            gate = getattr(getattr(agent, "tools", None), "gate", None)
            if note := blocked_note(gate):  # the report says what was not sent because of personal data
                res.report = attach_blocked_note(res.report, note)
            stats = {**res.stats, **blocked_stats(gate), "usage": res.usage}
            if not await self.db.execute(
                "update jobs set status='done', finished=:t, report=:r, stats=:s, evidence=:e, own_sources=:os "
                "where " + guard,
                t=time.time(),
                os=_no_texts(job.get("own_sources")),
                r=res.report,
                s=json.dumps(stats, ensure_ascii=False),
                e=json.dumps(res.ledger, ensure_ascii=False),
                i=job_id,
                o=owner,
            ):
                logger.warning("job no longer ours, result dropped")
                return
            u = res.usage or {}
            logger.info(
                "job done",
                runtime_s=round(time.time() - started, 1),
                calls=u.get("calls"),
                prompt_tokens=u.get("prompt_tokens"),
                completion_tokens=u.get("completion_tokens"),
            )
        except asyncio.CancelledError:
            # shutdown: the job starts again from the beginning on the next start (not counted as an attempt)
            await asyncio.shield(
                self.db.execute(
                    "update jobs set status='queued', owner=null, attempts=coalesce(attempts,1)-1 where " + guard,
                    i=job_id,
                    o=owner,
                )
            )
            if job_id in self._cancelled:
                self._cancelled.discard(job_id)
                logger.info("run stopped: job cancelled")
            else:
                logger.warning("job re-queued on shutdown")
            raise
        except Exception as e:
            logger.error("job failed", error=e)
            if job:
                self._outcome(
                    "research.failed",
                    {**job, "started": started},
                    reason="timeout" if isinstance(e, TimeoutError) else "error",
                    error_type=type(e).__name__,
                    daytime=daytime,
                    runtime_s=round(time.time() - started, 1),
                )
            message = describe_error(e)
            try:
                mine = await self.db.execute(
                    "update jobs set status='error', finished=:t, error=:e, own_sources=:os where " + guard,
                    t=time.time(),
                    e=message,
                    os=_no_texts((job or {}).get("own_sources")),
                    i=job_id,
                    o=owner,
                )
            except Exception as e2:  # database down as well: the stale-job requeue takes over
                logger.error("job error not stored", error=e2)
                mine = 0
            if mine and job:
                await self._safe_deliver(job, f"Die Recherche ist fehlgeschlagen. {message}")
            return
        finally:
            if agent is not None:
                await asyncio.shield(close_agent(agent))
        # delivery is separate from the run: a failure or a cancel here never touches the status of a finished job
        delivery, sources = await self._deliver_done(job, res.report, res.ledger)
        u = res.usage or {}
        self._outcome(
            "research.done",
            {**job, "started": started},
            daytime=daytime,
            runtime_s=round(time.time() - started, 1),
            llm_calls=u.get("calls"),
            prompt_tokens=u.get("prompt_tokens"),
            completion_tokens=u.get("completion_tokens"),
            sources=sources,
            delivery=delivery,
            pii_blocked=sum(stats.get("pii_blocked", {}).values()) + sum(stats.get("pii_unchecked", {}).values()),
        )

    def _outcome(self, action: str, job: dict, **fields) -> None:
        """Log the usage event of a finished run: what was researched (preset and its sources) and how it went.

        Flat fields only (logging contract): `preset`, `depth`, `engine`, `style` (mixed presets), `web`, `own_mode`,
        `own_only` (personal data: documents only), `mcp_servers` ("a+b"), `mcp_count`, `own_files`,
        `own_collections`, `queued_s`, plus the caller's fields.
        Never raises: telemetry must not change the outcome of a job.
        """
        if self.usage is None:
            return
        try:
            name = job.get("preset") or ""
            preset = self.cfg.preset(name) if self.cfg is not None else None
            parts = name.split(":")
            own = json.loads(job.get("own_sources") or "null") or {}
            created, started = job.get("created"), job.get("started")
            info = {
                "job_id": job.get("id"),
                "preset": name,
                "depth": job.get("depth"),
                "engine": getattr(preset, "engine", None),
                "style": parts[1] if name.startswith(MIX + ":") and len(parts) > 1 else None,
                "web": getattr(preset, "web", None),
                "own_mode": getattr(preset, "own_sources", None),
                "own_only": bool((json.loads(job.get("privacy") or "null") or {}).get("own_only")) or None,
                "mcp_servers": "+".join(sorted(preset.mcp)) if preset else None,
                "mcp_count": len(preset.mcp) if preset else None,
                "own_files": len(own.get("files") or []) if isinstance(own, dict) else 0,
                "own_collections": len(own.get("collections") or []) if isinstance(own, dict) else 0,
                "queued_s": round(started - created, 1) if created and started else None,
                **fields,
            }
            # log_event binds pseudonym_id into the context; bound_contextvars restores it, so it never leaks
            # into the worker loop's later lines
            with bound_contextvars(pseudonym_id=None):
                self.usage.log_event(action, job.get("user_id"), **{k: v for k, v in info.items() if v is not None})
        except Exception as e:
            logger.warning("usage event not logged", action=action, error=e)

    async def _deliver_done(self, job: dict, report: str, ledger: dict | None) -> tuple[str, int]:
        """Deliver the report; returns the delivery outcome (ok, skipped, failed) and the number of sources."""
        n = 0
        try:
            sources = build_sources(report, ledger)
            report, sources = limit_sources(report, sources)  # the route takes 200 sources: keep the most cited
            n = len(sources)
            return await self.deliver(job, ui_markdown(report, sources), sources), n
        except Exception as e:
            logger.error("delivery error", error=e)
            try:
                await self.db.execute(
                    "update jobs set delivery=:d where id=:i", d=f"failed: {type(e).__name__}: {e}"[:300], i=job["id"]
                )
            except Exception:
                pass
            return "failed", n

    async def _safe_deliver(self, job: dict, content: str) -> None:
        try:
            await self.deliver(job, content)
        except Exception as e:
            logger.error("delivery error", error=e)

    async def deliver(self, job: dict, content: str, sources: list[dict] | None = None) -> str:
        """Write the finished report into the Open WebUI assistant message of the job.

        Only if the delivery endpoint is configured and the job came from a chat. One call to the endpoint that the
        Open WebUI image adds (`POST /api/v1/dcc/deep-research/deliver`, shared secret, not an API key): it stores one
        `source` event per cited source (Open WebUI shows the citation badges and the source list), then the message
        text, and checks itself that the chat belongs to `user_id` and that the message was queued by the pipe for this
        job (no admin key is involved: since Open WebUI 0.12 an admin cannot write into other users' chats). Retried 3
        times; the outcome is stored in jobs.delivery (a failed delivery is tried again later, see _sweep_deliveries).
        If the delivery failed, the pipe returns the report on the next message.
        """
        s = self.settings
        if not (
            s.owui_delivery_url
            and s.owui_delivery_secret
            and job.get("chat_id")
            and job.get("message_id")
            and job.get("user_id")
        ):
            await self.db.execute("update jobs set delivery='skipped' where id=:i", i=job["id"])
            logger.info("delivery skipped", reason="no delivery endpoint/secret or job without chat")
            return "skipped"
        envelope = {
            "chat_id": job["chat_id"],
            "message_id": job["message_id"],
            "job_id": job["id"],
            "user_id": job.get("user_id") or "",
        }
        # within the route's size limits, else it refuses for good (400/413)
        content, payloads = fit_delivery(content, [e["data"] for e in owui_source_events(sources or [])], envelope)
        body = {**envelope, "content": content, "sources": payloads}
        outcome = "failed"
        for attempt in range(3):
            try:
                async with self.http_factory() as http:
                    r = await http.post(
                        s.owui_delivery_url, json=body, headers={"Authorization": f"Bearer {s.owui_delivery_secret}"}
                    )
                if r.status_code == 200:
                    outcome = "ok"
                    break
                outcome = f"failed: HTTP {r.status_code} {r.text[:200]}"
                if r.status_code in (400, 401, 403, 404, 413):  # not going to change by waiting
                    break
            except httpx2.HTTPError as e:
                outcome = f"failed: {type(e).__name__}: {e}"[:300]
            if attempt < 2:
                await asyncio.sleep(self.retry_delay * (attempt + 1))
        if outcome == "ok":
            logger.info("delivery ok", chat=job["chat_id"], sources=len(sources or []))
        else:
            logger.error("delivery failed", chat=job["chat_id"], outcome=outcome)
        await self.db.execute("update jobs set delivery=:d where id=:i", d=outcome[:300], i=job["id"])
        return "ok" if outcome == "ok" else "failed"
