"""
Live re-id on the capture side: periodically pulls known people + their mean
OSNet embedding from the server's identity store (plain HTTP with a bearer
token - the DB never leaves the server) and matches new track embeddings by
cosine similarity. See decide() for how the match/enroll thresholds are used.
"""

import logging
import time
from dataclasses import dataclass

import numpy as np
import requests

from embedding.vectors import l2_normalize

logger = logging.getLogger("guardsense.reid")


@dataclass
class MatchDecision:
    person_id: int | None
    name: str | None
    similarity: float
    enroll: bool
    suggested_person_id: int | None


class IdentityMatcher:

    def __init__(self, relay_http_url, ingest_token, threshold=0.6, enroll_threshold=0.75, refresh_interval=15.0,
                 night_threshold=None, night_enroll_threshold=None):
        self.night_threshold = night_threshold
        self.night_enroll_threshold = night_enroll_threshold
        self.embeddings_url = f"{relay_http_url}/api/internal/people-embeddings"
        self.ingest_token = ingest_token
        self.threshold = threshold
        self.enroll_threshold = max(enroll_threshold, threshold)
        self.refresh_interval = refresh_interval

        self.people = []  # [{"id", "name", "embedding": np.ndarray}]
        self.last_refresh_at = 0.0

    def refresh(self):
        try:
            response = requests.get(
                self.embeddings_url,
                headers={"Authorization": f"Bearer {self.ingest_token}"},
                timeout=5,
            )
            if response.status_code == 409:
                # stored embeddings come from another re-id model: matching against them is meaningless
                self.people = []
                logger.error("server refused embeddings: %s", response.json().get("error"))
                return
            response.raise_for_status()
            people = response.json()["people"]

            self.people = [
                {"id": p["id"], "name": p["name"], "embedding": np.asarray(p["embedding"], dtype=np.float32)}
                for p in people
            ]
        except Exception as e:
            logger.warning("refresh failed (%s), keeping last known %d people", e, len(self.people))
        finally:
            self.last_refresh_at = time.time()

    def refresh_if_due(self):
        if time.time() - self.last_refresh_at >= self.refresh_interval:
            self.refresh()

    def match(self, vector):
        """Best known person for this vector as (person_id, name, similarity),
        regardless of threshold; (None, None, 0.0) if there is nobody to compare to.
        Callers apply the thresholds (see decide)."""

        if not self.people:
            return None, None, 0.0

        vector = l2_normalize(vector)
        if not vector.any():
            return None, None, 0.0

        best_id, best_name, best_sim = None, None, -1.0

        for person in self.people:
            similarity = float(np.dot(vector, l2_normalize(person["embedding"])))
            if similarity > best_sim:
                best_id, best_name, best_sim = person["id"], person["name"], similarity

        return best_id, best_name, best_sim

    def decide(self, vector, night=False):
        """Applies both thresholds to match(). `label` (>= match threshold) is
        for display/alerts; `enroll` (>= the stricter enroll threshold) is the
        only case where the crop may feed that person's embedding. Between the
        two, the crop stays unassigned with the person as a suggestion.
        At night (IR, little colour) the night thresholds apply (D6)."""

        threshold, enroll_threshold = self.threshold, self.enroll_threshold
        if night:
            if self.night_threshold is not None:
                threshold = self.night_threshold
            if self.night_enroll_threshold is not None:
                enroll_threshold = self.night_enroll_threshold
            enroll_threshold = max(enroll_threshold, threshold)

        person_id, name, similarity = self.match(vector)
        label = person_id is not None and similarity >= threshold
        enroll = label and similarity >= enroll_threshold
        return MatchDecision(
            person_id=person_id if label else None,
            name=name if label else None,
            similarity=similarity,
            enroll=enroll,
            suggested_person_id=person_id if (label and not enroll) else None,
        )
