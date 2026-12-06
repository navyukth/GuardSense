import logging
import os

import numpy as np

from ultralytics import YOLO
from DataClass.types import Frame, Detection, DetectionResult


logger = logging.getLogger("guardsense.detector")


# COCO ids of context objects (bags, bikes, vehicles) seen near a person; people (0) are the tracked class.
COCO_IDS = {"bicycle": 1, "car": 2, "motorcycle": 3, "bus": 5, "truck": 7, "backpack": 24, "umbrella": 25,
            "handbag": 26, "suitcase": 28, "bottle": 39, "chair": 56}
DEFAULT_CONTEXT_CLASSES = ("bicycle", "motorcycle", "car", "truck", "backpack", "handbag", "suitcase", "bottle", "chair")


class YOLODetector:

    def __init__(self, model_name: str, confidence: float, device: str = "cuda", imgsz: int = 640,
                 context_classes=DEFAULT_CONTEXT_CLASSES, half: bool = False):
        self.context_ids = {COCO_IDS[c]: c for c in context_classes if c in COCO_IDS}
        self.classes = [0, *self.context_ids]
        self.half = half and device.startswith("cuda")

        # A bare name like "yolov8n.pt" makes ultralytics download it; never allow that.
        if not os.path.exists(model_name):
            raise FileNotFoundError(
                f"YOLO model not found at YOLO_MODEL={model_name!r}. Put the weights file (or exported "
                "model directory) at that path. GuardSense never downloads models at runtime."
            )

        self.model = YOLO(model_name)
        self.confidence = confidence
        self.imgsz = imgsz

        # Non-PyTorch exports (NCNN, ONNX, ...) run through AutoBackend and don't support
        # .to(device); only real .pt models need explicit placement.
        if model_name.endswith(".pt"):
            self.model.to(device)

        self._warmup()

    def _warmup(self):
        """
        Runs one dummy inference synchronously, right here in __init__,
        BEFORE this detector is shared across multiple camera threads.

        Ultralytics YOLO does a one-time internal 'fuse' step (merging
        batchnorm into conv layers) on its FIRST .predict() call, which
        mutates the model object. If multiple threads call .predict() for
        the first time at nearly the same moment, they race to fuse the
        same model and crash with:
            AttributeError: 'Conv' object has no attribute 'bn'

        Running one dummy predict here — single-threaded, before any
        CameraWorker threads exist — forces that one-time fuse to happen
        safely. All later calls, from any thread, skip the fuse step.
        """

        dummy_frame = np.zeros((480, 640, 3), dtype=np.uint8)

        self.model.predict(
            source=dummy_frame,
            classes=self.classes,
            conf=self.confidence,
            imgsz=self.imgsz,
            half=self.half,
            verbose=False
        )

        logger.info("warmup complete, model fused")

    def detect(self, frame: Frame) -> DetectionResult:
        return self.detect_batch([frame])[0]

    def detect_batch(self, frames: list[Frame]) -> list[DetectionResult]:
        """
        Runs ONE forward pass across frames from multiple cameras at once,
        instead of one .predict() call per camera. Ultralytics batches a
        list of images internally, so this is the "single model instance,
        one call covers every camera" path.
        """

        if not frames:
            return []

        images = [f.frame for f in frames]

        model_output = self.model.predict(
            source=images,
            classes=self.classes,
            conf=self.confidence,
            imgsz=self.imgsz,
            half=self.half,
            verbose=False
        )

        results = []

        for frame, prediction in zip(frames, model_output):

            output = DetectionResult(frame, [])

            for box in prediction.boxes:
                detection: Detection = Detection(
                    bbox=tuple(map(int, box.xyxy[0].tolist())),
                    class_id=int(box.cls[0].item()),
                    confidence=box.conf[0].item()
                )
                if detection.class_id == 0:
                    output.detections.append(detection)
                else:
                    output.objects.append((self.context_ids.get(detection.class_id, "object"), detection))

            results.append(output)

        return results
