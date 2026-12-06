"""Turns raw tracker output into the track_started/updated/ended lifecycle the server
builds visits from. A track only "starts" once it has survived MIN_TRACK_FRAMES frames
and MIN_TRACK_SECONDS (D3), so one-frame flicker detections never raise an alert."""

UPDATE_INTERVAL = 2.0   # seconds between track_updated messages
END_AFTER = 3.0         # seconds without a detection before a track is considered ended
IDENTITY_WAIT = 3.0     # how long a confirmed-looking track waits for its first re-id result


TRAIL_INTERVAL = 0.5    # seconds between position samples sent to the server for the movement summary
MOVE_FRACTION = 0.3     # a track "moved" once its centre is this far (x box height) from where it appeared


class _Track:
    def __init__(self, now):
        self.first_seen = now
        self.last_seen = now
        self.frames = 0
        self.confirmed = False
        self.last_update = 0.0
        self.sent_identity = None
        self.anchor = None
        self.moved = False
        self.static = False
        self.trail = []          # [ts, x, y, h] samples (feet position, box height) not yet sent
        self.last_sample = 0.0


class TrackLifecycle:
    def __init__(self, camera_id, run_id, min_frames=5, min_seconds=1.5, static_seconds=0.0):
        """static_seconds (D2): a track that has never moved is held back this long before it
        counts as a visit (a parked bike detected as a person never moves). 0 disables it."""
        self.camera_id = camera_id
        self.run_id = run_id
        self.min_frames = min_frames
        self.min_seconds = min_seconds
        self.static_seconds = static_seconds
        self.tracks = {}

    def _msg(self, track_id, ts, identity, is_night, static=False, trail=None):
        person_id, label, similarity = identity or (None, None, None)
        msg = {"camera_id": self.camera_id, "run_id": self.run_id, "track_id": track_id, "ts": ts,
               "person_id": person_id, "label": label, "similarity": similarity, "is_night": bool(is_night)}
        if static:
            msg["static_suspect"] = True
        if trail:
            msg["trail"] = trail
        return msg

    def _observe_motion(self, t, bbox):
        x1, y1, x2, y2 = bbox
        cx, cy, height = (x1 + x2) / 2, (y1 + y2) / 2, max(y2 - y1, 1)
        if t.anchor is None:
            t.anchor = (cx, cy)
        elif not t.moved and ((cx - t.anchor[0]) ** 2 + (cy - t.anchor[1]) ** 2) ** 0.5 > MOVE_FRACTION * height:
            t.moved = True

    @staticmethod
    def _take(t):
        trail, t.trail = t.trail, []
        return trail

    def is_held(self, track_id):
        """Old enough to be a visit but still held back as possibly static (no crops/snapshots yet)."""
        t = self.tracks.get(track_id)
        return bool(t and not t.confirmed and self.static_seconds > 0 and not t.moved
                    and t.frames >= self.min_frames and t.last_seen - t.first_seen >= self.min_seconds)

    def update(self, now, track_ids, identity_of, is_night, decided_of=lambda track_id: True, boxes=None,
               frame_size=None):
        """track_ids: ids present in this frame. identity_of(track_id) -> (person_id, label, similarity)|None.
        boxes: optional {track_id: (x1, y1, x2, y2)} used to tell moving from static tracks.
        Returns (events, newly_confirmed_ids), events being (type, message) pairs."""
        events, started = [], []

        for track_id in track_ids:
            t = self.tracks.setdefault(track_id, _Track(now))
            t.last_seen = now
            t.frames += 1
            identity = identity_of(track_id)
            if boxes and track_id in boxes:
                self._observe_motion(t, boxes[track_id])
                if frame_size and now - t.last_sample >= TRAIL_INTERVAL:
                    x1, y1, x2, y2 = boxes[track_id]
                    w, h = frame_size
                    t.last_sample = now
                    t.trail.append([round(now, 2), round((x1 + x2) / 2 / w, 4), round(y2 / h, 4), round((y2 - y1) / h, 4)])

            if not t.confirmed:
                old_enough = t.frames >= self.min_frames and now - t.first_seen >= self.min_seconds
                holding = (self.static_seconds > 0 and boxes is not None and not t.moved
                           and now - t.first_seen < self.static_seconds)
                # wait briefly for a re-id result so a known resident isn't announced as a stranger
                if old_enough and not holding and (
                        decided_of(track_id) or now - t.first_seen >= self.min_seconds + IDENTITY_WAIT):
                    t.confirmed = True
                    t.static = self.static_seconds > 0 and boxes is not None and not t.moved
                    t.last_update = now
                    t.sent_identity = identity
                    events.append(("track_started", self._msg(track_id, now, identity, is_night, t.static, self._take(t))))
                    started.append(track_id)
            elif identity != t.sent_identity or now - t.last_update >= UPDATE_INTERVAL:
                t.last_update = now
                t.sent_identity = identity
                events.append(("track_updated", self._msg(
                    track_id, now, identity, is_night, t.static and not t.moved, self._take(t))))

        for track_id in [k for k, t in self.tracks.items() if now - t.last_seen > END_AFTER]:
            t = self.tracks.pop(track_id)
            if t.confirmed:
                events.append(("track_ended", self._msg(track_id, t.last_seen, t.sent_identity, is_night,
                                                         trail=self._take(t))))
        return events, started

    def is_confirmed(self, track_id):
        t = self.tracks.get(track_id)
        return bool(t and t.confirmed)
