"""Agent HTTP service (127.0.0.1:8090 by default). Owns the scheduler, the Ollama client, and the
services (descriptions, Ask, rule drafting, investigations, digest, health). Only ever reaches data
through the server's /internal API. The server proxies browser requests here."""

import asyncio
import logging
import time

from aiohttp import web

from agent.ask import AskService
from agent.digest import DigestService
from agent.health import HealthAgent
from agent.investigate import Investigator
from agent.llm import LLMUnavailable, OllamaClient
from agent.rule_author import RuleAuthor
from agent.scheduler import Scheduler
from agent.server_client import ServerClient, ServerError
from agent.tools import fmt_ts
from agent.vlm import DescriptionService
from server.auth import require_bearer

logger = logging.getLogger("guardsense.agent")

AGENT = web.AppKey("agent", object)
TASKS = web.AppKey("tasks", list)


class Agent:
    def __init__(self, settings, llm=None, server=None):
        self.s = settings
        self.llm = llm or OllamaClient(settings)
        self.server = server or ServerClient(settings.server_url, settings.internal_api_token)
        self.scheduler = Scheduler(settings, self.llm, recorder=self._record, visits_active=self._visits_active)
        self.describer = DescriptionService(settings, self.llm, self.scheduler, self.server)
        self.asker = AskService(settings, self.llm, self.scheduler, self.server)
        self.rule_author = RuleAuthor(settings, self.llm, self.scheduler, self.server)
        self.investigator = Investigator(settings, self.llm, self.scheduler, self.server)
        self.digest = DigestService(settings, self.llm, self.scheduler, self.server)
        self.health = HealthAgent(settings, self.llm, self.scheduler, self.server, self.status)
        self.active_visits = 0
        self.last_poll_error = None
        self.investigating = set()

    def _visits_active(self):
        return self.active_visits > 0

    async def _record(self, row):
        try:
            await self.server.post("/internal/jobs", row)
        except ServerError:
            pass   # job history is nice-to-have

    async def poll_once(self):
        work = await self.server.get("/internal/work")
        self.active_visits = sum(1 for v in work["describe"] if v["status"] == "active")
        await self.describer.poll_once()
        await self._investigations(work["investigate"])
        await self.digest.maybe_run()

    async def _investigations(self, queued):
        for v in queued:
            if v["id"] in self.investigating:
                continue
            if time.time() - v["start_ts"] > self.s.investigate_max_age_minutes * 60:
                await self.server.patch(f"/internal/visits/{v['id']}", {"investigation_state": "skipped"})
                continue
            self.investigating.add(v["id"])
            await self.server.patch(f"/internal/visits/{v['id']}", {"investigation_state": "running"})
            fut = self.investigator.submit(v["id"])
            fut.add_done_callback(lambda f, vid=v["id"]: self.investigating.discard(vid))

    async def poll_loop(self):
        while True:
            try:
                await self.poll_once()
                self.last_poll_error = None
            except (ServerError, LLMUnavailable) as e:
                self.last_poll_error = str(e)
            except Exception:
                logger.exception("poll failed")
            await asyncio.sleep(self.s.poll_seconds)

    async def status(self):
        return {"ollama": await self.llm.status(), "scheduler": self.scheduler.snapshot(),
                "models": {"llm": self.s.llm_model, "vlm": self.s.vlm_model, "embed": self.s.embed_model},
                "profile": self.s.model_profile, "last_poll_error": self.last_poll_error,
                "next_digest": self.s.digest_time, "last_digest": self.digest._done_for,
                "now": fmt_ts(time.time(), self.digest.tz)}


@web.middleware
async def _auth(request, handler):
    require_bearer(request, request.app[AGENT].s.internal_api_token, "internal token")
    return await handler(request)


async def _body(request):
    try:
        return await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="expected a JSON body")


def _guard(fn):
    """Maps service errors to HTTP: bad input 400, nothing to resume 409, model down 503."""
    async def handler(request):
        try:
            return web.json_response(await fn(request))
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        except LookupError as e:
            raise web.HTTPConflict(text=str(e))
        except (LLMUnavailable, ServerError) as e:
            return web.json_response({"error": f"AI features are offline: {e}", "offline": True}, status=503)
    return handler


def create_app(settings, agent=None, background=True):
    agent = agent or Agent(settings)
    app = web.Application(middlewares=[_auth])
    app[AGENT] = agent

    async def status(request):
        return await agent.status()

    async def ask(request):
        return await agent.asker.ask(
            (body := await _body(request)).get("question"), body.get("history"))

    async def rule_draft(request):
        return await agent.rule_author.draft((await _body(request)).get("text"))

    async def resume(request):
        return {"ok": True, "result": bool(await agent.investigator.resume(
            request.match_info["visit_id"], (await _body(request)).get("decision")))}

    async def digest_run(request):
        date = (await _body(request)).get("date") or agent.digest.today()
        return await agent.digest.run(date)

    async def health_ask(request):
        return await agent.health.ask((await _body(request)).get("question"))

    for method, path, fn in (("get", "/status", status), ("post", "/ask", ask), ("post", "/rules/draft", rule_draft),
                             ("post", "/investigate/{visit_id}/resume", resume), ("post", "/digest/run", digest_run),
                             ("post", "/health/ask", health_ask)):
        getattr(app.router, f"add_{method}")(path, _guard(fn))

    async def start(app):
        app[TASKS] = []
        await agent.investigator.start()
        agent.scheduler.start()     # request handlers submit jobs to it, so it always runs
        if background:
            app[TASKS].append(asyncio.create_task(agent.poll_loop()))

    async def stop(app):
        for t in app.get(TASKS, []):
            t.cancel()
        await agent.scheduler.stop()
        await agent.investigator.close()
        await agent.llm.close()
        await agent.server.close()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return app
