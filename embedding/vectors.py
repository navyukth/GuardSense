"""Shared embedding math. Every comparison/average of re-id vectors goes through here."""
import numpy as np


def l2_normalize(vectors):
    """Row-wise L2 normalisation (1-D input returns 1-D). Zero vectors stay zero."""
    v = np.asarray(vectors, dtype=np.float32)
    norm = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.maximum(norm, 1e-8)


def mean_embedding(vectors):
    """Normalise each vector, average, normalise again, so large-norm crops don't dominate."""
    stacked = l2_normalize(np.stack([np.asarray(v, dtype=np.float32) for v in vectors]))
    return l2_normalize(stacked.mean(axis=0))


def cosine(a, b):
    return float(np.dot(l2_normalize(a), l2_normalize(b)))
