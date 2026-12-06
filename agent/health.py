"""Phase 12: a read-only assistant that explains what is wrong ("why is the side gate camera dark?").
It can only READ status, logs, DB counts and job history; it cannot change anything."""

from agent.loop import run_tool_loop, tool_spec
from agent.scheduler import INTERACTIVE
from agent.tools import now_line

SYSTEM = """You are the maintenance assistant of a home security system. Diagnose using the tools; never guess.
{now}
Check camera_status first for camera questions, recent_logs for errors, llm_status for AI problems, system_status for disk.
Answer in a few plain sentences: what is wrong (or that all is fine), the likely cause, and one concrete thing to try.
You cannot fix anything yourself; say what the owner should do. Only report what the tools returned."""


class HealthAgent:
    def __init__(self, settings, llm, scheduler, server, status_provider):
        self.s, self.llm, self.sched, self.server = settings, llm, scheduler, server
        self.status_provider = status_provider      # async () -> agent/ollama status dict

    def _tools(self):
        server = self.server

        async def camera_status():
            return (await server.get("/internal/health/status"))["cameras"]

        async def system_status():
            d = await server.get("/internal/health/status")
            return {"capture_connected": d["capture_connected"], "capture": d["capture"], "server": d["server"],
                    "disk": d["disk"], "database": await server.get("/internal/health/db")}

        async def recent_logs(minutes=30, level=None, contains=None):
            return await server.get("/internal/health/logs", minutes=minutes, level=level, contains=contains)

        async def llm_status():
            return {"agent": await self.status_provider(), "recent_jobs": (await server.get("/internal/jobs"))["jobs"][:8]}

        return {"camera_status": camera_status, "system_status": system_status,
                "recent_logs": recent_logs, "llm_status": llm_status}

    @staticmethod
    def _specs():
        return [
            tool_spec("camera_status", "Per camera: frame age, fresh or stale, reconnects, last error, fps."),
            tool_spec("system_status", "Capture connection, uptime, disk space, database row counts."),
            tool_spec("recent_logs", "Recent server/capture log lines.",
                      {"minutes": {"type": "integer"}, "level": {"type": "string", "enum": ["ERROR", "WARNING", "INFO"]},
                       "contains": {"type": "string"}}),
            tool_spec("llm_status", "Ollama reachability, loaded models, queue and recent AI jobs."),
        ]

    async def ask(self, question):
        question = (question or "").strip() or "Is everything working?"
        if len(question) > 500:
            raise ValueError("question too long (500 characters max)")

        async def run():
            out = await run_tool_loop(self.llm, SYSTEM.format(now=now_line(self.s)), question, self._tools(),
                                      self._specs(), self.s.health_max_steps, model=self.s.llm_model)
            return {"answer": out["answer"] or "I could not determine the cause.",
                    "steps": [{"tool": s["tool"], "args": s["args"]} for s in out["steps"]]}
        return await self.sched.submit("health", INTERACTIVE, self.s.llm_model, run)
