"""D5: compare person detectors on YOUR frames. Put frames in two folders:
  --positives  frames with real people (count how many are found)
  --negatives  frames with NO person (parked bike, shadows...): every detection is a false positive
Usage: python -m tools.detector_eval --positives eval/people --negatives eval/empty \
           --models models/yolov8n.pt models/yolov8s.pt --confidence 0.4 0.5 0.6
Prints one row per model/confidence. Pick the cheapest model with ~0 false positives and good recall."""

import argparse
import glob
import os
import time

import cv2

from DataClass.types import Frame
from detection.yolo_detector import YOLODetector


def _images(folder):
    paths = []
    for ext in ("jpg", "jpeg", "png"):
        paths += glob.glob(os.path.join(folder, f"*.{ext}"))
    return sorted(paths)


def _count_people(detector, paths):
    found, seconds = 0, 0.0
    for path in paths:
        image = cv2.imread(path)
        if image is None:
            continue
        start = time.time()
        result = detector.detect_batch([Frame(camera_id="eval", timestamp=0.0, frame=image)])[0]
        seconds += time.time() - start
        found += len(result.detections)
    return found, seconds


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--positives", required=True)
    ap.add_argument("--negatives", required=True)
    ap.add_argument("--models", nargs="+", required=True)
    ap.add_argument("--confidence", nargs="+", type=float, default=[0.5])
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--imgsz", type=int, default=640)
    args = ap.parse_args(argv)

    positives, negatives = _images(args.positives), _images(args.negatives)
    if not positives or not negatives:
        raise SystemExit("need images in both --positives and --negatives")

    print(f"{'model':28} {'conf':>5} {'people found':>13} {'false pos.':>10} {'ms/frame':>9}")
    for model in args.models:
        for confidence in args.confidence:
            detector = YOLODetector(model_name=model, confidence=confidence, device=args.device,
                                    imgsz=args.imgsz, half=False)
            found, t1 = _count_people(detector, positives)
            false_pos, t2 = _count_people(detector, negatives)
            ms = 1000 * (t1 + t2) / (len(positives) + len(negatives))
            print(f"{os.path.basename(model):28} {confidence:>5} {found:>13} {false_pos:>10} {ms:>9.1f}")


if __name__ == "__main__":
    main()
