"""Investigation of one visit: gather evidence, assess it with the local model, and when the result is
suspicious or unclear park it for a human decision.

    gather -> assess -+-> (unclear, low confidence, first time) -> widen the time window -> gather again
                      +-> (all clear)                            -> finalize
                      +-> (suspicious / unclear / high severity) -> park (needs_review) ... owner decides -> finalize

Plain async code, no workflow engine. The verdict is saved on the visit when it is parked, so a restart loses
nothing: the owner's decision on /review simply calls resume(), which reads the saved verdict and finalizes.
The gather step is deterministic tool calls (cheap, reliable on a 2B model); the one model call is `assess`.
Every step is written to investigation_steps so /review can show the reasoning."""

import logging
import time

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
Evidence notes: return_pattern (same person at this hour on several days = regular), camera_sequence (a route
across cameras or a revisited camera can mean casing the house), delivery_like (parcel, short stay = probably a
delivery), household_presence (is someone known home), repeat_history (what the owner decided before),
loiter_check (long standing, tools or a mask), time_context (odd hours vs normal delivery hours).
Use the history: an unrecognised person who has been seen before on other cameras or days is a returning visitor,
a first-time unknown at an odd hour is more suspicious. For a crowd, say how many are already known or seen before
and how many are new. Keep the reasoning to two sentences and cite only facts from the evidence. Output JSON only."""

DECISIONS = {"expected", "suspicious", "dismiss"}


class Investigator:
    def __init__(self, settings, llm, scheduler, server):
        self.s, self.llm, self.sched, self.server = settings, llm, scheduler, server
        self.tz = tzinfo(settings.tz)
        self.describe = None    # set by the agent: describes a visit snapshot with the vision model

    def route(self, state):
        v = state["verdict"]
        if (v["assessment"] == "unclear" and v["confidence"] < 0.5 and not state.get("widened")
                and state.get("step", 0) < self.s.investigate_max_steps):
            return "widen"
        if v["assessment"] in ("suspicious", "unclear") or v["severity"] == "high":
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
        trigger = (visit.get("verdict_json") or {}).get("trigger")
        if trigger:
            evidence["why_investigating"] = trigger
        before = evidence["similar_past_visits"]
        evidence["history"] = {"seen_before": len(before), "cameras": sorted({b["camera_id"] for b in before}),
                               "first_seen": fmt_ts(min(b["start_ts"] for b in before), self.tz) if before else None}
        crowd = await self.server.get(f"/internal/visits/{vid}/crowd")
        if crowd["count"] > 1:
            for p in crowd["people"][:3]:
                if not p["description"] and self.describe:
                    try:
                        p["description"] = await self.describe({"id": p["id"]})
                    except Exception as e:
                        logger.info("could not describe %s: %s", p["id"], e)
            evidence["crowd"] = {"count": crowd["count"],
                                 "known": sum(1 for p in crowd["people"] if p["label"]),
                                 "seen_before": sum(1 for p in crowd["people"] if p["seen_before"]),
                                 "people": crowd["people"]}
        context = await self.server.get(f"/internal/visits/{vid}/context")
        evidence.update(context)
        n = state.get("step", 0)
        for tool, key in tuple((k, k) for k in context) + (("timeline", "timeline"), ("tracks_near", "other_cameras"),
                          ("compare_to_known", "closest_known_people"), ("similar_visits", "similar_past_visits"),
                          ("crowd", "crowd")):
            if key in evidence:
                n = await self._step({**state, "step": n}, "gather", tool, {"window": window}, evidence[key])
        return {"evidence": evidence, "step": n}

    async def assess(self, state):
        prompt = "Evidence (JSON):\n" + str(state["evidence"])[:6000]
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
        """Saves the verdict and asks for a human; the decision arrives later through resume()."""
        v, vid = state["verdict"], state["visit_id"]
        await self.server.patch(f"/internal/visits/{vid}", {
            "investigation_state": "needs_review", "verdict_json": v, "severity": v["severity"]})
        if v["assessment"] == "suspicious":
            await self.server.post("/internal/notify", {
                "level": v["severity"], "title": "Suspicious visit needs review",
                "body": v["reasoning"][:300], "visit_id": vid})
        return {"step": await self._step(state, "park", None, None, {"state": "needs_review"})}

    async def finalize(self, state, human=None):
        v, vid = state["verdict"], state["visit_id"]
        patch = {"investigation_state": "done", "verdict_json": {**v, **({"human": human["decision"]} if human else {})},
                 "severity": v["severity"]}
        if human:
            patch["reviewed_by_user"] = human["decision"]
            if human["decision"] == "expected":
                patch["severity"] = "low"
        await self.server.patch(f"/internal/visits/{vid}", patch)
        return {"step": await self._step(state, "finalize", None, human, patch)}

    async def run(self, visit_id):
        state = {"visit_id": visit_id, "step": 0, "window": 300}
        try:
            await self.server.patch(f"/internal/visits/{visit_id}", {"investigation_state": "running"})
            while True:
                state.update(await self.gather(state))
                state.update(await self.assess(state))
                if self.route(state) != "widen":
                    break
                state.update(await self.widen(state))
            if self.route(state) == "park":
                state.update(await self.park(state))
            else:
                state.update(await self.finalize(state))
            return state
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
        visit = (await self.server.get(f"/internal/visits/{visit_id}"))["visit"]
        verdict = visit.get("verdict_json")
        if visit.get("investigation_state") != "needs_review" or not verdict:
            raise LookupError("nothing is waiting for a decision on this visit")

        async def go():
            return await self.finalize({"visit_id": visit_id, "verdict": verdict, "step": 100},
                                       {"decision": decision, "ts": time.time()})
        return await self.sched.submit("investigate_resume", INTERACTIVE, self.s.llm_model, go, visit_id=visit_id)
