"""Phase 7 (simple default): turn a visit snapshot into one short plain sentence such as
"A person in a blue shirt has come to the front door carrying a bag". The model comparison /
richer schema come later (needs your labelled frames); this stage is deliberately small.

Runs off the real-time path: alerts never wait for it. Descriptions are stored on the server (via
/internal), mirrored to visits.description, and embedded for the Ask search."""

import asyncio
import logging
import re
import time

import cv2
import numpy as np

from agent.scheduler import VLM

logger = logging.getLogger("guardsense.vlm")

SYSTEM = ("You describe security-camera snapshots for a home owner. Answer with JSON only. "
          "Never guess who someone is; say 'a person'. Do not invent details you cannot see.")

PROMPT = ("A person was detected on camera '{camera}'{night}. In ONE short sentence, say that a person has "
          "come and what they are doing or carrying (for example: 'A person in a blue shirt has come to the "
          "gate carrying a bag'). {objects}")

SCHEMA = {"type": "object",
          "properties": {"description": {"type": "string"}, "person_visible": {"type": "boolean"}},
          "required": ["description", "person_visible"]}


SUMMARY_PROMPT = ("{who} was seen on the {camera} camera. Facts measured by the tracker (trust these exactly): "
                  "{facts}\nLook at the {n} snapshot(s) from the visit. Write ONE short plain sentence saying what the "
                  "person did, using the tracker facts for how long and which way, and the pictures only for what "
                  "they are carrying or doing (for example looking at a phone). If you cannot see it, leave it out. "
                  "Start with '{who}'. Do not invent numbers or details.")

SUMMARY_SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}


def numbers_consistent(text, facts):
    """Every number the model writes must already appear in the facts (it must not invent durations)."""
    allowed = set(re.findall(r"\d+", facts))
    return all(n in allowed for n in re.findall(r"\d+", text))


def prepare_image(jpeg, max_side=768, night=False):
    """Downscale to max_side (small images are faster and the 2B model gains nothing from more);
    at night apply CLAHE so IR frames keep some contrast."""
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("snapshot is not a decodable image")
    h, w = img.shape[:2]
    scale = max_side / max(h, w)
    if scale < 1:
        img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    if night:
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        lab[:, :, 0] = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(lab[:, :, 0])
        img = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()


class DescriptionService:
    """Polls the server's work list, rate-limits, and schedules VLM jobs."""

    def __init__(self, settings, llm, scheduler, server, clock=time.time):
        self.s, self.llm, self.sched, self.server, self.clock = settings, llm, scheduler, server, clock
        self.recent = []            # timestamps of recent VLM runs (per-minute cap)
        self.in_flight = set()      # visit ids with a job running or queued
        self.described = {}         # visit id -> (count, last_ts) for runs this process did
        self.summarised = set()
        self._tasks = set()


    def _minute_budget(self, now):
        self.recent = [t for t in self.recent if now - t < 60]
        return self.s.vlm_max_per_minute - len(self.recent)

    def _due(self, v, now):
        if v["latest_snapshot_id"] is None:
            return False
        count, last = v["n_desc"], v["last_desc_ts"] or 0
        if count >= self.s.vlm_max_per_visit:
            return False
        if count == 0:
            return True
        # later snapshots (planner triggers: movement, new object...) are described too, but not too often
        return v["latest_snapshot_ts"] > last and now - last >= max(self.s.vlm_min_gap_seconds, 0)


    async def poll_once(self):
        work = await self.server.get("/internal/work")
        now = self.clock()
        submitted = 0
        for v in work["describe"]:
            if v["id"] in self.in_flight or not self._due(v, now) or self._minute_budget(now) <= 0:
                continue
            self.in_flight.add(v["id"])
            self.recent.append(now)
            fut = self.sched.submit("vlm", VLM, self.s.vlm_model, lambda v=v: self.describe(v),
                                    visit_id=v["id"], coalesce_key=f"vlm:{v['id']}")
            fut.add_done_callback(lambda f, vid=v["id"]: self._finished(vid, f))
            submitted += 1
        for v in work["summarize"]:
            if v["id"] not in self.summarised:
                self.summarised.add(v["id"])
                task = asyncio.create_task(self._summarise_safe(v["id"]))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        return submitted

    async def _summarise_safe(self, visit_id):
        try:
            await self.summarise(visit_id)
        except Exception as e:
            logger.warning("summary for %s failed: %s", visit_id, e)

    def _finished(self, visit_id, fut):
        self.in_flight.discard(visit_id)
        if not fut.cancelled() and fut.exception():
            logger.warning("describing %s failed: %s", visit_id, fut.exception())


    async def describe(self, v):
        visit = (await self.server.get(f"/internal/visits/{v['id']}"))["visit"]
        snaps = [s for s in visit["snapshots"] if s.get("frame_path") or s.get("crop_path")]
        if not snaps:
            return None
        snap = snaps[-1]
        kind = "crop" if snap.get("crop_path") else "frame"
        jpeg = prepare_image(await self.server.image(v["id"], snap["id"], kind),
                             self.s.vlm_max_image_side, night=bool(visit.get("is_night")))
        objects = [o if isinstance(o, str) else o[0] for o in (snap.get("objects") or [])]
        prompt = PROMPT.format(
            camera=visit["camera_id"], night=" at night (infrared, little colour)" if visit.get("is_night") else "",
            objects=f"Nearby objects seen: {', '.join(sorted(set(objects)))}." if objects else "")
        result = await self.llm.chat(
            [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            model=self.s.vlm_model, schema=SCHEMA, images=[jpeg], think=False, temperature=0.2, max_tokens=120)
        data = result.json()
        text = (data.get("description") or "").strip()
        if not text:
            return None
        if not data.get("person_visible", True):
            data["description"] = text = f"{text} (no person clearly visible)"
        await self.server.post(f"/internal/visits/{v['id']}/descriptions", {
            "snapshot_id": snap["id"], "model": self.s.vlm_model, "vlm": data, "latency_ms": result.latency_ms})
        await self.server.patch(f"/internal/visits/{v['id']}", {
            "description": text, "vlm_model": self.s.vlm_model, "vlm_json": data})
        await self._embed(v["id"], text)
        return text

    async def _embed(self, visit_id, text):
        try:
            vec = (await self.llm.embed([text]))[0]
            await self.server.post("/internal/vectors", {
                "visit_id": visit_id, "model": self.s.embed_model, "text": text, "vector": vec})
        except Exception as e:   # search is optional; descriptions still stand
            logger.info("embedding skipped for %s: %s", visit_id, e)

    async def summarise(self, visit_id):
        """End-of-visit summary: movement facts (computed by code) + up to 3 snapshots -> one sentence.
        The model only adds what it can see (carrying, phone...); anything numeric must come from the facts."""
        visit = (await self.server.get(f"/internal/visits/{visit_id}"))["visit"]
        facts = (visit.get("activity") or "").strip()
        descriptions = visit.get("descriptions") or []
        if not facts and not descriptions:
            return
        who = visit.get("label") or "An unknown person"
        camera = visit["camera_id"].replace("_", " ")
        fallback = f"{who} at the {camera}: " + (facts or descriptions[-1]["vlm"].get("description", ""))
        text = None
        try:
            text = await self.sched.submit(
                "vlm-summary", VLM, self.s.vlm_model, lambda: self._model_summary(visit, who, camera, facts),
                visit_id=visit_id, coalesce_key=f"sum:{visit_id}")
        except Exception as e:
            logger.info("model summary skipped for %s: %s", visit_id, e)
        await self.server.patch(f"/internal/visits/{visit_id}", {"summary": text or fallback})

    async def _model_summary(self, visit, who, camera, facts):
        snaps = [s for s in visit.get("snapshots", []) if s.get("frame_path") or s.get("crop_path")]
        if len(snaps) > 3:
            snaps = [snaps[0], snaps[len(snaps) // 2], snaps[-1]]
        images = []
        for snap in snaps:
            kind = "frame" if snap.get("frame_path") else "crop"
            try:
                images.append(prepare_image(await self.server.image(visit["id"], snap["id"], kind), 512,
                                            night=bool(visit.get("is_night"))))
            except Exception as e:      # one unreadable snapshot should not lose the summary
                logger.info("snapshot skipped: %s", e)
        prompt = SUMMARY_PROMPT.format(who=who, camera=camera, facts=facts or "(no movement data)",
                                       n=len(images))
        result = await self.llm.chat(
            [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            model=self.s.vlm_model, schema=SUMMARY_SCHEMA, images=images or None, think=False,
            temperature=0.2, max_tokens=140)
        text = (result.json().get("summary") or "").strip()
        return text if text and numbers_consistent(text, f"{facts} {who} {camera}") else None
