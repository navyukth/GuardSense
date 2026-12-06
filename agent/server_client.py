"""The agent's only door to the data: the server's token-authenticated /internal API."""
import aiohttp


class ServerError(RuntimeError):
    pass


class ServerClient:
    def __init__(self, base_url, token, session=None):
        self.base, self.token, self._session = base_url.rstrip("/"), token, session

    async def _s(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def request(self, method, path, params=None, json=None, raw=False):
        try:
            s = await self._s()
            async with s.request(method, self.base + path, params=params, json=json,
                                 headers={"Authorization": f"Bearer {self.token}"}) as r:
                if r.status >= 400:
                    raise ServerError(f"{method} {path} -> {r.status}: {(await r.text())[:200]}")
                return await r.read() if raw else await r.json(content_type=None)
        except (aiohttp.ClientError, OSError) as e:
            raise ServerError(f"server unreachable: {e}") from e

    def get(self, path, **params):
        return self.request("GET", path, params={k: v for k, v in params.items() if v is not None})

    def post(self, path, body):
        return self.request("POST", path, json=body)

    def patch(self, path, body):
        return self.request("PATCH", path, json=body)

    def image(self, visit_id, snapshot_id, kind):
        return self.request("GET", f"/internal/visits/{visit_id}/image/{snapshot_id}/{kind}", raw=True)
