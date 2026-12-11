"""Small OpenAI-compatible chat client with the guardrails the agents rely on.

No SDK dependency (urllib only) so the same code runs in GitHub Actions and in a
Vercel function. Every call is bounded: timeout, retries with backoff on 429/5xx,
a per-run call budget, a minimum gap between calls, and a model fallback chain.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class LLMError(RuntimeError):
    pass


class BudgetExceeded(LLMError):
    pass


@dataclass
class LLM:
    base_url: str = os.environ.get("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    api_key: str = os.environ.get("LLM_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    models: tuple = tuple(os.environ.get("LLM_MODELS", "gemini-2.5-flash,gemini-flash-lite-latest").split(","))
    max_calls: int = int(os.environ.get("LLM_MAX_CALLS", "60"))
    min_gap_s: float = float(os.environ.get("LLM_MIN_GAP_S", "1.0"))
    timeout_s: float = 45.0
    retries: int = 3
    calls: int = 0
    tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _last: float = 0.0

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _post(self, payload: dict) -> dict:
        req = urllib.request.Request(
            self.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
            return json.load(r)

    def _throttle(self):
        with self._lock:
            if self.calls >= self.max_calls:
                raise BudgetExceeded(f"LLM call budget of {self.max_calls} used up for this run")
            self.calls += 1
            wait = self._last + self.min_gap_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def chat(self, system: str, user: str, *, json_mode: bool = False, temperature: float = 0.3) -> str:
        if not self.available:
            raise LLMError("no API key configured")
        self._throttle()
        last_err = None
        for model in self.models:
            for attempt in range(self.retries):
                payload = {"model": model, "temperature": temperature,
                           "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
                if json_mode:
                    payload["response_format"] = {"type": "json_object"}
                try:
                    d = self._post(payload)
                    self.tokens += (d.get("usage") or {}).get("total_tokens", 0)
                    return d["choices"][0]["message"]["content"] or ""
                except urllib.error.HTTPError as e:
                    last_err = f"{model}: HTTP {e.code}"
                    if e.code in (429, 500, 502, 503, 504):
                        time.sleep(min(20, 2 ** attempt * 2))
                        continue
                    break  # 4xx other than 429: try the next model
                except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as e:
                    last_err = f"{model}: {type(e).__name__}"
                    time.sleep(2 ** attempt)
        raise LLMError(last_err or "all models failed")

    def json(self, system: str, user: str, *, required: tuple = (), temperature: float = 0.2) -> dict:
        """Structured output: JSON mode, then validation of required keys; one repair attempt."""
        text = self.chat(system, user, json_mode=True, temperature=temperature)
        for _ in range(2):
            try:
                data = parse_json(text)
                missing = [k for k in required if k not in data]
                if not missing:
                    return data
                problem = f"missing keys {missing}"
            except ValueError as e:
                problem = str(e)
            text = self.chat(system, f"{user}\n\nYour previous answer was invalid ({problem}). "
                                     f"Return only one JSON object with keys {list(required)}.", json_mode=True)
        raise LLMError(f"invalid structured output: {problem}")


def parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object found")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise ValueError(f"bad JSON: {e.msg}") from None
    if not isinstance(data, dict):
        raise ValueError("JSON is not an object")
    return data
