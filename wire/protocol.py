"""Capture -> server wire protocol (v1).

Binary messages: [1 byte type][4 bytes big-endian header length][UTF-8 JSON header][payload].
Text messages are JSON: {"type": "hello"|"status"|"logs"|"track_started"|"track_updated"|
"track_ended", "data": {...}}. The first message on a connection must be `hello`.
"""

import base64
import json
import struct

import numpy as np

PROTOCOL_VERSION = 1

FRAME = 0
CROP = 1
SNAPSHOT = 2

TEXT_TYPES = {"hello", "status", "logs", "track_started", "track_updated", "track_ended"}


class ProtocolError(ValueError):
    pass


def _encode(msg_type, header, payload=b""):
    head = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return bytes([msg_type]) + struct.pack(">I", len(head)) + head + payload


def decode(data):
    """Returns (msg_type, header_dict, payload_bytes) for any binary message."""
    if len(data) < 5:
        raise ProtocolError("message too short")
    msg_type = data[0]
    (head_len,) = struct.unpack(">I", data[1:5])
    if 5 + head_len > len(data):
        raise ProtocolError("header length exceeds message")
    try:
        header = json.loads(data[5:5 + head_len].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ProtocolError(f"bad header: {e}") from e
    return msg_type, header, data[5 + head_len:]


def encode_frame(camera_id, run_id, seq, ts, jpeg):
    return _encode(FRAME, {"camera_id": camera_id, "run_id": run_id, "seq": seq, "ts": ts}, jpeg)


def encode_crop(camera_id, run_id, track_id, embedding, jpeg, person_id=None,
                suggested_person_id=None, suggested_similarity=None, is_night=False):
    emb = np.asarray(embedding, dtype=np.float32)
    header = {
        "camera_id": camera_id, "run_id": run_id, "track_id": track_id,
        "embedding": base64.b64encode(emb.tobytes()).decode("ascii"),
        "person_id": person_id, "suggested_person_id": suggested_person_id,
        "suggested_similarity": suggested_similarity, "is_night": bool(is_night),
    }
    return _encode(CROP, header, jpeg)


def decode_crop(header):
    """Header dict -> same dict with `embedding` as a float32 array."""
    out = dict(header)
    out["embedding"] = np.frombuffer(base64.b64decode(header["embedding"]), dtype=np.float32)
    return out


def encode_snapshot(camera_id, run_id, track_id, ts, kind, jpeg, bbox=None, objects=None,
                    is_night=False, trigger="start"):
    if kind not in ("frame", "crop"):
        raise ProtocolError("snapshot kind must be frame or crop")
    header = {
        "camera_id": camera_id, "run_id": run_id, "track_id": track_id, "ts": ts, "kind": kind,
        "bbox": bbox, "objects": objects or [], "is_night": bool(is_night), "trigger": trigger,
    }
    return _encode(SNAPSHOT, header, jpeg)


def encode_text(msg_type, data):
    if msg_type not in TEXT_TYPES:
        raise ProtocolError(f"unknown text message type {msg_type!r}")
    return json.dumps({"type": msg_type, "data": data})


def hello(run_id, camera_ids):
    return encode_text("hello", {"protocol_version": PROTOCOL_VERSION, "run_id": run_id,
                                 "camera_ids": list(camera_ids)})


def check_hello(payload):
    """Raises ProtocolError with a clear message if the capture is incompatible."""
    data = payload.get("data") or {}
    version = data.get("protocol_version")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(
            f"capture speaks protocol {version!r}, server expects {PROTOCOL_VERSION}; "
            "update both from the same checkout"
        )
    return data
