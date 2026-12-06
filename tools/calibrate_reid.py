"""Suggest re-id thresholds from crops you've already labelled in the People UI.

    python -m tools.calibrate_reid

Day/night: label night crops separately and run again on that DB copy.

Same-person pairs = crops of one named person; different-person pairs = crops of
two named people. Prints ROC AUC and the cosine thresholds that give <=1% (match)
and <=0.1% (enroll) false-match rate. Needs at least two named people.
"""
import argparse
import itertools

import numpy as np

from embedding.vectors import l2_normalize
from server import identity_store


def load_labelled():
    conn = identity_store.connect()
    try:
        rows = conn.execute(
            "SELECT person_id, embedding FROM crops WHERE person_id IS NOT NULL AND embedding IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()
    people = {}
    for row in rows:
        people.setdefault(row["person_id"], []).append(identity_store._unpack(row["embedding"]))
    return {pid: l2_normalize(np.stack(v)) for pid, v in people.items()}


def pair_similarities(people):
    same, diff = [], []
    for vecs in people.values():
        sims = vecs @ vecs.T
        same.extend(sims[np.triu_indices(len(vecs), k=1)])
    for a, b in itertools.combinations(people.values(), 2):
        diff.extend((a @ b.T).ravel())
    return np.array(same), np.array(diff)


def roc_auc(same, diff):
    """P(random same-person pair scores higher than random different-person pair)."""
    order = np.argsort(np.concatenate([same, diff]))
    ranks = np.empty(len(order))
    ranks[order] = np.arange(1, len(order) + 1)
    n1, n0 = len(same), len(diff)
    return float((ranks[:n1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def threshold_for_fmr(diff, rate):
    """Smallest threshold such that at most `rate` of different-person pairs reach it."""
    return float(np.quantile(diff, 1.0 - rate))


def report(same, diff):
    return {
        "same_pairs": len(same), "diff_pairs": len(diff),
        "same_mean": float(same.mean()), "diff_mean": float(diff.mean()),
        "auc": roc_auc(same, diff),
        "REID_MATCH_THRESHOLD": threshold_for_fmr(diff, 0.01),
        "REID_ENROLL_THRESHOLD": threshold_for_fmr(diff, 0.001),
    }


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    people = load_labelled()
    if len(people) < 2:
        raise SystemExit("Need at least two named people with crops in the People UI.")
    same, diff = pair_similarities(people)
    for key, value in report(same, diff).items():
        print(f"{key}: {value:.4f}" if isinstance(value, float) else f"{key}: {value}")


if __name__ == "__main__":
    main()
