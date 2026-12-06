"""Capture node: owns every camera, runs ONE batched YOLO pass per loop, tracks each
camera separately, periodically embeds tracks with OSNet (live re-id), and streams
frames, crops, snapshots and track events to the server over a websocket.

Run with:  python -m capture
"""

import asyncio
import collections
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field

import cv2
import numpy as np
import websockets
from dotenv import load_dotenv

from camera.CameraManager import CameraManager
from capture.identity_matcher import IdentityMatcher
from capture.snapshots import SnapshotPlanner, objects_near
from capture.tracks import TrackLifecycle
from wire.zones import ZoneFilter
from DataClass.types import Frame
from detection.yolo_detector import YOLODetector
from embedding.osnet_embedder import OSNetEmbedder
from tracking.bytetrack_adapter import ByteTrackAdapter
from wire import protocol

load_dotenv()
# ultralytics must never phone home or fetch weights/fonts at runtime
os.environ.setdefault("YOLO_OFFLINE", "1")

logger = logging.getLogger("guardsense.capture")


def is_night_frame(image, tolerance=6.0):
    """IR night mode delivers a grayscale picture: all three channels (nearly) equal."""
    if image is None or image.ndim != 3 or image.shape[2] != 3:
        return False
    small = image[::8, ::8].astype(np.int16)
    spread = np.abs(small[..., 0] - small[..., 1]).mean() + np.abs(small[..., 1] - small[..., 2]).mean()
    return bool(spread < tolerance)


class _RingBufferLogHandler(logging.Handler):
    """Queues recent log records (thread-safe) for the main loop to ship to the server's Logs page."""

    def __init__(self, maxlen=500):
        super().__init__()
        self.pending = collections.deque(maxlen=maxlen)
        # NOT self.lock: logging.Handler uses that name internally and it is not reentrant
        self.buffer_lock = threading.Lock()

    def emit(self, record):
        entry = {
            "level": record.levelname,
            "message": self.format(record),
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created)),
        }
        with self.buffer_lock:
            self.pending.append(entry)

    def drain(self):
        with self.buffer_lock:
            entries = list(self.pending)
            self.pending.clear()
        return entries


_log_buffer_handler = _RingBufferLogHandler()
_log_buffer_handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))


def _env_float(name, default):
    return float(os.environ.get(name, default))


def _env_bool(name, default="false"):
    return os.environ.get(name, default).lower() in ("1", "true", "yes")


class Config:
    """Read at construction so tests can build a node with their own environment."""

    def __init__(self):
        e = os.environ
        server = e.get("SERVER_URL", "http://127.0.0.1:8080").rstrip("/")
        self.http_url = server
        self.ws_url = server.replace("https://", "wss://").replace("http://", "ws://") + "/ws/ingest"
        self.ingest_token = e["INGEST_TOKEN"]
        self.camera_ids = [c.strip() for c in e.get(
            "CAMERA_IDS", "front_door,front_gate,side_gate,top").split(",") if c.strip()]
        self.device = e.get("INFERENCE_DEVICE", "cpu")
        self.reid_device = e.get("REID_DEVICE", self.device)
        self.yolo_model = e.get("YOLO_MODEL", "models/yolov8n.pt")
        self.yolo_imgsz = int(e.get("YOLO_IMGSZ", "640"))
        self.yolo_confidence = _env_float("YOLO_CONFIDENCE", "0.5")
        self.reid_model_name = e.get("REID_MODEL_NAME", "osnet_ain_x1_0")
        self.reid_model_path = e.get("REID_MODEL_PATH", "")
        self.match_threshold = _env_float("REID_MATCH_THRESHOLD", "0.6")
        # Stricter bar for letting a crop feed a person's embedding; placeholder until calibrated.
        self.enroll_threshold = _env_float("REID_ENROLL_THRESHOLD", "0.75")
        self.reid_refresh = _env_float("REID_REFRESH_INTERVAL", "15")
        self.max_fps = _env_float("CAPTURE_MAX_FPS", "8")
        self.min_track_frames = int(e.get("MIN_TRACK_FRAMES", "5"))
        self.min_track_seconds = _env_float("MIN_TRACK_SECONDS", "1.5")
        self.crop_min_height = int(e.get("CROP_MIN_HEIGHT", "60"))
        self.crop_min_width = int(e.get("CROP_MIN_WIDTH", "25"))
        self.crops_per_track = int(e.get("CROPS_PER_TRACK", "8"))
        self.crops_per_track_matched = int(e.get("CROPS_PER_TRACK_MATCHED", "4"))
        self.crop_min_interval = _env_float("CROP_MIN_INTERVAL", "10.0")
        self.night_enroll = _env_bool("REID_NIGHT_ENROLL")
        self.redescribe_seconds = _env_float("VLM_REDESCRIBE_SECONDS", "45")
        self.min_gap_seconds = _env_float("VLM_MIN_GAP_SECONDS", "15")
        ctx = e.get("YOLO_CONTEXT_CLASSES", "")
        self.context_classes = tuple(c.strip() for c in ctx.split(",") if c.strip()) or None
        self.yolo_half = _env_bool("YOLO_HALF", "true")
        self.zones_path = e.get("ZONES_PATH", "config/zones.json")
        self.static_suppress_seconds = _env_float("STATIC_SUPPRESS_SECONDS", "120")
        self.match_threshold_night = _env_float("REID_MATCH_THRESHOLD_NIGHT", "0.55")
        self.enroll_threshold_night = _env_float("REID_ENROLL_THRESHOLD_NIGHT", "0.85")


EMBEDDING_INTERVAL = 5       # embed every Nth loop
STATUS_INTERVAL = 5.0
LOG_FLUSH_INTERVAL = 2.0
JPEG_QUALITY = 80
TRACK_STATE_TTL = 3600
RECONNECT_DELAY = 3.0
SNAPSHOT_PADDING = 0.4       # context around the person so tools, ladders, parcels are visible

BOX_COLOR = (0, 200, 0)
BOX_THICKNESS = 2


@dataclass
class ProcessResult:
    annotated: dict = field(default_factory=dict)       # camera_id -> annotated BGR image
    embedding_results: list = field(default_factory=list)
    events: list = field(default_factory=list)          # (type, message) text events for the server
    snapshots: list = field(default_factory=list)       # encoded SNAPSHOT binary messages
    crops: list = field(default_factory=list)           # encoded CROP binary messages
    frames: list = field(default_factory=list)          # encoded FRAME binary messages


def padded_crop(image, bbox, padding=SNAPSHOT_PADDING):
    x1, y1, x2, y2 = bbox
    pw, ph = int((x2 - x1) * padding), int((y2 - y1) * padding)
    h, w = image.shape[:2]
    return image[max(y1 - ph, 0):min(y2 + ph, h), max(x1 - pw, 0):min(x2 + pw, w)]


class CaptureNode:

    def __init__(self, config=None):
        self.config = config or Config()
        cfg = self.config
        self.run_id = uuid.uuid4().hex[:8]
        self.camera_manager = CameraManager()
        self.camera_ids = []

        for camera_id in cfg.camera_ids:
            url = os.environ.get(f"RTSP_{camera_id.upper()}")
            if not url:
                continue
            try:
                self.camera_manager.add_cam(camera_id, url)
                self.camera_ids.append(camera_id)
                logger.info("Connected camera '%s'", camera_id)
            except Exception as e:
                logger.error("Failed to connect camera '%s': %s", camera_id, e)

        if not self.camera_ids:
            raise RuntimeError("No cameras connected - check CAMERA_IDS and the RTSP_<CAMERA_ID> variables")

        logger.info("Loading YOLODetector (%s, imgsz=%s, model=%s)", cfg.device, cfg.yolo_imgsz, cfg.yolo_model)
        self.detector = YOLODetector(
            model_name=cfg.yolo_model, confidence=cfg.yolo_confidence, device=cfg.device, imgsz=cfg.yolo_imgsz,
            half=cfg.yolo_half, **({"context_classes": cfg.context_classes} if cfg.context_classes else {}))

        logger.info("Loading OSNetEmbedder (%s, %s)", cfg.reid_model_name, cfg.reid_device)
        self.embedder = OSNetEmbedder(
            model_name=cfg.reid_model_name, model_path=cfg.reid_model_path, device=cfg.reid_device)

        self.trackers = {cid: ByteTrackAdapter() for cid in self.camera_ids}
        self.lifecycles = {
            cid: TrackLifecycle(cid, self.run_id, cfg.min_track_frames, cfg.min_track_seconds,
                                cfg.static_suppress_seconds)
            for cid in self.camera_ids}
        self.zones = ZoneFilter(cfg.zones_path)
        self.matcher = IdentityMatcher(
            cfg.http_url, cfg.ingest_token, threshold=cfg.match_threshold,
            enroll_threshold=cfg.enroll_threshold, refresh_interval=cfg.reid_refresh,
            night_threshold=cfg.match_threshold_night, night_enroll_threshold=cfg.enroll_threshold_night)

        self.snapshot_planner = SnapshotPlanner(cfg.redescribe_seconds, cfg.min_gap_seconds)
        self.track_decision = {}  # (camera_id, track_id) -> MatchDecision
        self.crop_sent = {}       # (camera_id, track_id) -> (crops_sent, last_sent_at)
        self.last_seq = {cid: 0 for cid in self.camera_ids}
        self.loop_count = 0
        self.started_at = time.time()
        self._fps_window = collections.deque(maxlen=50)


    def grab_frames(self):
        """Only cameras with a frame newer than the last one processed: feeding the
        same frame twice would corrupt ByteTrack's motion model."""
        frames = []
        for camera_id in self.camera_ids:
            img, seq = self.camera_manager.get_frame_with_seq(camera_id)
            if img is None or seq == self.last_seq[camera_id]:
                continue
            self.last_seq[camera_id] = seq
            frames.append(Frame(camera_id=camera_id, timestamp=time.time(), frame=img))
        return frames


    def process(self, frames):
        now = time.time()
        result = ProcessResult()

        detection_results = self.detector.detect_batch(frames)
        for dr in detection_results:
            h, w = dr.frame.frame.shape[:2]
            dr.detections = self.zones.filter(dr.frame.camera_id, dr.detections, w, h)
        tracking_results = [self.trackers[dr.frame.camera_id].update(dr) for dr in detection_results]

        night = {tr.frame.camera_id: is_night_frame(tr.frame.frame) for tr in tracking_results}

        if self.loop_count % EMBEDDING_INTERVAL == 0:
            non_empty = [tr for tr in tracking_results if tr.tracks]
            if non_empty:
                result.embedding_results = self.embedder.extract_batch(non_empty)
                self._match_identities(result.embedding_results, night)

        for tracking_result in tracking_results:
            camera_id = tracking_result.frame.camera_id
            raw = tracking_result.frame.frame
            lifecycle = self.lifecycles[camera_id]

            events, started = lifecycle.update(
                now, [t.track_id for t in tracking_result.tracks],
                lambda tid, c=camera_id: self._identity(c, tid), night[camera_id],
                lambda tid, c=camera_id: (c, tid) in self.track_decision,
                boxes={t.track_id: t.detection.bbox for t in tracking_result.tracks},
                frame_size=(raw.shape[1], raw.shape[0]))
            result.events.extend(events)

            by_id = {t.track_id: t for t in tracking_result.tracks}
            objects = next((dr.objects for dr in detection_results if dr.frame.camera_id == camera_id), [])
            for track_id in by_id:
                if lifecycle.is_confirmed(track_id):
                    result.snapshots.extend(self._maybe_snapshot(
                        camera_id, raw, by_id[track_id], now, night[camera_id], objects, track_id in started))

            image = raw.copy()
            self._draw_annotations(image, camera_id, tracking_result)
            result.annotated[camera_id] = image

        seq_by_camera = dict(self.last_seq)
        for camera_id, image in result.annotated.items():
            ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
            if ok:
                result.frames.append(protocol.encode_frame(
                    camera_id, self.run_id, seq_by_camera[camera_id], now, buf.tobytes()))

        for embedding_result in result.embedding_results:
            camera_id = embedding_result.frame.camera_id
            for embedding in embedding_result.embeddings:
                if self.lifecycles[camera_id].is_held(embedding.track_id):
                    continue  # possibly a static object: keep it out of the People page
                message = self._crop_message(camera_id, embedding, now, night.get(camera_id, False))
                if message:
                    result.crops.append(message)

        self._fps_window.append(now)
        return result

    def _identity(self, camera_id, track_id):
        decision = self.track_decision.get((camera_id, track_id))
        if decision is None or decision.person_id is None:
            return None
        return (decision.person_id, decision.name, decision.similarity)

    def _match_identities(self, embedding_results, night=None):
        night = night or {}
        for embedding_result in embedding_results:
            camera_id = embedding_result.frame.camera_id
            for embedding in embedding_result.embeddings:
                self.track_decision[(camera_id, embedding.track_id)] = self.matcher.decide(
                    embedding.vector, night.get(camera_id, False))

    def _maybe_snapshot(self, camera_id, raw, track, now, is_night, objects, is_start):
        """A snapshot at visit start, then whenever the planner sees a reason (timer or change)."""
        key = (camera_id, track.track_id)
        near = objects_near(track.detection.bbox, objects)
        if is_start:
            trigger = "start"
            self.snapshot_planner.register(key, now, track.detection.bbox, raw, near)
        else:
            trigger = self.snapshot_planner.check(key, now, track.detection.bbox, raw, raw.shape[1], near)
        if not trigger:
            return []
        return self._snapshot_messages(camera_id, raw, track, now, is_night, trigger, near)

    def _snapshot_messages(self, camera_id, raw, track, ts, is_night, trigger="start", objects=()):
        bbox = list(track.detection.bbox)
        out = []
        for kind, image in (("frame", raw), ("crop", padded_crop(raw, track.detection.bbox))):
            if image.size == 0:
                continue
            ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
            if ok:
                out.append(protocol.encode_snapshot(
                    camera_id, self.run_id, track.track_id, ts, kind, buf.tobytes(), bbox=bbox,
                    objects=list(objects), is_night=is_night, trigger=trigger))
        return out

    def _draw_annotations(self, image, camera_id, tracking_result):
        for track in tracking_result.tracks:
            x1, y1, x2, y2 = track.detection.bbox
            identity = self._identity(camera_id, track.track_id)
            label = f"{identity[1]} {track.detection.confidence:.2f}" if identity else \
                f"#{track.track_id} {track.detection.confidence:.2f}"
            cv2.rectangle(image, (x1, y1), (x2, y2), BOX_COLOR, BOX_THICKNESS)
            cv2.putText(image, label, (x1, max(y1 - 8, 0)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, BOX_COLOR, 1, cv2.LINE_AA)

    def _should_send_crop(self, camera_id, embedding, now):
        """Limits what gets *stored* (embedding still runs for every track): too-small crops,
        a per-track cap (lower once recognised), and a minimum gap between crops of one track."""
        cfg = self.config
        height, width = embedding.crop.shape[:2]
        if height < cfg.crop_min_height or width < cfg.crop_min_width:
            return False

        key = (camera_id, embedding.track_id)
        decision = self.track_decision.get(key)
        matched = decision is not None and decision.person_id is not None
        cap = cfg.crops_per_track_matched if matched else cfg.crops_per_track
        sent, last = self.crop_sent.get(key, (0, 0.0))
        if sent >= cap or now - last < cfg.crop_min_interval:
            return False
        self.crop_sent[key] = (sent + 1, now)
        return True

    def _crop_message(self, camera_id, embedding, now, is_night):
        if not self._should_send_crop(camera_id, embedding, now):
            return None
        ok, buf = cv2.imencode(".jpg", embedding.crop, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        if not ok:
            return None
        decision = self.track_decision.get((camera_id, embedding.track_id))
        enroll = bool(decision and decision.enroll) and (not is_night or self.config.night_enroll)
        return protocol.encode_crop(
            camera_id, self.run_id, embedding.track_id, embedding.vector, buf.tobytes(),
            person_id=decision.person_id if enroll else None,
            suggested_person_id=decision.suggested_person_id if decision else None,
            suggested_similarity=float(decision.similarity) if decision and decision.suggested_person_id else None,
            is_night=is_night)

    def prune_track_state(self, now):
        """Drops bookkeeping for tracks that are gone (the ID counter only ever climbs)."""
        live = {(cid, tid) for cid, lc in self.lifecycles.items() for tid in lc.tracks}
        for table in (self.track_decision, self.crop_sent, self.snapshot_planner.state):
            for key in [k for k in table if k not in live]:
                del table[key]

    def status_payload(self):
        window = self._fps_window
        fps = (len(window) - 1) / (window[-1] - window[0]) if len(window) > 1 and window[-1] > window[0] else 0.0
        return {
            "device": self.config.device, "camera_ids": self.camera_ids, "loop_count": self.loop_count,
            "run_id": self.run_id, "fps": round(fps, 2), "cameras": self.camera_manager.status(),
        }


    async def run(self):
        while True:
            try:
                await self._run_connected()
            except (websockets.exceptions.ConnectionClosed, OSError) as e:
                logger.warning("Server connection lost (%s), reconnecting in %ss...", e, RECONNECT_DELAY)
                await asyncio.sleep(RECONNECT_DELAY)

    async def _run_connected(self):
        cfg = self.config
        logger.info("Connecting to server at %s...", cfg.ws_url)
        headers = {"Authorization": f"Bearer {cfg.ingest_token}"}

        async with websockets.connect(cfg.ws_url, additional_headers=headers, max_size=8 * 1024 * 1024) as ws:
            await ws.send(protocol.hello(self.run_id, self.camera_ids))
            reader = asyncio.create_task(self._read_server_messages(ws))
            logger.info("Connected to server (run %s).", self.run_id)
            last_status_at = last_log_at = last_prune_at = 0.0
            min_period = 1.0 / max(cfg.max_fps, 0.1)

            try:
                while True:
                    loop_start = time.time()
                    await asyncio.to_thread(self.matcher.refresh_if_due)

                    frames = self.grab_frames()
                    if frames:
                        result = await asyncio.to_thread(self.process, frames)
                        for message in (*result.frames, *result.crops, *result.snapshots):
                            await ws.send(message)
                        for kind, data in result.events:
                            await ws.send(protocol.encode_text(kind, data))
                        self.loop_count += 1

                    now = time.time()
                    if now - last_status_at >= STATUS_INTERVAL:
                        await ws.send(protocol.encode_text("status", self.status_payload()))
                        last_status_at = now
                    if now - last_log_at >= LOG_FLUSH_INTERVAL:
                        new_logs = _log_buffer_handler.drain()
                        if new_logs:
                            await ws.send(protocol.encode_text("logs", new_logs))
                        last_log_at = now
                    if now - last_prune_at >= 600:
                        self.prune_track_state(now)
                        last_prune_at = now

                    await asyncio.sleep(max(0.0, min_period - (time.time() - loop_start)))
            finally:
                reader.cancel()

    @staticmethod
    async def _read_server_messages(ws):
        async for message in ws:
            try:
                payload = json.loads(message)
            except (TypeError, json.JSONDecodeError):
                continue
            if payload.get("type") == "error":
                logger.error("Server rejected this capture: %s", payload["data"].get("message"))

    def stop(self):
        self.camera_manager.stop()


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s: %(message)s")
    logging.getLogger("guardsense").addHandler(_log_buffer_handler)
    node = CaptureNode()
    try:
        await node.run()
    finally:
        node.stop()


def run():
    asyncio.run(main())


if __name__ == "__main__":
    run()
