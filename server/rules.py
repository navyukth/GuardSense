"""Deterministic alert-rule engine. Rules are JSON (validated by pydantic); an LLM may
later *author* them but never evaluates them. A rule fires at most once per visit
and respects its cooldown."""

import datetime
import json
import time
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from server import identity_store as store

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Identity(_Strict):
    type: Literal["unknown", "known", "any", "people"] = "any"
    names: Optional[list[str]] = None

    @model_validator(mode="after")
    def _names_only_for_people(self):
        if self.type == "people" and not self.names:
            raise ValueError("identity type 'people' needs a non-empty names list")
        if self.type != "people" and self.names:
            raise ValueError("names is only valid for identity type 'people'")
        return self


class TimeWindow(_Strict):
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v):
        datetime.datetime.strptime(v, "%H:%M")
        return v


class Action(_Strict):
    type: Literal["notify", "investigate"]
    level: Literal["low", "medium", "high"] = "medium"


class Rule(_Strict):
    name: str = Field(min_length=1, max_length=120)
    enabled: bool = True
    cameras: list[str] = ["*"]
    identity: Identity = Identity()
    time_window: Optional[TimeWindow] = None
    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = DAYS
    min_duration_seconds: float = Field(default=0, ge=0)
    categories: Optional[list[str]] = None
    actions: list[Action] = [Action(type="notify")]
    cooldown_seconds: float = Field(default=600, ge=0)


def parse_rule(data):
    """dict or JSON string -> Rule (raises pydantic.ValidationError / ValueError)."""
    if isinstance(data, (str, bytes)):
        data = json.loads(data)
    return Rule.model_validate(data)


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_time_window(window, days, now):
    """True if `now` (naive local datetime) is inside the window on an allowed day.
    A window crossing midnight belongs to the day it started on."""
    day = now.weekday()
    if window is None:
        return DAYS[day] in days

    start, end, cur = _minutes(window.start), _minutes(window.end), now.hour * 60 + now.minute
    if start <= end:
        inside = start <= cur < end
        start_day = day
    else:
        inside = cur >= start or cur < end
        start_day = day if cur >= start else (day - 1) % 7
    return inside and DAYS[start_day] in days


def matches(rule, visit, now):
    """Pure condition check (no cooldown / once-per-visit; see RuleEngine)."""
    if not rule.enabled:
        return False
    if "*" not in rule.cameras and visit["camera_id"] not in rule.cameras:
        return False

    known = visit.get("person_id") is not None
    ident = rule.identity
    if ident.type == "unknown" and known:
        return False
    if ident.type == "known" and not known:
        return False
    if ident.type == "people":
        names = {n.lower() for n in ident.names}
        if not (visit.get("label") and visit["label"].lower() in names):
            return False

    if not in_time_window(rule.time_window, rule.days, now):
        return False
    if visit.get("duration_s", 0) < rule.min_duration_seconds:
        return False
    if rule.categories is not None and visit.get("category") not in rule.categories:
        return False
    return True


def describe_rule(rule):
    """Plain-English restatement built from the JSON, never from an LLM."""
    cams = "any camera" if "*" in rule.cameras else "camera " + ", ".join(rule.cameras)
    who = {"unknown": "an unknown person", "known": "a known person", "any": "anyone"}.get(rule.identity.type)
    if rule.identity.type == "people":
        who = " or ".join(rule.identity.names)
    when = "at any time" if rule.time_window is None else f"between {rule.time_window.start} and {rule.time_window.end}"
    days = "every day" if set(rule.days) == set(DAYS) else "on " + ", ".join(rule.days)
    parts = [f"When {who} is seen on {cams} {when}, {days}"]
    if rule.min_duration_seconds:
        parts.append(f"for at least {rule.min_duration_seconds:g} seconds")
    if rule.categories:
        parts.append("and the activity looks like " + " / ".join(rule.categories))
    acts = []
    for a in rule.actions:
        acts.append(f"send a {a.level} notification" if a.type == "notify" else "investigate the visit")
    text = " ".join(parts) + ": " + " and ".join(acts) + "."
    return text + f" At most once every {rule.cooldown_seconds:g} seconds." + ("" if rule.enabled else " (disabled)")


def list_rules(enabled_only=False):
    conn = store.connect()
    try:
        sql = "SELECT * FROM rules" + (" WHERE enabled = 1" if enabled_only else "") + " ORDER BY id"
        return [{"id": r["id"], "enabled": bool(r["enabled"]), "source_text": r["source_text"],
                 "created_at": r["created_at"], "rule": json.loads(r["json"])} for r in conn.execute(sql)]
    finally:
        conn.close()


def add_rule(rule, source_text=None):
    conn = store.connect()
    try:
        cur = conn.execute("INSERT INTO rules (json, enabled, created_at, source_text) VALUES (?, ?, ?, ?)",
                           (rule.model_dump_json(), int(rule.enabled), time.time(), source_text))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def update_rule(rule_id, rule):
    conn = store.connect()
    try:
        cur = conn.execute("UPDATE rules SET json = ?, enabled = ? WHERE id = ?",
                           (rule.model_dump_json(), int(rule.enabled), rule_id))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_rule(rule_id):
    conn = store.connect()
    try:
        conn.execute("DELETE FROM rule_firings WHERE rule_id = ?", (rule_id,))
        cur = conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def record_firing(rule_id, visit_id, ts):
    conn = store.connect()
    try:
        conn.execute("INSERT OR IGNORE INTO rule_firings (rule_id, visit_id, ts) VALUES (?, ?, ?)",
                     (rule_id, visit_id, ts))
        conn.commit()
    finally:
        conn.close()


def firing_state(rule_id, visit_id):
    """(fired_for_this_visit, last_firing_ts_for_rule)"""
    conn = store.connect()
    try:
        last = conn.execute("SELECT MAX(ts) FROM rule_firings WHERE rule_id = ?", (rule_id,)).fetchone()[0]
        done = conn.execute("SELECT 1 FROM rule_firings WHERE rule_id = ? AND visit_id = ?",
                            (rule_id, visit_id)).fetchone()
        return done is not None, last
    finally:
        conn.close()


def muted_cameras():
    conn = store.connect()
    try:
        return {r[0] for r in conn.execute("SELECT camera_id FROM muted_cameras")}
    finally:
        conn.close()


def set_muted(camera_id, muted):
    conn = store.connect()
    try:
        if muted:
            conn.execute("INSERT OR IGNORE INTO muted_cameras (camera_id) VALUES (?)", (camera_id,))
        else:
            conn.execute("DELETE FROM muted_cameras WHERE camera_id = ?", (camera_id,))
        conn.commit()
    finally:
        conn.close()


class Fired:
    def __init__(self, rule_id, rule, visit):
        self.rule_id, self.rule, self.visit = rule_id, rule, visit

    def __repr__(self):
        return f"Fired({self.rule.name!r}, visit={self.visit['id']})"


def evaluate(visit, now_ts=None):
    """Runs every enabled rule against a visit (called on start, update and category
    arrival); records and returns the rules that fire."""
    now_ts = now_ts if now_ts is not None else time.time()
    now = datetime.datetime.fromtimestamp(now_ts)
    fired = []
    for row in list_rules(enabled_only=True):
        rule = Rule.model_validate(row["rule"])
        if not matches(rule, visit, now):
            continue
        done, last = firing_state(row["id"], visit["id"])
        if done or (last is not None and now_ts - last < rule.cooldown_seconds):
            continue
        record_firing(row["id"], visit["id"], now_ts)
        fired.append(Fired(row["id"], rule, visit))
    return fired
