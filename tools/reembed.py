"""Recompute every stored crop's embedding with the configured re-id model.

Run from the repo root with the capture environment (needs torchreid):
    python -m tools.reembed
Safe to re-run: it just overwrites embeddings and the stored model version.
"""
import logging
import os

import cv2
from dotenv import load_dotenv

from embedding.osnet_embedder import OSNetEmbedder
from server import identity_store

load_dotenv()
logger = logging.getLogger("guardsense.reembed")
BATCH = 32


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    identity_store.init_db()

    embedder = OSNetEmbedder(
        os.environ.get("REID_MODEL_NAME", "osnet_ain_x1_0"),
        os.environ.get("REID_MODEL_PATH", ""),
        os.environ.get("REID_DEVICE", os.environ.get("INFERENCE_DEVICE", "cpu")),
    )

    crops = identity_store.list_all_crops()
    updates, missing = [], 0
    for start in range(0, len(crops), BATCH):
        batch = []
        for crop in crops[start:start + BATCH]:
            image = cv2.imread(os.path.join(identity_store.CROPS_DIR, crop["filename"]))
            if image is None:
                missing += 1
                continue
            batch.append((crop["id"], image))
        if batch:
            vectors = embedder.embed_images([img for _, img in batch])
            updates.extend((cid, v) for (cid, _), v in zip(batch, vectors))
        logger.info("%d/%d crops", min(start + BATCH, len(crops)), len(crops))

    identity_store.set_crop_embeddings(updates)
    identity_store.set_reid_model_version(identity_store.configured_reid_version())
    logger.info("done: %d re-embedded, %d image files missing, model=%s",
                len(updates), missing, identity_store.configured_reid_version())


if __name__ == "__main__":
    main()
