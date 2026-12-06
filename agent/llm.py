"""Thin client over Ollama's HTTP API: timeouts, retries, fixed num_ctx, keep_alive, JSON-schema
structured output, tools, images, embeddings on CPU. Everything LLM-shaped goes through here, so a
different provider could be added later (not in v2)."""

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field

import aiohttp

logger = logging.getLogger("guardsense.llm")


class LLMUnavailable(RuntimeError):
    """Ollama is down, timing out or erroring: callers keep working without AI."""


@dataclass
class LLMResult:
    content: str
    tool_calls: list = field(default_factory=list)
    latency_ms: int = 0
    raw: dict = field(default_factory=dict)

    def json(self):
        return json.loads(self.content)


def b64(data):
    return base64.b64encode(data).decode("ascii")


class OllamaClient:
    def __init__(self, settings, session=None, retries=2, backoff=(0.5, 1.5)):
        self.s = settings
        self._session = session
        self.retries, self.backoff = retries, backoff
        self.last_latency_ms = None
        self.last_error = None

    async def _sess(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.s.llm_timeout))
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def _post(self, path, body, timeout=None):
        last = None
        for attempt in range(self.retries + 1):
            try:
                session = await self._sess()
                async with session.post(self.s.ollama_url + path, json=body,
                                        timeout=aiohttp.ClientTimeout(total=timeout or self.s.llm_timeout)) as r:
                    if r.status >= 500:
                        raise aiohttp.ClientError(f"HTTP {r.status}: {(await r.text())[:200]}")
                    if r.status >= 400:  # a bad request will not get better by retrying
                        raise LLMUnavailable(f"Ollama rejected the request ({r.status}): {(await r.text())[:300]}")
                    return await r.json(content_type=None)
            except LLMUnavailable:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                last = e
                if attempt < self.retries:
                    await asyncio.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])
        self.last_error = f"{type(last).__name__}: {last}"
        raise LLMUnavailable(self.last_error)

    async def _get(self, path):
        try:
            session = await self._sess()
            async with session.get(self.s.ollama_url + path, timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status >= 400:
                    raise aiohttp.ClientError(f"HTTP {r.status}")
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            raise LLMUnavailable(f"{type(e).__name__}: {e}") from e

    async def chat(self, messages, *, model=None, tools=None, schema=None, think=False, images=None,
                   temperature=None, max_tokens=None):
        """images: list of JPEG bytes attached to the LAST user message."""
        model = model or self.s.llm_model
        messages = [dict(m) for m in messages]
        if images:
            messages[-1]["images"] = [b64(i) for i in images]
        options = {"num_ctx": self.s.num_ctx}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens:
            options["num_predict"] = max_tokens
        body = {"model": model, "messages": messages, "stream": False, "think": think,
                "keep_alive": self._keep_alive(), "options": options}
        if tools:
            body["tools"] = tools
        if schema:
            body["format"] = schema
        t0 = time.time()
        data = await self._post("/api/chat", body)
        ms = int((time.time() - t0) * 1000)
        self.last_latency_ms, self.last_error = ms, None
        msg = data.get("message") or {}
        return LLMResult(content=msg.get("content") or "", tool_calls=msg.get("tool_calls") or [],
                         latency_ms=ms, raw=data)

    def _keep_alive(self):
        k = self.s.keep_alive
        return int(k) if str(k).lstrip("-").isdigit() else k

    async def embed(self, texts, model=None):
        """Embeddings run on the CPU (num_gpu 0) so they never push the chat model off the GPU."""
        body = {"model": model or self.s.embed_model, "input": list(texts), "keep_alive": "5m",
                "options": {"num_gpu": 0}}
        data = await self._post("/api/embed", body)
        return data["embeddings"]

    async def unload(self, model):
        await self._post("/api/generate", {"model": model, "keep_alive": 0}, timeout=30)

    async def load(self, model):
        """Loads a model without generating (empty prompt) and keeps it resident."""
        await self._post("/api/generate", {"model": model, "keep_alive": self._keep_alive()}, timeout=120)

    async def ps(self):
        return (await self._get("/api/ps")).get("models", [])

    async def tags(self):
        return [m["name"] for m in (await self._get("/api/tags")).get("models", [])]

    async def version(self):
        return (await self._get("/api/version")).get("version")

    async def status(self):
        try:
            loaded = [{"name": m["name"], "size": m.get("size"), "size_vram": m.get("size_vram")}
                      for m in await self.ps()]
            return {"reachable": True, "version": await self.version(), "loaded": loaded,
                    "last_latency_ms": self.last_latency_ms, "last_error": self.last_error}
        except LLMUnavailable as e:
            return {"reachable": False, "error": str(e), "loaded": [], "last_error": self.last_error}
