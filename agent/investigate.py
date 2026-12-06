"""Phase 10: investigation of one visit as a LangGraph flow with a SQLite checkpointer.

    gather -> assess -+-> (unclear, low confidence, first time) -> widen -> gather
                      +-> (all clear)                            -> finalize
                      +-> (suspicious / unclear / high severity) -> park -> review[interrupt] -> finalize

The graph is the only place LangGraph is used: it needs a pause for a human decision that survives a
restart. The gather step is deterministic tool calls (cheap, reliable on a 2B model); the one LLM call
is `assess`. Every step is written to investigation_steps so /review can show the reasoning."""

import logging
import os
import time
from typing import TypedDict

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from agent.scheduler import INTERACTIVE, INVESTIGATE
from agent.tools import fmt_ts, tzinfo

logger = logging.getLogger("guardsense.investigate")

ASSESS_SCHEMA = {
    "type": "object",
    "properties": {
        "assessment": {"type": "string", "enum": ["expected", "suspicious", "unclear"]},
        "severity": {"type": "string", "enum": ["low", "medium", "high"]},
        "confidence": {"type": "number"},
        "reasoning": {"type": "string"},
    },
    "required": ["assessment", "severity", "confidence", "reasoning"],
}

SYSTEM = """You assess one visit seen by a home security camera, using ONLY the evidence given.
Say 'expected' when it looks like a known resident or routine, 'suspicious' when an unrecognised person lingers,
appears on several cameras in a pattern, or acts oddly, and 'unclear' when the evidence is not enough.
Keep the reasoning to two sentences and cite only facts from the evidence. Output JSON only."""

DECISIONS = {"expected", "suspicious", "dismiss"}


class State(TypedDict, total=False):
    visit_id: str
    step: int
    window: int
    widened: bool
    evidence: dict
    verdict: dict
    human: dict


class Investigator:
    def __init__(self, settings, llm, scheduler, server):
        self.s, self.llm, self.sched, self.server = settings, llm, scheduler, server
        self.tz = tzinfo(settings.tz)
        self.graph = None
        self._conn = None

    async def start(self):
        os.makedirs(self.s.data_dir, exist_ok=True)
        self._conn = await aiosqlite.connect(os.path.join(self.s.data_dir, "agent_checkpoints.db"))
        saver = AsyncSqliteSaver(self._conn)
        await saver.setup()
        self.graph = self._build().compile(checkpointer=saver)

    async def close(self):
        if self._conn:
            await self._conn.close()


    def _build(self):
        g = StateGraph(State)
        for name, fn in (("gather", self.gather), ("assess", self.assess), ("widen", self.widen),
                         ("park", self.park), ("review", self.review), ("finalize", self.finalize)):
            g.add_node(name, fn)
        g.add_edge(START, "gather")
        g.add_edge("gather", "assess")
        g.add_conditional_edges("assess", self.route, {"widen": "widen", "park": "park", "finalize": "finalize"})
        g.add_edge("widen", "gather")
        g.add_edge("park", "review")
        g.add_edge("review", "finalize")
        g.add_edge("finalize", END)
        return g

    def route(self, state):
        v = state["verdict"]
        if (v["assessment"] == "unclear" and v["confidence"] < 0.5 and not state.get("widened")
                and state.get("step", 0) < self.s.investigate_max_steps):
            return "widen"
        if v["assessment"] == "suspicious" or v["assessment"] == "unclear" or v["severity"] == "high":
            return "park"
        return "finalize"

    async def _step(self, state, node, tool=None, inp=None, out=None):
        n = state.get("step", 0) + 1
        try:
            await self.server.post("/internal/steps", {"visit_id": state["visit_id"], "step": n, "node": node,
                                                       "tool": tool, "input": inp, "output": out})
        except Exception as e:  # the trail is helpful, not essential
            logger.info("step not recorded: %s", e)
        return n

    async def gather(self, state):
        vid, window = state["visit_id"], state.get("window", 300)
        visit = (await self.server.get(f"/internal/visits/{vid}"))["visit"]
        evidence = {
            "visit": {"camera": visit["camera_id"], "start": fmt_ts(visit["start_ts"], self.tz),
                      "duration_s": round(visit["duration_s"] or 0), "night": visit["is_night"],
                      "known_as": visit["label"], "description": visit.get("description"),
                      "descriptions": [d["vlm"].get("description") for d in visit.get("descriptions", [])][-4:]},
            "timeline": await self.server.get(f"/internal/visits/{vid}/timeline"),
            "other_cameras": (await self.server.get(f"/internal/visits/{vid}/near", window=window))["visits"][:6],
            "closest_known_people": (await self.server.get(f"/internal/visits/{vid}/compare"))["people"],
            "similar_past_visits": (await self.server.get(f"/internal/visits/{vid}/similar"))["visits"][:5],
        }
        n = state.get("step", 0)
        for tool, key in (("timeline", "timeline"), ("tracks_near", "other_cameras"),
                          ("compare_to_known", "closest_known_people"), ("similar_visits", "similar_past_visits")):
            n = await self._step({**state, "step": n}, "gather", tool, {"window": window}, evidence[key])
        return {"evidence": evidence, "step": n}

    async def assess(self, state):
        prompt = "Evidence (JSON):\n" + str(state["evidence"])[:3000]
        result = await self.llm.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                                     model=self.s.llm_model, schema=ASSESS_SCHEMA, temperature=0.1)
        v = result.json()
        v["confidence"] = max(0.0, min(1.0, float(v.get("confidence", 0))))
        n = await self._step(state, "assess", None, None, v)
        return {"verdict": v, "step": n}

    async def widen(self, state):
        n = await self._step(state, "widen", None, {"window": state.get("window", 300)}, {"window": state.get("window", 300) * 3})
        return {"window": state.get("window", 300) * 3, "widened": True, "step": n}

    async def park(self, state):
        """Records the verdict and asks for a human BEFORE the interrupt (the interrupting node reruns on resume)."""
        v, vid = state["verdict"], state["visit_id"]
        await self.server.patch(f"/internal/visits/{vid}", {
            "investigation_state": "needs_review", "verdict_json": v, "severity": v["severity"]})
        if v["assessment"] == "suspicious":
            await self.server.post("/internal/notify", {
                "level": v["severity"], "title": "Suspicious visit needs review",
                "body": v["reasoning"][:300], "visit_id": vid})
        return {"step": await self._step(state, "park", None, None, {"state": "needs_review"})}

    async def review(self, state):
        answer = interrupt({"visit_id": state["visit_id"], "verdict": state["verdict"]})
        return {"human": answer}

    async def finalize(self, state):
        v, vid, human = state["verdict"], state["visit_id"], state.get("human")
        patch = {"investigation_state": "done", "verdict_json": {**v, **({"human": human["decision"]} if human else {})},
                 "severity": v["severity"]}
        if human:
            patch["reviewed_by_user"] = human["decision"]
            if human["decision"] == "expected":
                patch["severity"] = "low"
        await self.server.patch(f"/internal/visits/{vid}", patch)
        return {"step": await self._step(state, "finalize", None, human, patch)}


    async def run(self, visit_id):
        config = {"configurable": {"thread_id": visit_id}}
        try:
            await self.server.patch(f"/internal/visits/{visit_id}", {"investigation_state": "running"})
            return await self.graph.ainvoke({"visit_id": visit_id, "step": 0, "window": 300}, config)
        except Exception:
            logger.exception("investigation of %s failed", visit_id)
            try:
                await self.server.patch(f"/internal/visits/{visit_id}", {"investigation_state": "failed"})
            except Exception:
                pass
            raise

    def submit(self, visit_id):
        return self.sched.submit("investigate", INVESTIGATE, self.s.llm_model, lambda: self.run(visit_id),
                                 visit_id=visit_id, coalesce_key=f"inv:{visit_id}", max_attempts=1)

    async def resume(self, visit_id, decision):
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {sorted(DECISIONS)}")
        config = {"configurable": {"thread_id": visit_id}}
        state = await self.graph.aget_state(config)
        if not state or not state.next:
            raise LookupError("nothing is waiting for a decision on this visit")

        async def go():
            return await self.graph.ainvoke(Command(resume={"decision": decision, "ts": time.time()}), config)
        return await self.sched.submit("investigate_resume", INTERACTIVE, self.s.llm_model, go, visit_id=visit_id)
