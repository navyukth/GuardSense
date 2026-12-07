"""Token-protected /internal API: the only way the agent reaches server data (it never opens
SQLite). Bound to the same port as the UI but authenticated with INTERNAL_API_TOKEN."""

import asyncio
import json as jsonlib
import os
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from pydantic import ValidationError

from server import ai_store, rules, visits
from server import identity_store as store
from server.auth import require_bearer


def _state(request):
    from server.app import STATE
    return request.app[STATE]


def _tok(request):
    require_bearer(request, _state(request).settings.internal_api_token, "internal token")


def _f(request, name):
    v = request.query.get(name)
    return float(v) if v not in (None, "") else None


def _routes():
    routes = web.RouteTableDef()

    def api(method, path):
        def deco(fn):
            async def handler(request):
                _tok(request)
                return await fn(request)
            getattr(routes, method)(path)(handler)
            return fn
        return deco

    @api("get", "/internal/cameras")
    async def cameras(request):
        return web.json_response({"camera_ids": _state(request).settings.camera_ids})

    @api("get", "/internal/work")
    async def work(request):
        return web.json_response(await asyncio.to_thread(ai_store.work))

    @api("get", "/internal/live")
    async def live_now(request):
        """Who is in view right now: visits with a track currently being seen (not just recently ended)."""
        state, now = _state(request), time.time()
        camera = request.query.get("camera") or None
        out = []
        for v in list(state.builder.live.values()):
            if not v.live_tracks or v.static_suspect or (camera and v.camera_id != camera):
                continue
            out.append({"id": v.id, "camera_id": v.camera_id, "label": v.label, "start_ts": v.start_ts,
                        "seconds_present": round(max(0.0, now - v.start_ts)),
                        "last_seen_seconds_ago": round(max(0.0, now - v.last_seen))})
        return web.json_response({"present": out, "cameras": state.settings.camera_ids})

    @api("get", "/internal/visits")
    async def list_visits(request):
        q = request.query
        out = await asyncio.to_thread(
            ai_store.query_events, _f(request, "start"), _f(request, "end"), q.get("camera") or None,
            q.get("person") or None, q.get("identity", "any"), q.get("category") or None, int(q.get("limit", "20")),
            _f(request, "min_stood_seconds"))
        return web.json_response({"events": out})

    @api("get", "/internal/visits/{visit_id}")
    async def get_visit(request):
        vid = request.match_info["visit_id"]
        v = await asyncio.to_thread(visits.get_visit, vid)
        if v is None:
            raise web.HTTPNotFound()
        v["descriptions"] = await asyncio.to_thread(ai_store.list_descriptions, vid)
        return web.json_response({"visit": v})

    @api("patch", "/internal/visits/{visit_id}")
    async def patch_visit(request):
        body = await request.json()
        allowed = {"category", "activity", "description", "vlm_json", "vlm_model", "severity",
                   "investigation_state", "verdict_json", "summary", "reviewed_by_user"}
        bad = set(body) - allowed
        if bad:
            raise web.HTTPBadRequest(text=f"cannot set {sorted(bad)}")
        await asyncio.to_thread(visits.update_visit, request.match_info["visit_id"], **body)
        if "category" in body:  # a category arriving is a rule trigger
            from server.app import run_rules
            visit = await asyncio.to_thread(visits.get_visit, request.match_info["visit_id"])
            await run_rules(_state(request), visit)
        return web.json_response({"ok": True})

    @api("get", "/internal/visits/{visit_id}/image/{snapshot_id}/{kind}")
    async def image(request):
        v = await asyncio.to_thread(visits.get_visit, request.match_info["visit_id"])
        if v is None:
            raise web.HTTPNotFound()
        snap = next((s for s in v["snapshots"] if str(s["id"]) == request.match_info["snapshot_id"]), None)
        path = snap and (snap["frame_path"] if request.match_info["kind"] == "frame" else snap["crop_path"])
        if not path:
            raise web.HTTPNotFound()
        return web.FileResponse(os.path.join(visits.SNAPSHOT_DIR, os.path.basename(path)))

    @api("post", "/internal/visits/{visit_id}/descriptions")
    async def add_description(request):
        b = await request.json()
        did = await asyncio.to_thread(ai_store.add_description, request.match_info["visit_id"],
                                      b.get("snapshot_id"), b["model"], b["vlm"], b.get("latency_ms"))
        return web.json_response({"id": did})

    @api("get", "/internal/visits/{visit_id}/timeline")
    async def timeline(request):
        t = await asyncio.to_thread(ai_store.visit_timeline, request.match_info["visit_id"])
        if t is None:
            raise web.HTTPNotFound()
        return web.json_response(t)

    @api("get", "/internal/visits/{visit_id}/near")
    async def near(request):
        out = await asyncio.to_thread(ai_store.tracks_near, request.match_info["visit_id"],
                                      _f(request, "window") or 300)
        return web.json_response({"visits": out})

    @api("get", "/internal/visits/{visit_id}/compare")
    async def compare(request):
        return web.json_response({"people": await asyncio.to_thread(
            ai_store.compare_to_known, request.match_info["visit_id"])})

    @api("get", "/internal/visits/{visit_id}/similar")
    async def similar(request):
        return web.json_response({"visits": await asyncio.to_thread(
            ai_store.similar_visits, request.match_info["visit_id"], _f(request, "days") or 30)})

    @api("get", "/internal/visits/{visit_id}/crowd")
    async def crowd(request):
        out = await asyncio.to_thread(ai_store.crowd, request.match_info["visit_id"])
        if out is None:
            raise web.HTTPNotFound()
        return web.json_response(out)

    @api("get", "/internal/visits/{visit_id}/context")
    async def context(request):
        cfg = _state(request).settings
        out = await asyncio.to_thread(ai_store.investigation_context, request.match_info["visit_id"],
                                      cfg.odd_hours, cfg.delivery_hours)
        return web.json_response(out)

    @api("post", "/internal/vectors")
    async def put_vector(request):
        b = await request.json()
        await asyncio.to_thread(ai_store.put_vector, b["visit_id"], b["model"], b["text"], b["vector"])
        return web.json_response({"ok": True})

    @api("post", "/internal/vectors/search")
    async def search(request):
        b = await request.json()
        return web.json_response({"results": await asyncio.to_thread(
            ai_store.search_vectors, b["vector"], int(b.get("k", 5)), b.get("start"), b.get("end"), b.get("model"))})

    @api("get", "/internal/stats/count")
    async def count(request):
        try:
            out = await asyncio.to_thread(ai_store.count_events, _f(request, "start"), _f(request, "end"),
                                          request.query.get("group_by", "camera"))
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        return web.json_response(out)

    @api("get", "/internal/stats/day")
    async def day(request):
        from server.app import _storage_info
        date = request.query["date"]
        stats = await asyncio.to_thread(ai_store.day_stats, date, await asyncio.to_thread(
            _storage_info, _state(request)))
        return web.json_response(stats)

    @api("get", "/internal/people")
    async def people(request):
        return web.json_response({"people": await asyncio.to_thread(ai_store.people_with_counts)})

    @api("get", "/internal/people/visits")
    async def person_visits(request):
        out = await asyncio.to_thread(ai_store.person_visits, request.query["name"], _f(request, "start"),
                                      _f(request, "end"))
        return web.json_response({"visits": out})

    @api("post", "/internal/steps")
    async def add_step(request):
        b = await request.json()
        await asyncio.to_thread(ai_store.add_step, b["visit_id"], b["step"], b["node"], b.get("tool"),
                                b.get("input"), b.get("output"))
        return web.json_response({"ok": True})

    @api("post", "/internal/jobs")
    async def jobs(request):
        await asyncio.to_thread(ai_store.record_job, await request.json())
        return web.json_response({"ok": True})

    @api("get", "/internal/digests")
    async def list_digests(request):
        return web.json_response({"digests": await asyncio.to_thread(ai_store.list_digests)})

    @api("post", "/internal/digests")
    async def save_digest(request):
        b = await request.json()
        await asyncio.to_thread(ai_store.save_digest, b["date"], b["stats"], b["summary"], b["model"])
        return web.json_response({"ok": True})

    @api("post", "/internal/notify")
    async def notify(request):
        b = await request.json()
        out = await _state(request).notifier.notify(b.get("level", "medium"), b["title"], b["body"], b.get("visit_id"))
        return web.json_response(out)

    @api("post", "/internal/rules/validate")
    async def validate_rule(request):
        """Parses a rule drafted by the LLM and reports names that don't exist, so the UI can ask."""
        data = await request.json()
        try:
            rule = rules.parse_rule(data)
        except (ValidationError, ValueError) as e:
            msg = "; ".join(f"{'.'.join(str(p) for p in er['loc'])}: {er['msg']}" for er in e.errors()) \
                if isinstance(e, ValidationError) else str(e)
            return web.json_response({"ok": False, "error": msg}, status=400)
        cams = _state(request).settings.camera_ids
        people = {p["name"].lower() for p in await asyncio.to_thread(ai_store.people_with_counts)}
        unknown_cameras = [c for c in rule.cameras if c != "*" and c not in cams]
        unknown_people = [n for n in (rule.identity.names or []) if n.lower() not in people]
        return web.json_response({
            "ok": not (unknown_cameras or unknown_people), "rule": rule.model_dump(),
            "description": rules.describe_rule(rule),
            "unknown_cameras": unknown_cameras, "unknown_people": unknown_people,
            "valid_cameras": cams, "valid_people": sorted(p["name"] for p in await asyncio.to_thread(
                ai_store.people_with_counts))})

    @api("get", "/internal/review")
    async def review(request):
        return web.json_response({"visits": await asyncio.to_thread(ai_store.review_queue)})

    @api("get", "/internal/health/status")
    async def health_status(request):
        from server.app import _storage_info
        state = _state(request)
        cams = {}
        for cam in state.settings.camera_ids:
            age = state.frames.age(cam)
            cams[cam] = {"frame_age_s": None if age is None else round(age, 1),
                         "fresh": age is not None and age <= state.settings.frame_stale_seconds,
                         **state.capture_status.get("cameras", {}).get(cam, {})}
        return web.json_response({
            "cameras": cams, "capture_connected": state.capture_connected,
            "capture": {k: v for k, v in state.capture_status.items() if k != "cameras"},
            "server": {"uptime_s": int(time.time() - state.started_at), "streams": sum(state.stream_counts.values())},
            "disk": await asyncio.to_thread(_storage_info, state)})

    @api("get", "/internal/health/logs")
    async def logs(request):
        state = _state(request)
        minutes = _f(request, "minutes") or 30
        level, contains = (request.query.get("level") or "").upper(), (request.query.get("contains") or "").lower()
        cutoff = time.time() - minutes * 60
        out = []
        for e in list(state.logs):
            try:
                ts = time.mktime(time.strptime(e["timestamp"], "%Y-%m-%d %H:%M:%S"))
            except (KeyError, ValueError):
                ts = cutoff
            if ts >= cutoff and (not level or e["level"] == level) and (not contains or contains in e["message"].lower()):
                out.append(e)
        return web.json_response({"logs": out[-80:]})

    @api("get", "/internal/health/db")
    async def db_stats(request):
        def counts():
            conn = store.connect()
            try:
                return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                        for t in ("visits", "crops", "persons", "notifications", "llm_jobs")}
            finally:
                conn.close()
        return web.json_response({"rows": await asyncio.to_thread(counts),
                                  "db_bytes": os.path.getsize(store.DB_PATH)})

    @api("get", "/internal/jobs")
    async def job_list(request):
        return web.json_response({"jobs": await asyncio.to_thread(ai_store.list_jobs)})

    return routes


internal_routes = _routes()


class AgentLink:
    """Server -> agent HTTP calls (proxies for the UI). The agent being down is a normal state."""

    def __init__(self, base_url, token, timeout=130):
        self.base_url, self.token, self.timeout = base_url.rstrip("/"), token, timeout

    async def call(self, method, path, json=None, timeout=None):
        try:
            async with ClientSession(timeout=ClientTimeout(total=timeout or self.timeout)) as s:
                async with s.request(method, self.base_url + path, json=json,
                                     headers={"Authorization": f"Bearer {self.token}"}) as r:
                    text = await r.text()
                    try:
                        data = jsonlib.loads(text)
                    except ValueError:
                        data = {"error": text[:300]}
                    return r.status, data
        except (ClientError, asyncio.TimeoutError, OSError):
            return 503, {"error": "AI features are offline", "offline": True}
