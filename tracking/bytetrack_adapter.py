from DataClass.types import Track, TrackingResult, DetectionResult, Detection

import torch
from ultralytics.engine.results import Boxes
from ultralytics.trackers.byte_tracker import BYTETracker
from ultralytics.utils import YAML, IterableSimpleNamespace
from ultralytics.utils.checks import check_yaml

class ByteTrackAdapter:

    def __init__(self, tracker_config="bytetrack.yaml"):
        tracker_config = check_yaml(tracker_config)

        config = YAML.load(tracker_config)

        args = IterableSimpleNamespace(**config)

        self.tracker = BYTETracker(args)

    def update(self, detectionResult: DetectionResult) -> TrackingResult:

        detections = detectionResult.detections

        # Always call update(), even with no detections: ByteTrack only ages
        # (and eventually drops) lost tracks when its frame counter advances.
        data = torch.tensor(
            [[*d.bbox, d.confidence, d.class_id] for d in detections],
            dtype=torch.float32,
        ).reshape(-1, 6)

        boxes = Boxes(data, detectionResult.frame.frame.shape[:2])

        output = self.tracker.update(boxes, detectionResult.frame.frame)

        tracks = []

        for track in output:

            x1, y1, x2, y2 = map(int, track[:4])

            track_id = int(track[4])
            confidence = float(track[5])
            class_id = int(track[6])

            detection = Detection(
                bbox=(x1, y1, x2, y2),
                class_id=class_id,
                confidence=confidence
            )

            tracks.append(
                Track(
                    track_id=track_id,
                    detection=detection
                )
            )

        return TrackingResult(
            frame=detectionResult.frame,
            tracks=tracks
        )
