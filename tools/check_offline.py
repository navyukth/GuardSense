"""Run the server and a fake capture with a socket guard that refuses every non-local
connection, then push one track lifecycle through and verify visit + alert. Exit code 0 = pass.

    python -m tools.check_offline

Covers server + ingest + visits + alerts. The real capture node needs your models and cameras;
call offline_guard() at the top of its entry point to enforce the same rule there. The AI cycle
(description, investigation) is added to this check in later phases.
"""
import asyncio
import ipaddress
import json
import os
import socket
import sys
import tempfile
import time

LOCAL_NETS = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "192.168.0.0/16", "10.0.0.0/8",
                                                "172.16.0.0/12", "fe80::/10")]
violations = []


def _is_local(address):
    host = address[0] if isinstance(address, tuple) else str(address)
    if host in ("localhost", ""):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # a hostname that is not localhost would need DNS: not allowed
    return any(ip in net for net in LOCAL_NETS)


def install_guard():
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def guarded(original):
        def wrapper(self, address):
            if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address):
                violations.append(address)
                raise OSError(f"offline guard: blocked connection to {address}")
            return original(self, address)
        return wrapper
    socket.socket.connect = guarded(real_connect)
    socket.socket.connect_ex = guarded(real_connect_ex)


def offline_guard():
    """Call at the top of any entry point to enforce the same rule in a real run."""
    install_guard()


async def scenario():
    import aiohttp
    from aiohttp import web

    from server import identity_store
    from server.app import create_app
    from server.auth import hash_password
    from server.config import Settings
    from wire import protocol

    token = "offline-check-token-0123456789"
    settings = Settings(admin_password_hash=hash_password("offline-check-pw"), ingest_token=token,
                        camera_ids=["cam1"])
    identity_store.init_db()
    runner = web.AppRunner(create_app(settings, background=False))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"

    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http:
        async with http.ws_connect(f"{base}/ws/ingest", headers={"Authorization": f"Bearer {token}"}) as ws:
            await ws.send_str(protocol.hello("offline1", ["cam1"]))
            await ws.send_str(protocol.encode_text("track_started", {
                "camera_id": "cam1", "run_id": "offline1", "track_id": 1, "ts": time.time(), "person_id": None,
                "label": None, "similarity": None, "is_night": False}))
            await asyncio.sleep(0.5)
        await http.post(f"{base}/login", data={"password": "offline-check-pw"}, allow_redirects=False)
        visits = (await (await http.get(f"{base}/api/visits")).json())["visits"]
        notes = (await (await http.get(f"{base}/api/notifications")).json())["notifications"]
    await runner.cleanup()
    return visits, notes


def main():
    os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="gs_offline_")
    from server import identity_store, visits
    identity_store.DB_PATH = os.path.join(os.environ["DATA_DIR"], "t.db")
    identity_store.CROPS_DIR = os.path.join(os.environ["DATA_DIR"], "crops")
    visits.SNAPSHOT_DIR = os.path.join(os.environ["DATA_DIR"], "snap")
    install_guard()
    found_visits, notes = asyncio.run(scenario())
    ok = bool(found_visits) and bool(notes) and not violations
    print(json.dumps({"visits": len(found_visits), "notifications": len(notes),
                      "blocked_connections": [str(v) for v in violations]}))
    print("OFFLINE CHECK", "PASSED" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
