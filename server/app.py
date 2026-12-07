"""GuardSense server: serves the web UI and MJPEG live view, ingests the capture
node's websocket (frames, crops, snapshots, track events), builds visits,
runs rules and sends notifications. No decoding of video frames happens here.

Run with:  python -m server
"""

import asyncio
import collections
import datetime
import json
import logging
import os
import shutil
import time

import cv2
import numpy as np
from aiohttp import WSMsgType, web
from pydantic import ValidationError

from server import ai_store, identity_store, notifier as notifier_mod, rules, visits
from server.auth import Auth, client_ip, require_bearer
from server.config import Settings
from server.internal import AgentLink, internal_routes
from wire import protocol
from wire.zones import parse_zones

logger = logging.getLogger("guardsense.server")

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, "static")
TEMPLATE_DIR = os.path.join(HERE, "templates")
MAX_LOG_LINES = 500
TICK_SECONDS = 5

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def _read_template(name):
    with open(os.path.join(TEMPLATE_DIR, name), encoding="utf-8") as f:
        return f.read()


def _placeholder_jpeg(text="No live feed - capture disconnected"):
    image = np.zeros((480, 640, 3), dtype=np.uint8)
    cv2.putText(image, text, (40, 245), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (200, 200, 200), 2, cv2.LINE_AA)
    return cv2.imencode(".jpg", image)[1].tobytes()


class FrameStore:
    """Latest JPEG bytes per camera. Never decoded here (R3)."""

    def __init__(self):
        self.frames = {}  # camera_id -> (jpeg, received_at, capture_seq, change_counter)
        self._counter = 0

    def set(self, camera_id, jpeg, seq=0):
        now = time.time()
        self._counter += 1
        self.frames[camera_id] = (jpeg, now, seq, self._counter)

    def get(self, camera_id):
        return self.frames.get(camera_id)

    def age(self, camera_id):
        entry = self.frames.get(camera_id)
        return None if entry is None else time.time() - entry[1]


class AppState:
    def __init__(self, settings):
        self.settings = settings
        self.frames = FrameStore()
        self.capture_status = {}
        self.capture_connected = False
        self.logs = collections.deque(maxlen=MAX_LOG_LINES)
        self.builder = visits.VisitBuilder(settings.visit_merge_seconds, settings.visit_merge_similarity)
        self.builder_lock = asyncio.Lock()
        self.notifier = notifier_mod.Notifier(settings)
        self.stream_counts = collections.Counter()
        self.placeholder = _placeholder_jpeg()
        self.started_at = time.time()
        self.storage_cache = {"at": 0.0, "data": None}
        self.agent = (AgentLink(settings.agent_url, settings.internal_api_token)
                      if settings.agent_url and settings.internal_api_token else None)


STATE = web.AppKey("state", AppState)
TASKS = web.AppKey("tasks", list)


def state_of(request):
    return request.app[STATE]


async def _builder_call(state, fn, *args):
    # visit state is plain Python; serialise access, keep SQLite writes off the loop
    async with state.builder_lock:
        return await asyncio.to_thread(fn, *args)


async def handle_events(state, events):
    """Base alert on every new visit (unless the camera is muted), then rules."""
    if not events:
        return
    muted = await asyncio.to_thread(rules.muted_cameras)
    for kind, visit in events:
        if visit.get("static_suspect"):
            continue  # recorded, but a never-moving "person" raises no alert and runs no rules
        if (kind == "start" or visit.get("became_real")) and visit["camera_id"] not in muted:
            who = visit.get("label") or "Unknown person"
            await state.notifier.notify(
                "low" if visit.get("person_id") is not None else "medium",
                f"New visit on {visit['camera_id']}", f"{who} on {visit['camera_id']}", visit["id"])
        if kind in ("start", "update"):
            await run_rules(state, visit)
            await auto_investigate(state, visit)


async def auto_investigate(state, visit):
    """An unknown person at an odd hour, or a crowd, queues an investigation without needing a rule."""
    if not state.agent or visit.get("static_suspect"):
        return
    cfg = state.settings
    reasons = await asyncio.to_thread(ai_store.trigger_reasons, visit["id"], cfg.odd_hours, cfg.crowd_threshold)
    if reasons:
        await asyncio.to_thread(visits.update_visit, visit["id"], investigation_state="queued",
                                verdict_json={"trigger": reasons})


async def run_rules(state, visit):
    fired = await asyncio.to_thread(rules.evaluate, visit)
    for f in fired:
        for action in f.rule.actions:
            if action.type == "notify":
                await state.notifier.notify(
                    action.level, f"Rule: {f.rule.name}",
                    f"{visit.get('label') or 'Unknown person'} on {visit['camera_id']}", visit["id"])
            elif action.type == "investigate":
                await asyncio.to_thread(visits.update_visit, visit["id"], investigation_state="queued")


async def ws_ingest(request):
    state = state_of(request)
    require_bearer(request, state.settings.ingest_token, "ingest token")

    ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024, heartbeat=20)
    await ws.prepare(request)
    logger.info("capture connecting")
    greeted = False

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    payload = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if not greeted:
                    try:
                        if payload.get("type") != "hello":
                            raise protocol.ProtocolError("first message must be hello")
                        protocol.check_hello(payload)
                    except protocol.ProtocolError as e:
                        logger.error("rejecting capture: %s", e)
                        await ws.send_str(json.dumps({"type": "error", "data": {"message": str(e)}}))
                        await ws.close(code=1002, message=str(e)[:100].encode())
                        break
                    greeted = True
                    state.capture_connected = True
                    logger.info("capture connected (run %s)", payload["data"].get("run_id"))
                    continue
                await _on_text(state, payload)

            elif msg.type == WSMsgType.BINARY:
                if not greeted:
                    continue
                try:
                    await _on_binary(state, msg.data)
                except protocol.ProtocolError as e:
                    logger.warning("bad binary message: %s", e)
                except Exception:
                    # one bad crop/snapshot must not tear down the connection carrying live video
                    logger.exception("failed to handle binary message")

            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        state.capture_connected = False
        events = await _builder_call(state, state.builder.close_all, time.time())
        await handle_events(state, events)
        logger.info("capture disconnected")
    return ws


async def _on_binary(state, data):
    msg_type, header, payload = protocol.decode(data)

    if msg_type == protocol.FRAME:
        if header["camera_id"] in state.settings.camera_ids:
            state.frames.set(header["camera_id"], payload, header.get("seq", 0))

    elif msg_type == protocol.CROP:
        crop = protocol.decode_crop(header)
        await _builder_call(state, state.builder.crop_embedding,
                            crop["camera_id"], crop["run_id"], crop["track_id"], crop["embedding"])
        await asyncio.to_thread(
            identity_store.add_crop, crop["camera_id"], crop["run_id"], crop["track_id"], payload,
            crop["embedding"], crop["person_id"], crop["suggested_person_id"], crop["suggested_similarity"])

    elif msg_type == protocol.SNAPSHOT:
        visit_id = state.builder.visit_for_track(header["camera_id"], header["run_id"], header["track_id"])
        if visit_id:
            await asyncio.to_thread(
                visits.add_snapshot_part, visit_id, header["ts"], header["kind"], payload, header.get("bbox"),
                header.get("objects"), header.get("is_night", False), header.get("trigger", "start"))


async def _on_text(state, payload):
    kind, data = payload.get("type"), payload.get("data")
    if kind == "track_started":
        events = await _builder_call(state, state.builder.track_started, data)
    elif kind == "track_updated":
        events = await _builder_call(state, state.builder.track_updated, data)
    elif kind == "track_ended":
        events = await _builder_call(state, state.builder.track_ended, data)
    elif kind == "status":
        state.capture_status = data
        return
    elif kind == "logs":
        state.logs.extend(data)
        return
    else:
        return
    await handle_events(state, events)


def _part(jpeg):
    return b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"


async def stream(request):
    state = state_of(request)
    camera_id = request.match_info["camera_id"]
    if camera_id not in state.settings.camera_ids:
        raise web.HTTPNotFound()

    ip = client_ip(request, state.settings.trust_proxy)
    if state.stream_counts[ip] >= state.settings.max_streams_per_client:
        raise web.HTTPTooManyRequests(text="too many concurrent streams")
    state.stream_counts[ip] += 1

    resp = web.StreamResponse(headers={
        "Content-Type": "multipart/x-mixed-replace; boundary=frame",
        "Cache-Control": "no-store",
    })
    await resp.prepare(request)

    interval = 1.0 / max(state.settings.stream_max_fps, 0.1)
    last_counter, last_placeholder = None, 0.0
    try:
        while True:
            if request.transport is None or request.transport.is_closing():
                break
            entry = state.frames.get(camera_id)
            now = time.time()
            fresh = entry is not None and now - entry[1] <= state.settings.frame_stale_seconds
            if fresh:
                if entry[3] != last_counter:
                    last_counter = entry[3]
                    await resp.write(_part(entry[0]))
            elif now - last_placeholder >= 1.0:
                last_placeholder, last_counter = now, None
                await resp.write(_part(state.placeholder))
            await asyncio.sleep(interval)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        state.stream_counts[ip] -= 1
        if state.stream_counts[ip] <= 0:
            del state.stream_counts[ip]
    return resp


async def snapshot(request):
    state = state_of(request)
    entry = state.frames.get(request.match_info["camera_id"])
    if entry is None or time.time() - entry[1] > state.settings.frame_stale_seconds:
        raise web.HTTPNotFound(text="no live frame")
    return web.Response(body=entry[0], content_type="image/jpeg", headers={"Cache-Control": "no-store"})


def _page(template_name):
    html = _read_template(template_name)

    async def handler(request):
        return web.Response(text=html, content_type="text/html")
    return handler


async def api_cameras(request):
    return web.json_response({"camera_ids": state_of(request).settings.camera_ids})


async def api_logs(request):
    return web.json_response({"logs": list(state_of(request).logs)})


async def api_settings(request):
    s = state_of(request).settings
    from server import migrations
    conn = identity_store.connect()
    try:
        schema = migrations.current_version(conn)
    finally:
        conn.close()
    return web.json_response({
        "camera_ids": s.camera_ids, "models": s.model_names, "protocol_version": protocol.PROTOCOL_VERSION,
        "schema_version": schema, "reid_model_stored": await asyncio.to_thread(identity_store.get_reid_model_version),
        "notify_backends": s.notify_backends, "stream_max_fps": s.stream_max_fps,
    })


def _storage_info(state):
    now = time.time()
    cache = state.storage_cache
    if cache["data"] is not None and now - cache["at"] < 60:
        return cache["data"]

    crops_bytes = crops_count = 0
    try:
        with os.scandir(identity_store.CROPS_DIR) as it:
            for entry in it:
                if entry.is_file():
                    crops_bytes += entry.stat().st_size
                    crops_count += 1
    except OSError:
        pass
    try:
        db_bytes = os.path.getsize(identity_store.DB_PATH)
    except OSError:
        db_bytes = 0
    try:
        usage = shutil.disk_usage(os.path.dirname(os.path.abspath(identity_store.DB_PATH)))
        disk = {"disk_total": usage.total, "disk_used": usage.used, "disk_free": usage.free}
    except OSError:
        disk = {"disk_total": None, "disk_used": None, "disk_free": None}

    cache["data"] = {**disk, "crops_bytes": crops_bytes, "crops_count": crops_count, "db_bytes": db_bytes}
    cache["at"] = now
    return cache["data"]


def _capture_connected(state):
    return state.capture_connected


async def api_status(request):
    state = state_of(request)
    uptime = int(time.time() - state.started_at)
    hours, rem = divmod(uptime, 3600)
    minutes, seconds = divmod(rem, 60)
    return web.json_response({
        "device": state.capture_status.get("device", "unknown"),
        "camera_ids": state.settings.camera_ids,
        "uptime_human": f"{hours}h {minutes}m {seconds}s",
        "capture_node_connected": _capture_connected(state),
        "capture_loop_count": state.capture_status.get("loop_count"),
        "storage": await asyncio.to_thread(_storage_info, state),
    })


def _db_writable():
    conn = identity_store.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return True
    except Exception:
        return False
    finally:
        conn.close()


async def healthz(request):
    state = state_of(request)
    db_ok = await asyncio.to_thread(_db_writable)
    per_camera = state.capture_status.get("cameras", {})
    cameras = {}
    for cam in state.settings.camera_ids:
        age = state.frames.age(cam)
        cameras[cam] = {"frame_age_s": None if age is None else round(age, 2),
                        "fresh": age is not None and age <= state.settings.frame_stale_seconds,
                        "capture": per_camera.get(cam, {})}
    ok = db_ok
    return web.json_response(
        {"ok": ok, "db_writable": db_ok, "capture_connected": _capture_connected(state), "cameras": cameras},
        status=200 if ok else 503)


def _day_range(date_str):
    day = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    return day.timestamp(), (day + datetime.timedelta(days=1)).timestamp()


async def api_visits(request):
    q = request.query
    try:
        limit = max(1, min(int(q.get("limit", "100")), 2000))
        since = until = None
        if q.get("date"):
            since, until = _day_range(q["date"])
        person_id = int(q["person_id"]) if q.get("person_id") else None
    except ValueError:
        raise web.HTTPBadRequest(text="bad query")
    identity = q.get("identity", "any")
    if identity not in ("any", "known", "unknown"):
        raise web.HTTPBadRequest(text="bad identity")
    result = await asyncio.to_thread(
        visits.list_visits, since, until, q.get("camera") or None, person_id, identity, limit)
    return web.json_response({"visits": result})


async def api_visit(request):
    visit = await asyncio.to_thread(visits.get_visit, request.match_info["visit_id"])
    if visit is None:
        raise web.HTTPNotFound()
    return web.json_response({"visit": visit})


async def snapshot_image(request):
    name = request.match_info["name"]
    if os.path.basename(name) != name or name.startswith("."):
        raise web.HTTPBadRequest(text="invalid filename")
    path = os.path.join(visits.SNAPSHOT_DIR, name)
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def crop_image(request):
    filename = request.match_info["filename"]
    if os.path.basename(filename) != filename or filename.startswith("."):
        raise web.HTTPBadRequest(text="invalid filename")
    path = os.path.join(identity_store.CROPS_DIR, filename)
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def api_internal_people_embeddings(request):
    """Bearer-token authenticated (not cookie): polled by the capture node's live re-id matcher."""
    state = state_of(request)
    require_bearer(request, state.settings.ingest_token, "ingest token")

    # Embeddings from a different re-id model are not comparable.
    stored = await asyncio.to_thread(identity_store.get_reid_model_version)
    configured = identity_store.configured_reid_version()
    if stored != configured:
        return web.json_response(
            {"error": f"stored embeddings are from {stored!r}, configured model is {configured!r}; "
                      "run tools/reembed.py"}, status=409)

    people = await asyncio.to_thread(identity_store.list_person_embeddings)
    return web.json_response({"people": people})


async def api_people(request):
    return web.json_response({"people": await asyncio.to_thread(identity_store.list_persons)})


async def api_unassigned(request):
    return web.json_response({"groups": await asyncio.to_thread(identity_store.list_unassigned_groups)})


async def api_group_crops(request):
    crops = await asyncio.to_thread(identity_store.get_group_crops, request.match_info["session_key"])
    return web.json_response({"crops": crops})


async def api_person_crops(request):
    crops = await asyncio.to_thread(identity_store.get_person_crops, int(request.match_info["person_id"]))
    return web.json_response({"crops": crops})


async def _person_label(person_id):
    person = await asyncio.to_thread(identity_store.get_person, person_id)
    return f'"{person["name"] if person else "?"}" (id {person_id})'


async def audit(request, action, detail):
    """Records an admin-UI action: logged, shown on the Logs page, stored in audit_log."""
    state = state_of(request)
    remote = client_ip(request, state.settings.trust_proxy)
    now = time.time()
    logger.info("AUDIT %s: %s (from %s)", action, detail, remote)
    state.logs.append({"level": "AUDIT", "message": f"audit: {action} - {detail} (from {remote})",
                       "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))})
    try:
        await asyncio.to_thread(identity_store.add_audit, now, action, detail, remote)
    except Exception:
        logger.exception("audit_log write failed")


async def api_assign(request):
    body = await request.json()
    session_key = body["session_key"]
    exclude_crop_ids = body.get("exclude_crop_ids", [])
    person_id, name = body.get("person_id"), body.get("name")

    if person_id is None:
        if not name or not name.strip():
            raise web.HTTPBadRequest(text="name required for a new person")
        person_id = await asyncio.to_thread(identity_store.create_person, name.strip())
        target = f'new person "{name.strip()}" (id {person_id})'
    else:
        target = await _person_label(person_id)

    await asyncio.to_thread(identity_store.assign_group_to_person, session_key, person_id, exclude_crop_ids)
    await audit(request, "assign",
                f"sighting {session_key} -> {target}, {len(exclude_crop_ids)} crop(s) excluded/deleted")
    return web.json_response({"person_id": person_id})


async def api_merge(request):
    body = await request.json()
    from_id, into_id = int(body["from_id"]), int(body["into_id"])
    exclude_crop_ids = body.get("exclude_crop_ids", [])
    from_label, into_label = await _person_label(from_id), await _person_label(into_id)
    await asyncio.to_thread(identity_store.merge_persons, from_id, into_id, exclude_crop_ids)
    await audit(request, "merge",
                f"{from_label} merged into {into_label}, {len(exclude_crop_ids)} crop(s) excluded/deleted")
    return web.json_response({"person_id": into_id})


async def api_delete_group(request):
    session_key = request.match_info["session_key"]
    await asyncio.to_thread(identity_store.delete_group, session_key)
    await audit(request, "delete_sighting", f"unlabeled sighting {session_key}")
    return web.json_response({"ok": True})


async def api_bulk_delete_groups(request):
    session_keys = (await request.json()).get("session_keys", [])
    deleted = await asyncio.to_thread(identity_store.delete_groups, session_keys)
    await audit(request, "bulk_delete_sightings",
                f"{len(session_keys)} unlabeled sighting(s), {deleted} crop(s) deleted")
    return web.json_response({"ok": True, "deleted_crops": deleted})


async def api_delete_person(request):
    person_id = int(request.match_info["person_id"])
    label = await _person_label(person_id)
    deleted = await asyncio.to_thread(identity_store.delete_person, person_id)
    await audit(request, "delete_person", f"{label} and {deleted} crop(s)")
    return web.json_response({"ok": True})


async def api_move_crops(request):
    body = await request.json()
    crop_ids = body["crop_ids"]
    new_name = (body.get("new_person_name") or "").strip()
    if new_name:
        to_person_id = await asyncio.to_thread(identity_store.create_person, new_name)
        target = f'new person "{new_name}" (id {to_person_id})'
    else:
        to_person_id = int(body["to_person_id"])
        target = await _person_label(to_person_id)
    await asyncio.to_thread(identity_store.move_crops, crop_ids, to_person_id)
    await audit(request, "move_crops", f"{len(crop_ids)} crop(s) -> {target}")
    return web.json_response({"ok": True, "person_id": to_person_id})


async def api_bulk_delete_crops(request):
    crop_ids = (await request.json()).get("crop_ids", [])
    deleted = await asyncio.to_thread(identity_store.delete_crops_bulk, crop_ids)
    await audit(request, "delete_crops", f"{deleted} crop(s)")
    return web.json_response({"ok": True, "deleted": deleted})


async def api_delete_crop(request):
    crop_id = int(request.match_info["crop_id"])
    await asyncio.to_thread(identity_store.delete_crop, crop_id)
    await audit(request, "delete_crop", f"crop {crop_id}")
    return web.json_response({"ok": True})


async def api_audit(request):
    return web.json_response({"audit": await asyncio.to_thread(identity_store.list_audit, 200)})


def _rule_error(e):
    if isinstance(e, ValidationError):
        msg = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors())
    else:
        msg = str(e)
    return web.json_response({"error": msg}, status=400)


async def _read_rule(request):
    try:
        return rules.parse_rule(await request.json()), None
    except (ValidationError, ValueError) as e:
        return None, _rule_error(e)


async def api_rules(request):
    items = await asyncio.to_thread(rules.list_rules)
    for item in items:
        item["description"] = rules.describe_rule(rules.Rule.model_validate(item["rule"]))
    return web.json_response({"rules": items})


async def api_rule_preview(request):
    rule, err = await _read_rule(request)
    return err or web.json_response({"ok": True, "description": rules.describe_rule(rule)})


async def api_rule_create(request):
    rule, err = await _read_rule(request)
    if err:
        return err
    rule_id = await asyncio.to_thread(rules.add_rule, rule, request.query.get("source_text"))
    await audit(request, "rule_create", f"rule {rule_id}: {rule.name}")
    return web.json_response({"id": rule_id, "description": rules.describe_rule(rule)})


async def api_rule_update(request):
    rule, err = await _read_rule(request)
    if err:
        return err
    rule_id = int(request.match_info["rule_id"])
    if not await asyncio.to_thread(rules.update_rule, rule_id, rule):
        raise web.HTTPNotFound()
    await audit(request, "rule_update", f"rule {rule_id}: {rule.name}")
    return web.json_response({"id": rule_id, "description": rules.describe_rule(rule)})


async def api_rule_delete(request):
    rule_id = int(request.match_info["rule_id"])
    if not await asyncio.to_thread(rules.delete_rule, rule_id):
        raise web.HTTPNotFound()
    await audit(request, "rule_delete", f"rule {rule_id}")
    return web.json_response({"ok": True})


async def api_muted_get(request):
    return web.json_response({"muted": sorted(await asyncio.to_thread(rules.muted_cameras))})


async def api_muted_set(request):
    body = await request.json()
    camera_id = body.get("camera_id")
    if camera_id not in state_of(request).settings.camera_ids:
        raise web.HTTPBadRequest(text="unknown camera")
    await asyncio.to_thread(rules.set_muted, camera_id, bool(body.get("muted")))
    await audit(request, "mute_camera", f"{camera_id} muted={bool(body.get('muted'))}")
    return web.json_response({"ok": True})


async def api_zones_get(request):
    path = state_of(request).settings.zones_path
    try:
        with open(path, encoding="utf-8") as f:
            zones = json.load(f)
    except (OSError, ValueError):
        zones = {}
    return web.json_response({"zones": zones, "cameras": state_of(request).settings.camera_ids})


async def api_zones_set(request):
    """D1: replaces the whole zones file; capture re-reads it by itself when it changes."""
    body = await request.json()
    settings = state_of(request).settings
    try:
        zones = body["zones"]
        parse_zones(zones)
        unknown = set(zones) - set(settings.camera_ids)
        if unknown:
            raise ValueError(f"unknown camera(s): {', '.join(sorted(unknown))}")
    except (KeyError, ValueError, TypeError, IndexError) as e:
        raise web.HTTPBadRequest(text=f"invalid zones: {e}")
    os.makedirs(os.path.dirname(settings.zones_path) or ".", exist_ok=True)
    tmp = settings.zones_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(zones, f, indent=2)
    os.replace(tmp, settings.zones_path)
    await audit(request, "zones_update", f"{len(zones)} camera(s)")
    return web.json_response({"ok": True})


def _normalised_bbox(snap):
    image = cv2.imread(snap["frame_path"])
    if image is None:
        return None
    h, w = image.shape[:2]
    x1, y1, x2, y2 = snap["bbox"]
    return [round(x1 / w, 4), round(y1 / h, 4), round(x2 / w, 4), round(y2 / h, 4)]


async def api_not_person(request):
    """D4: 'this is not a person' on a visit. The box is remembered; three marks in one place
    produce an exclude-zone suggestion (never applied automatically)."""
    body = await request.json()
    visit = await asyncio.to_thread(visits.get_visit, str(body.get("visit_id", "")))
    if visit is None:
        raise web.HTTPNotFound()
    snap = next((x for x in visit["snapshots"] if x.get("bbox") and x.get("frame_path")), None)
    if snap:
        bbox = await asyncio.to_thread(_normalised_bbox, snap)
        if bbox:
            await asyncio.to_thread(ai_store.mark_not_person, visit["camera_id"], bbox)
    await asyncio.to_thread(visits.update_visit, visit["id"], static_suspect=1, reviewed_by_user="not_person")
    await audit(request, "not_person", visit["id"])
    return web.json_response({"ok": True, "suggestions": await asyncio.to_thread(ai_store.zone_suggestions)})


async def api_zone_suggestions(request):
    return web.json_response({"suggestions": await asyncio.to_thread(ai_store.zone_suggestions)})


async def api_ai_status(request):
    """Is the agent (and Ollama behind it) up? The UI shows an 'AI offline' banner when not."""
    link = state_of(request).agent
    if link is None:
        return web.json_response({"online": False, "reason": "agent not configured"})
    status, data = await link.call("GET", "/status", timeout=5)
    if status != 200:
        return web.json_response({"online": False, "reason": "agent not reachable"})
    return web.json_response({"online": bool(data.get("ollama", {}).get("reachable")), **data})


async def _proxy(request, path, body=None, timeout=None):
    """Browser -> server -> agent. The agent being down is a normal, reported state (HTTP 503)."""
    link = state_of(request).agent
    if link is None:
        return web.json_response({"error": "AI features are offline", "offline": True}, status=503)
    status, data = await link.call("POST", path, json=body, timeout=timeout)
    return web.json_response(data, status=status)


async def _json_body(request):
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="expected a JSON body")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return body


async def api_ai_ask(request):
    body = await _json_body(request)
    await audit(request, "ai_ask", str(body.get("question", ""))[:200])
    return await _proxy(request, "/ask", {"question": body.get("question"),
                                                  "history": body.get("history") if isinstance(body.get("history"), list) else []})


async def api_ai_rule_draft(request):
    return await _proxy(request, "/rules/draft", {"text": (await _json_body(request)).get("text")})


async def api_ai_health(request):
    return await _proxy(request, "/health/ask", {"question": (await _json_body(request)).get("question")})


async def api_review_list(request):
    return web.json_response({"visits": await asyncio.to_thread(ai_store.review_queue)})


async def api_review_detail(request):
    visit_id = request.match_info["visit_id"]
    visit = await asyncio.to_thread(visits.get_visit, visit_id)
    if visit is None:
        raise web.HTTPNotFound()
    return web.json_response({"visit": visit, "steps": await asyncio.to_thread(ai_store.list_steps, visit_id)})


async def api_review_resolve(request):
    """The human decision resumes the paused investigation (it lives in the agent's checkpoint)."""
    body = await _json_body(request)
    if body.get("decision") not in ("expected", "suspicious", "dismiss"):
        raise web.HTTPBadRequest(text="decision must be expected, suspicious or dismiss")
    await audit(request, "review", f"{request.match_info['visit_id']} -> {body['decision']}")
    return await _proxy(request, f"/investigate/{request.match_info['visit_id']}/resume", {"decision": body["decision"]})


async def api_digests(request):
    return web.json_response({"digests": await asyncio.to_thread(ai_store.list_digests)})


async def api_digest_run(request):
    body = await _json_body(request) if request.can_read_body else {}
    return await _proxy(request, "/digest/run", {"date": body.get("date")})


async def api_notifications(request):
    try:
        limit = max(1, min(int(request.query.get("limit", "50")), 500))
    except ValueError:
        raise web.HTTPBadRequest(text="bad limit")
    return web.json_response({"notifications": await asyncio.to_thread(notifier_mod.list_notifications, limit)})


async def notifications_stream(request):
    notifier = state_of(request).notifier
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    queue = notifier.subscribe()
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=15)
                await resp.write(f"data: {json.dumps(item)}\n\n".encode())
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        notifier.unsubscribe(queue)
    return resp


async def tick_loop(state):
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            events = await _builder_call(state, state.builder.tick, time.time())
            await handle_events(state, events)
        except Exception:
            logger.exception("visit tick failed")


async def retention_loop(state):
    s = state.settings
    await asyncio.sleep(30)
    while True:
        try:
            result = await asyncio.to_thread(
                identity_store.run_retention, s.unassigned_retention_hours * 3600, s.person_max_crops,
                s.person_min_similarity, s.visit_retention_days, s.snapshot_retention_days)
            logger.info("retention pass done: %s", result)
        except Exception:
            logger.exception("retention pass failed")
        await asyncio.sleep(s.retention_interval_seconds)


async def _start_background(app):
    state = app[STATE]
    app[TASKS] = [asyncio.create_task(tick_loop(state)), asyncio.create_task(retention_loop(state))]


async def _stop_background(app):
    for task in app.get(TASKS, []):
        task.cancel()


@web.middleware
async def security_headers(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as e:
        response = e
    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if isinstance(response, web.HTTPException):
        raise response
    return response


def create_app(settings, background=True):
    state = AppState(settings)
    auth = Auth(settings, _read_template("login.html"), exempt_paths=("/ws/ingest", "/api/internal/people-embeddings"))

    app = web.Application(middlewares=[security_headers, auth.middleware], client_max_size=16 * 1024 * 1024)
    app[STATE] = state

    app.router.add_get("/", _page("index.html"))
    app.router.add_get("/login", auth.login_page)
    app.router.add_post("/login", auth.login_submit)
    app.router.add_get("/logout", auth.logout)
    for path, template in (("/visits", "visits.html"), ("/people", "people.html"), ("/rules", "rules.html"),
                           ("/logs", "logs.html"), ("/settings", "settings.html"),
                           ("/zones", "zones.html"), ("/ask", "ask.html"), ("/review", "review.html"),
                           ("/digests", "digests.html"), ("/health", "health.html")):
        app.router.add_get(path, _page(template))
    app.router.add_static("/static/", STATIC_DIR)

    app.router.add_get("/healthz", healthz)
    app.router.add_get("/stream/{camera_id}.mjpg", stream)
    app.router.add_get("/snapshot/{camera_id}.jpg", snapshot)
    app.router.add_get("/crop-image/{filename}", crop_image)
    app.router.add_get("/snapshot-image/{name}", snapshot_image)

    app.router.add_get("/api/cameras", api_cameras)
    app.router.add_get("/api/logs", api_logs)
    app.router.add_get("/api/settings", api_settings)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/audit", api_audit)
    app.router.add_get("/api/visits", api_visits)
    app.router.add_get("/api/visits/{visit_id}", api_visit)
    app.router.add_get("/api/internal/people-embeddings", api_internal_people_embeddings)

    app.router.add_get("/api/people", api_people)
    app.router.add_get("/api/people/unassigned", api_unassigned)
    app.router.add_get("/api/people/group/{session_key}/crops", api_group_crops)
    app.router.add_get("/api/people/{person_id}/crops", api_person_crops)
    app.router.add_post("/api/people/assign", api_assign)
    app.router.add_post("/api/people/merge", api_merge)
    app.router.add_delete("/api/people/group/{session_key}", api_delete_group)
    app.router.add_post("/api/people/unassigned/bulk-delete", api_bulk_delete_groups)
    app.router.add_delete("/api/people/{person_id}", api_delete_person)
    app.router.add_post("/api/crops/move", api_move_crops)
    app.router.add_post("/api/crops/bulk-delete", api_bulk_delete_crops)
    app.router.add_delete("/api/crops/{crop_id}", api_delete_crop)

    app.router.add_get("/api/rules", api_rules)
    app.router.add_post("/api/rules/preview", api_rule_preview)
    app.router.add_post("/api/rules", api_rule_create)
    app.router.add_put("/api/rules/{rule_id}", api_rule_update)
    app.router.add_delete("/api/rules/{rule_id}", api_rule_delete)
    app.router.add_get("/api/muted-cameras", api_muted_get)
    app.router.add_post("/api/muted-cameras", api_muted_set)
    app.router.add_get("/api/ai/status", api_ai_status)
    app.router.add_post("/api/ai/ask", api_ai_ask)
    app.router.add_post("/api/ai/rule-draft", api_ai_rule_draft)
    app.router.add_post("/api/ai/health", api_ai_health)
    app.router.add_get("/api/review", api_review_list)
    app.router.add_get("/api/review/{visit_id}", api_review_detail)
    app.router.add_post("/api/review/{visit_id}/resolve", api_review_resolve)
    app.router.add_get("/api/digests", api_digests)
    app.router.add_post("/api/digests/run", api_digest_run)
    app.router.add_get("/api/zones", api_zones_get)
    app.router.add_put("/api/zones", api_zones_set)
    app.router.add_post("/api/not-person", api_not_person)
    app.router.add_get("/api/zones/suggestions", api_zone_suggestions)
    app.router.add_get("/api/notifications", api_notifications)
    app.router.add_get("/api/notifications/stream", notifications_stream)

    app.add_routes(internal_routes)
    app.router.add_get("/ws/ingest", ws_ingest)

    if background:
        app.on_startup.append(_start_background)
        app.on_cleanup.append(_stop_background)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s: %(message)s")
    settings = Settings.from_env()
    settings.validate()
    identity_store.init_db()
    web.run_app(create_app(settings), host=settings.host, port=settings.port, print=None)
