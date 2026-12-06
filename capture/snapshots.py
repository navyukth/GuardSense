"""Decides when a visit's person deserves a fresh snapshot for the VLM (5.3). Cheap checks only,
no ML: periodic timer, big move, posture change, large pixel change, new object next to them."""

import cv2
import numpy as np

SMALL = (24, 48)   # (w, h) for the pixel-change comparison


def _center(b):
    return ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)


def _aspect(b):
    return (b[2] - b[0]) / max(b[3] - b[1], 1)


def objects_near(person_bbox, objects, margin=0.5):
    """Names of context objects whose centre lies within the person's box grown by `margin`."""
    x1, y1, x2, y2 = person_bbox
    mw, mh = (x2 - x1) * margin, (y2 - y1) * margin
    names = []
    for name, det in objects:
        cx, cy = _center(det.bbox)
        if x1 - mw <= cx <= x2 + mw and y1 - mh <= cy <= y2 + mh and name not in names:
            names.append(name)
    return names


class _State:
    def __init__(self, now, bbox, patch, objs):
        self.last_ts, self.bbox, self.patch, self.objs = now, bbox, patch, set(objs)


class SnapshotPlanner:
    def __init__(self, redescribe_seconds=45.0, min_gap_seconds=15.0, move_fraction=0.25,
                 aspect_change=0.4, pixel_change=22.0):
        self.redescribe, self.min_gap = redescribe_seconds, min_gap_seconds
        self.move_fraction, self.aspect_change, self.pixel_change = move_fraction, aspect_change, pixel_change
        self.state = {}

    @staticmethod
    def _patch(image, bbox):
        x1, y1, x2, y2 = bbox
        crop = image[max(y1, 0):max(y2, 1), max(x1, 0):max(x2, 1)]
        if crop.size == 0:
            return None
        return cv2.resize(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), SMALL).astype(np.float32)

    def register(self, key, now, bbox, image, objs):
        """Call when the start snapshot is taken."""
        self.state[key] = _State(now, bbox, self._patch(image, bbox), objs)

    def check(self, key, now, bbox, image, frame_width, objs):
        """Returns 'periodic' | 'move' | 'posture' | 'change' | 'object' or None; registers the new baseline."""
        st = self.state.get(key)
        if st is None:
            return None
        since = now - st.last_ts
        if since < self.min_gap:
            return None

        trigger = None
        patch = self._patch(image, bbox)
        if abs(_center(bbox)[0] - _center(st.bbox)[0]) > self.move_fraction * frame_width:
            trigger = "move"
        elif abs(_aspect(bbox) - _aspect(st.bbox)) / max(_aspect(st.bbox), 1e-3) > self.aspect_change:
            trigger = "posture"
        elif set(objs) - st.objs:
            trigger = "object"
        elif patch is not None and st.patch is not None and float(np.abs(patch - st.patch).mean()) > self.pixel_change:
            trigger = "change"
        elif since >= self.redescribe:
            trigger = "periodic"

        if trigger:
            self.state[key] = _State(now, bbox, patch, objs)
        return trigger

    def forget(self, key):
        self.state.pop(key, None)
