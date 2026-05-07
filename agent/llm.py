"""
LLM client — thread-safe sync calls + async streaming for the chat endpoint.

Key design:
- chat()        : called from threads (via asyncio.to_thread). Creates a
                  brand-new httpx client + event loop per call — fully
                  isolated, no shared state between threads.
- astream_chat(): async generator used directly by the FastAPI streaming
                  endpoint — runs in the main event loop, no threads.
"""

import os, json, asyncio
import httpx
from dotenv import load_dotenv

load_dotenv()

API_KEY  = os.getenv("CHUTES_API_KEY", "")
BASE_URL = os.getenv("LLM_BASE_URL", "https://llm.chutes.ai/v1")
MODEL    = os.getenv("LLM_MODEL", "openai/gpt-oss-120b-TEE")

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type":  "application/json",
}

TIMEOUT = httpx.Timeout(connect=10.0, read=90.0, write=10.0, pool=5.0)


# ── Sync (called from threads) ─────────────────────────────────────────────

def chat(messages, tools=None, temperature=0):
    """
    Fully self-contained sync LLM call.
    Creates its own httpx client and event loop — safe to call from any
    thread spawned by asyncio.to_thread without sharing state.
    """
    payload = {"model": MODEL, "messages": messages, "temperature": temperature}
    if tools:
        payload["tools"]       = tools
        payload["tool_choice"] = "auto"

    async def _call():
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            resp = await client.post(
                f"{BASE_URL}/chat/completions",
                json=payload,
                headers=HEADERS,
            )
            resp.raise_for_status()
            return resp.json()

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_call())
    finally:
        loop.close()


# ── Async streaming (called from main event loop directly) ─────────────────

# Single shared client for the streaming endpoint — only ever used from the
# main asyncio event loop, so no cross-thread issues.
_stream_client = None


async def _get_stream_client():
    global _stream_client
    if _stream_client is None or _stream_client.is_closed:
        _stream_client = httpx.AsyncClient(
            timeout=TIMEOUT,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )
    return _stream_client


async def astream_chat(messages, temperature=0):
    """
    Async generator — yields text chunks as they stream from the LLM.
    Used by the /api/agent/stream SSE endpoint in main.py.
    Runs entirely in the main event loop, never in a thread.
    """
    payload = {
        "model":       MODEL,
        "messages":    messages,
        "temperature": temperature,
        "stream":      True,
    }
    client = await _get_stream_client()
    async with client.stream(
        "POST", f"{BASE_URL}/chat/completions",
        json=payload, headers=HEADERS,
    ) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
                delta = chunk["choices"][0].get("delta", {})
                text  = delta.get("content")
                if text:
                    yield text
            except (json.JSONDecodeError, KeyError, IndexError):
                continue


# ── Helpers ────────────────────────────────────────────────────────────────

def first_choice(response):
    return response["choices"][0]["message"]

def text_of(response):
    return first_choice(response).get("content") or ""

def tool_calls_of(response):
    return first_choice(response).get("tool_calls") or []


async def close():
    """Call on app shutdown to cleanly drain connections."""
    global _stream_client
    if _stream_client and not _stream_client.is_closed:
        await _stream_client.aclose()
        _stream_client = None