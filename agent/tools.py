"""Read-only tools the agent's models can call. Every one goes through the server's /internal API
(the agent never opens SQLite) and returns small JSON so it fits the fixed context window."""

import datetime
import zoneinfo

from agent.loop import tool_spec


def tzinfo(name):
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return datetime.datetime.now().astimezone().tzinfo


def parse_time(value, tz):
    """'2026-12-05', '2026-12-05 22:30' or '2026-12-05T22:30' (local time) -> epoch seconds, or None."""
    if value in (None, ""):
        return None
    text = str(value).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(text, fmt).replace(tzinfo=tz).timestamp()
        except ValueError:
            continue
    raise ValueError(f"bad time {value!r}: use 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' in local time")


def parse_range(start, end, tz):
    """Range for queries. A date-only `end` means the END of that day, and an end at or before the start
    (small models often pass the same date twice) is widened to a full day."""
    s, e = parse_time(start, tz), parse_time(end, tz)
    if e is not None and len(str(end).strip()) <= 10:
        e += 86400
    if s is not None and e is not None and e <= s:
        e = s + 86400
    return s, e


def fmt_ts(ts, tz):
    return datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M") if ts else None


def now_line(settings):
    tz = tzinfo(settings.tz)
    now = datetime.datetime.now(tz)
    return f"Current local time: {now.strftime('%A %Y-%m-%d %H:%M')} ({settings.tz}). Night is 22:00-06:00."


def _humanise(visit, tz):
    out = dict(visit)
    if "start_ts" in out:
        out["start"] = fmt_ts(out.pop("start_ts"), tz)
    out["who"] = out.pop("label", None) or "unknown person"
    return {k: v for k, v in out.items() if v not in (None, "", [])}


class AskTools:
    """The six tools used by Ask. `seen` collects visit ids so answers can cite them."""

    def __init__(self, server, settings, llm):
        self.server, self.s, self.llm = server, settings, llm
        self.tz = tzinfo(settings.tz)
        self.seen = []
        self.cameras = []

    def _note(self, ids):
        for i in ids:
            if i not in self.seen:
                self.seen.append(i)

    def _camera(self, camera):
        """'side gate' -> 'side_gate' (the model often writes names the way people say them)."""
        if not camera:
            return None
        key = str(camera).lower().strip().replace(" ", "_").replace("-", "_")
        return next((c for c in self.cameras if c.lower() == key), camera)

    async def who_is_here_now(self, camera=None):
        """Live presence: people in view of a camera at this moment (not history)."""
        data = await self.server.get("/internal/live", camera=self._camera(camera))
        self._note(p["id"] for p in data["present"])
        people = [{"id": p["id"], "camera": p["camera_id"], "who": p.get("label") or "unknown person",
                   "here_for_seconds": p["seconds_present"], "last_seen_seconds_ago": p["last_seen_seconds_ago"]}
                  for p in data["present"]]
        out = {"someone_is_there_now": bool(people), "people_now": people}
        if not people:
            last = (await self.server.get("/internal/visits", camera=self._camera(camera), limit=1))["events"]
            self._note(e["id"] for e in last)
            out["last_recorded_visit"] = ({k: v for k, v in _humanise(last[0], self.tz).items() if k in ("camera_id", "start", "who")}
                                          if last else "none recorded")
        return out

    async def query_events(self, start=None, end=None, camera=None, person=None, identity="any", limit=10,
                           min_stood_seconds=None):
        s, e = parse_range(start, end, self.tz)
        data = await self.server.get("/internal/visits", start=s, end=e, camera=self._camera(camera), person=person,
                                     identity=identity, limit=limit, min_stood_seconds=min_stood_seconds)
        events = data["events"]
        self._note(e["id"] for e in events)
        return {"count": len(events), "events": [{"id": e["id"], **_humanise({k: v for k, v in e.items() if k != "id"}, self.tz)}
                                                 for e in events]}

    async def count_events(self, start=None, end=None, group_by="camera"):
        s, e = parse_range(start, end, self.tz)
        return await self.server.get("/internal/stats/count", start=s, end=e, group_by=group_by)

    async def list_people(self):
        return await self.server.get("/internal/people")

    async def person_visits(self, name, start=None, end=None):
        s, e = parse_range(start, end, self.tz)
        data = await self.server.get("/internal/people/visits", name=name, start=s, end=e)
        self._note(v["id"] for v in data["visits"])
        return {"count": len(data["visits"]), "visits": [{"id": v["id"], **_humanise({k: x for k, x in v.items() if k != "id"}, self.tz)}
                                                         for v in data["visits"]]}

    async def get_event(self, visit_id):
        v = (await self.server.get(f"/internal/visits/{visit_id}"))["visit"]
        self._note([visit_id])
        return {"id": v["id"], "camera": v["camera_id"], "start": fmt_ts(v["start_ts"], self.tz),
                "duration_s": round(v["duration_s"] or 0), "who": v["label"] or "unknown person",
                "night": v["is_night"], "description": v.get("description"), "summary": v.get("summary"),
                "category": v.get("category"), "severity": v.get("severity"),
                "verdict": v.get("verdict_json"), "descriptions": [d["vlm"].get("description") for d in v.get("descriptions", [])]}

    async def search_event_descriptions(self, query, k=5, start=None, end=None):
        vec = (await self.llm.embed([query]))[0]
        s, e = parse_range(start, end, self.tz)
        data = await self.server.post("/internal/vectors/search", {"vector": vec, "k": min(int(k), 10), "start": s, "end": e})
        results = data["results"]
        self._note(r["visit_id"] for r in results)
        return {"results": [{**r, "start": fmt_ts(r.get("start_ts"), self.tz)} for r in results]}

    def callables(self):
        return {n: getattr(self, n) for n in ("who_is_here_now", "query_events", "count_events", "list_people", "person_visits",
                                              "get_event", "search_event_descriptions")}

    @staticmethod
    def specs():
        t, e = {"type": "string"}, {"type": "string", "description": "local time 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM'"}
        return [
            tool_spec("who_is_here_now", "Is anyone in view RIGHT NOW (live)? Use for 'is anyone at/in ...', 'currently', 'now'. "
                      "Optional camera.", {"camera": t}),
            tool_spec("query_events", "List recent visits (people seen) with filters. Newest first.",
                      {"start": e, "end": e, "camera": t, "person": t, "limit": {"type": "integer"},
                       "identity": {"type": "string", "enum": ["any", "known", "unknown"]},
                       "min_stood_seconds": {"type": "number", "description": "only visits where someone stood still at least this long (loitering)"}}),
            tool_spec("count_events", "Count visits grouped by camera, person, hour or category.",
                      {"start": e, "end": e, "group_by": {"type": "string", "enum": ["camera", "person", "hour", "category"]}}),
            tool_spec("list_people", "Names of known people and how many photos each has."),
            tool_spec("person_visits", "Visits of one known person by name.", {"name": t, "start": e, "end": e}, ["name"]),
            tool_spec("get_event", "Full details of one visit by id.", {"visit_id": t}, ["visit_id"]),
            tool_spec("search_event_descriptions", "Search visits by what they looked like (meaning, not exact words).",
                      {"query": t, "k": {"type": "integer"}, "start": e, "end": e}, ["query"]),
        ]
