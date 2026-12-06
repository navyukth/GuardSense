"""Notifications: browser (SSE), self-hosted ntfy on the LAN, and a log line (always on).
Quiet hours suppress low/medium levels (they are still stored and logged)."""

import asyncio
import datetime
import json
import logging
import time

from server import identity_store as store

logger = logging.getLogger("guardsense.notify")

LEVELS = ("low", "medium", "high")
NTFY_PRIORITY = {"low": "2", "medium": "3", "high": "5"}


def in_quiet_hours(spec, now):
    """spec 'HH:MM-HH:MM' (may cross midnight); empty = never quiet."""
    if not spec:
        return False
    start, _, end = spec.partition("-")
    fmt = "%H:%M"
    s = datetime.datetime.strptime(start.strip(), fmt).time()
    e = datetime.datetime.strptime(end.strip(), fmt).time()
    t = now.time()
    return s <= t < e if s <= e else (t >= s or t < e)


def store_notification(ts, level, title, body, visit_id, delivered):
    conn = store.connect()
    try:
        cur = conn.execute(
            "INSERT INTO notifications (ts, level, title, body, visit_id, delivered) VALUES (?, ?, ?, ?, ?, ?)",
            (ts, level, title, body, visit_id, json.dumps(delivered)))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_notifications(limit=50):
    conn = store.connect()
    try:
        out = []
        for r in conn.execute("SELECT * FROM notifications ORDER BY ts DESC LIMIT ?", (limit,)):
            d = dict(r)
            d["delivered"] = json.loads(d["delivered"])
            out.append(d)
        return out
    finally:
        conn.close()


class Notifier:
    def __init__(self, settings, http_post=None, clock=time.time):
        self.settings = settings
        self.clock = clock
        self.http_post = http_post or self._aiohttp_post
        self.subscribers = set()

    async def _aiohttp_post(self, url, data, headers):
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.post(url, data=data, headers=headers) as resp:
                resp.raise_for_status()

    def subscribe(self):
        q = asyncio.Queue(maxsize=100)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        self.subscribers.discard(q)

    async def notify(self, level, title, body, visit_id=None):
        """Returns the stored notification dict. Never raises: a dead ntfy server
        must not break alerting."""
        if level not in LEVELS:
            level = "medium"
        now = self.clock()
        backends = set(self.settings.notify_backends)
        delivered = {}

        logger.info("[%s] %s - %s", level, title, body)
        delivered["log"] = True

        quiet = level in ("low", "medium") and in_quiet_hours(
            self.settings.quiet_hours, datetime.datetime.fromtimestamp(now))
        if quiet:
            delivered["suppressed"] = "quiet_hours"
        else:
            if "browser" in backends:
                item = {"ts": now, "level": level, "title": title, "body": body, "visit_id": visit_id}
                for q in list(self.subscribers):
                    try:
                        q.put_nowait(item)
                    except asyncio.QueueFull:
                        pass
                delivered["browser"] = len(self.subscribers)
            if "ntfy" in backends and self.settings.ntfy_url and self.settings.ntfy_topic:
                url = self.settings.ntfy_url.rstrip("/") + "/" + self.settings.ntfy_topic
                try:
                    await self.http_post(url, body.encode(), {"Title": title, "Priority": NTFY_PRIORITY[level]})
                    delivered["ntfy"] = True
                except Exception as e:
                    logger.warning("ntfy delivery failed: %s", e)
                    delivered["ntfy"] = False

        notification_id = await asyncio.to_thread(store_notification, now, level, title, body, visit_id, delivered)
        return {"id": notification_id, "ts": now, "level": level, "title": title, "body": body,
                "visit_id": visit_id, "delivered": delivered}
