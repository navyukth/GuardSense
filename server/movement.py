"""Turns a visit's position trail into facts and one plain sentence, with no AI model involved.

A trail is a list of samples [ts, x, y, h]: x, y are where the person's feet are in the picture and
h is their box height, all as fractions (0..1) of the frame. A bigger h means closer to the camera.
Exact things (how long, which way) come from this module; the vision model only adds what it can see
(carrying a bag, looking at a phone) and is handed these facts so it does not guess them."""

STAND_SPEED = 0.12      # box-heights per second below which someone counts as standing
MIN_STAND_SECONDS = 3.0
MIN_MOVE_SECONDS = 1.0
GAP_SECONDS = 6.0       # no samples for this long = out of view
LOITER_SECONDS = 30.0
MAX_TRAIL = 1500


def _side(x):
    return "left" if x < 0.34 else "right" if x > 0.66 else "middle"


def _where(side):
    return {"left": "on the left", "right": "on the right", "middle": "in the middle"}[side]


def _direction(first, last):
    """Describe how someone travelled between two samples (x, y, h)."""
    dx = last[1] - first[1]
    h0, h1 = max(first[3], 1e-3), max(last[3], 1e-3)
    ratio = h1 / h0
    parts = []
    if ratio > 1.25:
        parts.append("toward the camera")
    elif ratio < 0.8:
        parts.append("away from the camera")
    if abs(dx) > 0.12:
        parts.append("to the right" if dx > 0 else "to the left")
    return " and ".join(parts) if parts else "around"


def _phases(trail):
    """Split the trail into standing / moving / out-of-view phases."""
    pts = sorted(trail, key=lambda p: p[0])
    raw = []
    for a, b in zip(pts, pts[1:]):
        dt = b[0] - a[0]
        if dt <= 0:
            continue
        if dt > GAP_SECONDS:
            raw.append(("gap", a[0], b[0], a, b))
            continue
        h = max((a[3] + b[3]) / 2, 1e-3)
        speed = (((b[1] - a[1]) ** 2 + (b[2] - a[2]) ** 2) ** 0.5) / h / dt
        raw.append(("stand" if speed < STAND_SPEED else "move", a[0], b[0], a, b))
    phases = []
    for kind, t0, t1, a, b in raw:
        if phases and phases[-1]["kind"] == kind:
            phases[-1]["t1"], phases[-1]["last"] = t1, b
        else:
            phases.append({"kind": kind, "t0": t0, "t1": t1, "first": a, "last": b})
    # a brief shuffle inside a long stand (or a pause while walking) is noise: fold short phases away
    merged = []
    for p in phases:
        short = (p["t1"] - p["t0"]) < (MIN_STAND_SECONDS if p["kind"] == "stand" else MIN_MOVE_SECONDS)
        if short and p["kind"] != "gap" and merged:
            merged[-1]["t1"], merged[-1]["last"] = p["t1"], p["last"]
        elif merged and merged[-1]["kind"] == p["kind"]:
            merged[-1]["t1"], merged[-1]["last"] = p["t1"], p["last"]
        else:
            merged.append(p)
    return merged


def _span(seconds):
    s = int(round(seconds))
    return f"{s} s" if s < 90 else f"{s // 60} min"


def summarise(trail):
    """Returns None when there is too little data, else {"summary": str, ...numbers...}."""
    if not trail or len(trail) < 3:
        return None
    pts = sorted(trail, key=lambda p: p[0])
    total = pts[-1][0] - pts[0][0]
    phases = _phases(pts)
    if not phases:
        return None
    stood = sum(p["t1"] - p["t0"] for p in phases if p["kind"] == "stand")
    moved = sum(p["t1"] - p["t0"] for p in phases if p["kind"] == "move")
    longest = max([p["t1"] - p["t0"] for p in phases if p["kind"] == "stand"] or [0.0])

    pieces = [f"Appeared {_where(_side(pts[0][1]))}"]
    for p in phases:
        length = p["t1"] - p["t0"]
        if p["kind"] == "stand":
            pieces.append(f"stood for {_span(length)}")
        elif p["kind"] == "move":
            pieces.append("walked " + _direction(p["first"], p["last"]))
        else:
            pieces.append(f"was out of view for {_span(length)}")
    if phases[-1]["kind"] != "gap":
        end = _side(pts[-1][1])
        pieces.append(f"ending up {_where(end)}")
    text = pieces[0] + "".join((", " if i == 1 else ", then ") + piece for i, piece in enumerate(pieces[1:], 1))
    return {"summary": text + ".", "total_seconds": round(total, 1),
            "stood_seconds": round(stood, 1), "moved_seconds": round(moved, 1),
            "longest_stand_seconds": round(longest, 1), "loitered": longest >= LOITER_SECONDS,
            "entered": _side(pts[0][1]), "exited": _side(pts[-1][1]), "samples": len(pts)}
