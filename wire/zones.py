"""D1: per-camera include/exclude zones. Polygons use normalised (0..1) image coordinates, so they
survive a change of stream resolution. A detection counts by its feet (bottom-centre of the box):
inside any exclude zone -> dropped; if the camera has include zones it must be inside one of them.
The file is re-read when it changes, so editing zones on the /zones page needs no restart."""

import json
import logging
import os

logger = logging.getLogger(__name__)


def point_in_polygon(x, y, polygon):
    inside = False
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def parse_zones(data):
    """{camera: {"include": [[[x,y],...]], "exclude": [...]}} -> same, validated; raises ValueError."""
    if not isinstance(data, dict):
        raise ValueError("zones must be an object keyed by camera id")
    out = {}
    for camera, spec in data.items():
        if not isinstance(spec, dict) or set(spec) - {"include", "exclude"}:
            raise ValueError(f"{camera}: expected only 'include' and 'exclude'")
        entry = {}
        for kind in ("include", "exclude"):
            polygons = []
            for polygon in spec.get(kind, []):
                if len(polygon) < 3:
                    raise ValueError(f"{camera}.{kind}: a polygon needs at least 3 points")
                points = []
                for point in polygon:
                    x, y = float(point[0]), float(point[1])
                    if not (0 <= x <= 1 and 0 <= y <= 1):
                        raise ValueError(f"{camera}.{kind}: points must be between 0 and 1")
                    points.append((x, y))
                polygons.append(points)
            entry[kind] = polygons
        out[camera] = entry
    return out


class ZoneFilter:
    def __init__(self, path):
        self.path = path
        self._mtime = None
        self.zones = {}

    def _reload(self):
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            self.zones, self._mtime = {}, None
            return
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            with open(self.path, encoding="utf-8") as f:
                self.zones = parse_zones(json.load(f))
        except (ValueError, OSError, TypeError) as e:
            logger.error("ignoring %s: %s", self.path, e)
            self.zones = {}

    def allows(self, camera_id, bbox, width, height):
        self._reload()
        spec = self.zones.get(camera_id)
        if not spec:
            return True
        x1, _, x2, y2 = bbox
        fx, fy = ((x1 + x2) / 2) / width, y2 / height
        if any(point_in_polygon(fx, fy, p) for p in spec["exclude"]):
            return False
        if spec["include"]:
            return any(point_in_polygon(fx, fy, p) for p in spec["include"])
        return True

    def filter(self, camera_id, detections, width, height):
        return [d for d in detections if self.allows(camera_id, d.bbox, width, height)]
