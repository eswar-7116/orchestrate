"""OpenAI-compatible chat client (Groq) with retries, disk cache and usage tracking."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

EXHAUSTED: set[str] = set()  # models out of daily quota (TPD)
CACHE_DIR = Path(__file__).resolve().parents[1] / ".cache"


def load_env():
    """Read KEY=VALUE lines from repo-root and code/ .env files without overriding existing vars."""
    for path in (CACHE_DIR.parent.parent / ".env", CACHE_DIR.parent / ".env"):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip().removeprefix("export ").strip(), v.strip().strip("\"'"))


load_env()
MODEL = lambda: os.environ.get("LLM_MODEL", "openai/gpt-oss-120b")
VISION_MODEL = lambda: os.environ.get("VISION_MODEL", "qwen3.5:4b")
BASE_URL = lambda: os.environ.get("OPENAI_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")


class LLMError(RuntimeError):
    pass


class Usage:
    """Thread-safe per-model call and token counters."""

    def __init__(self):
        self.lock, self.models = threading.Lock(), {}

    def add(self, model: str, usage: dict, cached: bool):
        with self.lock:
            m = self.models.setdefault(model, {"calls": 0, "cache_hits": 0, "prompt_tokens": 0, "completion_tokens": 0})
            m["calls"] += 1
            m["cache_hits"] += cached
            m["prompt_tokens"] += usage.get("prompt_tokens", 0)
            m["completion_tokens"] += usage.get("completion_tokens", 0)


USAGE = Usage()


def available() -> bool:
    return bool(os.environ.get("OPENAI_API_KEY"))


LOCAL_LOCK = threading.Lock()


def _local(body: dict, base_url: str, path, model: str) -> dict:
    # local OpenAI-compatible server (Ollama): one call at a time to protect system memory
    body = body | {"reasoning_effort": "none"}
    req = urllib.request.Request(f"{base_url.rstrip('/')}/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with LOCAL_LOCK:
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                data = json.load(resp)
        except (urllib.error.URLError, TimeoutError) as e:
            raise LLMError(f"local model: {e}") from e
    msg, usage = data["choices"][0]["message"], data.get("usage", {})
    CACHE_DIR.mkdir(exist_ok=True)
    path.write_text(json.dumps({"message": msg, "usage": usage}))
    USAGE.add(model, usage, False)
    return msg


def chat(messages: list[dict], model: str | None = None, tools: list[dict] | None = None,
         json_mode: bool = False, max_tokens: int = 2500, retries: int = 30, base_url: str | None = None) -> dict:
    """Return the assistant message dict; identical requests are served from disk."""
    model = model or MODEL()
    body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}
    if tools:
        body["tools"], body["tool_choice"] = tools, "auto"
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if model.startswith("openai/gpt-oss"):
        body["reasoning_effort"] = os.environ.get("REASONING_EFFORT", "medium")
    key = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    path = CACHE_DIR / f"{key}.json"
    if path.exists():
        hit = json.loads(path.read_text())
        USAGE.add(model, hit["usage"], True)
        return hit["message"]
    if base_url:
        return _local(body, base_url, path, model)
    if not available():
        raise LLMError("OPENAI_API_KEY is not set")
    # on rate limits rotate across models with separate quotas (LLM_FALLBACKS)
    models = [model] + [m for m in os.environ.get("LLM_FALLBACKS", "openai/gpt-oss-20b").split(",") if m and m != model]
    for attempt in range(retries):
        live = [m for m in models if m not in EXHAUSTED]
        if not live:
            raise LLMError("daily token quota exhausted")
        used = live[attempt % len(live)]
        req = urllib.request.Request(
            f"{BASE_URL()}/chat/completions", json.dumps(body | {"model": used}).encode(),
            {"Content-Type": "application/json", "User-Agent": "orchestrate-agent/1.0", "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
                raise LLMError(f"HTTP {e.code}") from e
            err = e.read().decode("utf-8", "replace") if e.code == 429 else ""
            if "tokens per day" in err:
                EXHAUSTED.add(used)
                continue
            hint = re.search(r"try again in ([\d.]+)(m?)s", err)
            wait = float(e.headers.get("retry-after") or 0) or (float(hint[1]) / (1000 if hint[2] else 1) + 1 if hint else 2 ** min(attempt, 5))
            wait = wait / len(live) if e.code == 429 else wait
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == retries - 1:
                raise LLMError(str(e)) from e
            wait = 2 ** min(attempt, 5)
        time.sleep(min(wait, 60))
    msg, usage = data["choices"][0]["message"], data.get("usage", {})
    CACHE_DIR.mkdir(exist_ok=True)
    path.write_text(json.dumps({"message": msg, "usage": usage}))
    USAGE.add(used, usage, False)
    return msg
