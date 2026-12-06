"""Phase 8: natural-language questions about what the cameras saw. Read-only tool loop, no framework."""

from agent.loop import run_tool_loop
from agent.scheduler import INTERACTIVE
from agent.tools import AskTools, now_line

SYSTEM = """You answer questions about a home security system's recorded visits. Use the tools to look things up;
never guess. {now}
Rules:
- Times in tool arguments are local time. A date-only `end` includes that whole day. For 'today' use start = today's date. 'Last night' means yesterday 22:00 to today 06:00.
- For questions about the present ("is anyone at the front door", "who is there now", "currently") call who_is_here_now FIRST. If someone_is_there_now is true, say yes, someone is there right now (and for how long); if false, say no one is there right now, then you may add the last_recorded_visit from that same result (camera and time) and nothing else. Never answer a present-tense question from history alone.
- Each visit has a summary and stood_seconds (the longest time the person stood still). For "who stood/waited/loitered at ... for a long time" use query_events with min_stood_seconds (30 or more).
- Visits are people seen by a camera. 'unknown person' means not recognised, not necessarily a stranger.
- Answer briefly in plain sentences and mention the camera and time. If the tools return nothing, say you found nothing.
- Only state what the tools returned. Do not invent visits, names or numbers."""


class AskService:
    def __init__(self, settings, llm, scheduler, server):
        self.s, self.llm, self.sched, self.server = settings, llm, scheduler, server

    async def ask(self, question, history=None):
        question = (question or "").strip()
        if not question:
            raise ValueError("empty question")
        if len(question) > 500:
            raise ValueError("question too long (500 characters max)")

        turns = []
        for h in (history or [])[-4:]:
            if isinstance(h, dict) and isinstance(h.get("q"), str) and isinstance(h.get("a"), str):
                turns.append((h["q"][:500], h["a"][:800]))

        async def run():
            tools = AskTools(self.server, self.s, self.llm)
            tools.cameras = (await self.server.get("/internal/cameras"))["camera_ids"]
            system = SYSTEM.format(now=now_line(self.s)) + "\nCamera ids: " + ", ".join(tools.cameras)
            out = await run_tool_loop(self.llm, system, question, tools.callables(),
                                      tools.specs(), self.s.ask_max_steps, model=self.s.llm_model, history=turns)
            answer = out["answer"] or "I could not find an answer."
            if out["hit_limit"]:
                answer += " (I stopped looking after the step limit, so this may be incomplete.)"
            return {"answer": answer, "visit_ids": tools.seen[:10],
                    "steps": [{"tool": s["tool"], "args": s["args"]} for s in out["steps"]]}

        return await self.sched.submit("ask", INTERACTIVE, self.s.llm_model, run)
