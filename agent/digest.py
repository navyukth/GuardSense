"""Phase 11: the daily digest. Every number comes from SQL (`/internal/stats/day`); the model may only
rephrase them in a few sentences. A number check rejects any figure the model invented or changed and the
deterministic summary is used instead, so a digest can never state a wrong count."""

import datetime
import json
import logging
import re

from agent.scheduler import DIGEST
from agent.tools import tzinfo

logger = logging.getLogger("guardsense.digest")

SYSTEM = ("You write a short evening summary (3-5 sentences) of a home security system's day for its owner. "
          "Use ONLY the facts and numbers in the JSON; do not add, round or compute new numbers. "
          "Mention anything unusual: night visits, unknown people, cameras that were down, items awaiting review. "
          'Output JSON: {"summary": "..."}')
SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}
NUM = re.compile(r"\d+(?:\.\d+)?")


def _numbers(value, out):
    if isinstance(value, dict):
        for k, v in value.items():
            _numbers(k, out)
            _numbers(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _numbers(v, out)
    elif value is not None:
        for m in NUM.findall(str(value)):
            out.add(float(m))
    return out


def numbers_ok(text, stats):
    """True when every number in `text` appears in `stats` (compared as numbers, so '3' == 3.0)."""
    allowed = _numbers(stats, set())
    return all(float(m) in allowed for m in NUM.findall(text))


def plain_summary(stats):
    parts = [f"{stats['total_visits']} visit(s) on {stats['date']}: {stats['known_visits']} known, "
             f"{stats['unknown_visits']} unknown"]
    if stats["night_visits"]:
        parts[0] += f", {stats['night_visits']} at night"
    parts[0] += "."
    if stats["visits_per_camera"]:
        cam, n = next(iter(stats["visits_per_camera"].items()))
        parts.append(f"Busiest camera: {cam} ({n}).")
    if stats["awaiting_review"]:
        parts.append(f"{stats['awaiting_review']} visit(s) await your review.")
    for cam, minutes in stats["camera_downtime_minutes"].items():
        parts.append(f"{cam} was down for {minutes} minutes.")
    return " ".join(parts)


class DigestService:
    def __init__(self, settings, llm, scheduler, server):
        self.s, self.llm, self.sched, self.server = settings, llm, scheduler, server
        self.tz = tzinfo(settings.tz)
        self._done_for = None

    def today(self):
        return datetime.datetime.now(self.tz).strftime("%Y-%m-%d")

    def due(self):
        now = datetime.datetime.now(self.tz)
        hh, mm = (int(x) for x in self.s.digest_time.split(":"))
        return now.strftime("%Y-%m-%d") != self._done_for and (now.hour, now.minute) >= (hh, mm)

    async def maybe_run(self):
        if not self.due():
            return None
        date = self.today()
        existing = (await self.server.get("/internal/digests"))["digests"]
        if any(d["date"] == date for d in existing):
            self._done_for = date
            return None
        result = await self.run(date)
        self._done_for = date
        return result

    async def run(self, date):
        datetime.datetime.strptime(date, "%Y-%m-%d")

        async def job():
            stats = await self.server.get("/internal/stats/day", date=date)
            summary, model = plain_summary(stats), "deterministic"
            try:
                result = await self.llm.chat(
                    [{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(stats)}],
                    model=self.s.llm_model, schema=SCHEMA, temperature=0.2)
                text = (result.json().get("summary") or "").strip()
                if text and numbers_ok(text, stats):
                    summary, model = text, self.s.llm_model
                elif text:
                    logger.info("digest text rejected by the number check (%r); using the plain summary", text)
            except Exception as e:      # model down: the digest still gets written
                logger.info("digest LLM unavailable (%s); using the plain summary", e)
            await self.server.post("/internal/digests", {"date": date, "stats": stats, "summary": summary, "model": model})
            return {"date": date, "summary": summary, "model": model, "stats": stats}

        return await self.sched.submit("digest", DIGEST, self.s.llm_model, job, coalesce_key=f"digest:{date}")
