"""OpenAI-compatible chat client for Groq (default) and Gemini, with a per-run budget.

Keys and base URLs come only from GROQ_* / GEMINI_*; models from ORCHESTRATOR_MODEL, SPECIALIST_MODEL and
FALLBACK_MODEL as provider:model. Every HTTP attempt is logged (no prompts, keys or model reasoning).
"""
from __future__ import annotations

import os
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

PROVIDERS = {  # provider -> (key var, base var, chat path)
    "groq": ("GROQ_API_KEY", "GROQ_BASE_URL", "/openai/v1/chat/completions"),
    "gemini": ("GEMINI_API_KEY", "GEMINI_BASE_URL", "/v1beta/openai/chat/completions"),
}
DEFAULT_MODELS = {
    "ORCHESTRATOR_MODEL": "groq:openai/gpt-oss-120b",
    "SPECIALIST_MODEL": "groq:openai/gpt-oss-20b",
    "FALLBACK_MODEL": "groq:qwen/qwen3.8-27b",
}
ROLE_VAR = {"orchestrator": "ORCHESTRATOR_MODEL", "specialist": "SPECIALIST_MODEL", "fallback": "FALLBACK_MODEL"}
MAX_TRANSPORT_RETRIES = 3
MAX_RETRY_AFTER_S = 30.0
RATE_HEADERS = ("x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
                "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "retry-after")


class ConfigError(RuntimeError):
    """No usable provider/model configuration: the run must not start."""


class LLMError(RuntimeError):
    def __init__(self, outcome: str, detail: str = ""):
        super().__init__(f"{outcome}: {detail}" if detail else outcome)
        self.outcome = outcome


class BudgetExceeded(LLMError):
    def __init__(self, detail: str):
        super().__init__("budget", detail)


@dataclass
class Budget:
    max_calls: int = 12
    max_tool_calls: int = 30
    seconds: float = 240.0
    calls: int = 0
    tool_calls: int = 0
    tokens: int = 0
    rate_limited: int = 0
    started: float = field(default_factory=time.monotonic)

    def remaining(self) -> float:
        return self.seconds - (time.monotonic() - self.started)

    def charge_call(self) -> None:
        if self.calls - self.rate_limited >= self.max_calls:     # 429s are bounded by retries and the clock
            raise BudgetExceeded(f"model-call cap {self.max_calls} reached")
        if self.remaining() <= 1:
            raise BudgetExceeded(f"wall-clock cap {self.seconds:.0f}s reached")
        self.calls += 1

    def charge_tool(self) -> None:
        if self.tool_calls >= self.max_tool_calls:
            raise BudgetExceeded(f"tool-call cap {self.max_tool_calls} reached")
        self.tool_calls += 1


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    url: str
    key: str


def resolve_models(env: dict[str, str] | None = None) -> dict[str, ModelSpec]:
    """Role -> model spec. Raises ConfigError with a useful message if anything is missing."""
    env = dict(os.environ if env is None else env)
    out: dict[str, ModelSpec] = {}
    for role, var in ROLE_VAR.items():
        value = (env.get(var) or "").strip() or DEFAULT_MODELS[var]
        provider, _, model = value.partition(":")
        if provider not in PROVIDERS or not model:
            raise ConfigError(f"{var}={value!r} must look like provider:model, provider one of {list(PROVIDERS)}")
        key_var, base_var, path = PROVIDERS[provider]
        key, base = (env.get(key_var) or "").strip(), (env.get(base_var) or "").strip().rstrip("/")
        if not key or not base:
            raise ConfigError(f"{var} uses {provider}, but {key_var} or {base_var} is not set in code/.env")
        out[role] = ModelSpec(provider, model, base + path, key)
    return out


class LLM:
    """chat() returns the assistant message dict. Content problems are the caller's to retry."""

    def __init__(self, log: Callable[[dict[str, Any]], None], budget: Budget,
                 env: dict[str, str] | None = None, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.models = resolve_models(env)
        self.log, self.budget, self.sleep = log, budget, sleep
        self.client = httpx.Client(transport=transport, timeout=httpx.Timeout(60.0, connect=10.0))

    def close(self) -> None:
        self.client.close()

    def chat(self, role: str, node: str, messages: list[dict[str, Any]], *,
             tools: list[dict[str, Any]] | None = None, json_mode: bool = True,
             max_tokens: int = 1500) -> dict[str, Any]:
        primary = self.models[role]
        fallback = self.models["fallback"]
        try:
            return self._with_retries(primary, node, messages, tools, json_mode, max_tokens)
        except LLMError as exc:
            if exc.outcome not in {"rate_limited", "timeout", "transient"} or fallback == primary:
                raise
            self.log({"kind": "model_fallback", "node": node, "from": primary.model, "to": fallback.model,
                      "because": exc.outcome})
            return self._with_retries(fallback, node, messages, tools, json_mode, max_tokens)

    def _with_retries(self, spec: ModelSpec, node: str, messages: list[dict[str, Any]],
                      tools: list[dict[str, Any]] | None, json_mode: bool, max_tokens: int) -> dict[str, Any]:
        body: dict[str, Any] = {"model": spec.model, "messages": messages, "temperature": 0,
                                "max_completion_tokens": max_tokens}
        if spec.provider == "groq":           # accepted by all three role models (probe, 15 Dec)
            body["reasoning_effort"] = "low"
        if tools:
            body["tools"], body["tool_choice"] = tools, "auto"
        elif json_mode:
            body["response_format"] = {"type": "json_object"}
        last: LLMError | None = None
        for attempt in range(1, MAX_TRANSPORT_RETRIES + 2):
            self.budget.charge_call()
            started = time.monotonic()
            entry: dict[str, Any] = {"kind": "model_call", "node": node, "provider": spec.provider,
                                     "model": spec.model, "attempt": attempt}
            wait = min(2.0 ** (attempt - 1), 8.0) + random.uniform(0, 0.25)
            try:
                response = self.client.post(spec.url, json=body, headers={"Authorization": f"Bearer {spec.key}"},
                                            timeout=max(5.0, min(60.0, self.budget.remaining())))
            except httpx.TimeoutException:
                last = LLMError("timeout", "provider did not answer in time")
            except httpx.TransportError as exc:
                last = LLMError("transient", type(exc).__name__)
            else:
                entry["http_status"] = response.status_code
                entry["rate_limit"] = {h: response.headers[h] for h in RATE_HEADERS if h in response.headers}
                if response.status_code == 200:
                    try:
                        data = response.json()
                        message = data["choices"][0]["message"]
                    except (ValueError, KeyError, IndexError, TypeError):
                        last = LLMError("malformed", "response is not a chat completion")
                    else:
                        usage = data.get("usage") or {}
                        self.budget.tokens += int(usage.get("total_tokens") or 0)
                        self.log({**entry, "status": "ok", "latency_ms": _ms(started),
                                  "usage": {k: usage.get(k) for k in
                                            ("prompt_tokens", "completion_tokens", "total_tokens")}})
                        message.pop("reasoning", None)          # never kept or logged
                        return message
                elif response.status_code == 429:
                    self.budget.rate_limited += 1
                    retry_after = _seconds(response.headers.get("retry-after"))
                    last = LLMError("rate_limited", f"retry-after {retry_after}s")
                    if retry_after is not None and retry_after > MAX_RETRY_AFTER_S:
                        self.log({**entry, "status": "rate_limited", "latency_ms": _ms(started),
                                  "error": "retry-after above 30s, switching model"})
                        raise last
                    wait = retry_after if retry_after is not None else wait
                elif response.status_code in (401, 403):
                    self.log({**entry, "status": "auth", "latency_ms": _ms(started)})
                    raise LLMError("auth", f"{spec.provider} rejected the API key (HTTP {response.status_code})")
                elif response.status_code in (408, 409) or response.status_code >= 500:
                    last = LLMError("transient", f"HTTP {response.status_code}")
                else:
                    code = _error_code(response)
                    outcome = {"json_validate_failed": "malformed", "tool_use_failed": "invalid_tool"}.get(
                        code, "bad_request")
                    self.log({**entry, "status": outcome, "latency_ms": _ms(started), "error": code})
                    raise LLMError(outcome, f"HTTP {response.status_code} {code}")
            self.log({**entry, "status": last.outcome, "latency_ms": _ms(started), "error": str(last)})
            if attempt > MAX_TRANSPORT_RETRIES:
                break
            if wait >= self.budget.remaining() - 2:
                raise BudgetExceeded(f"waiting {wait:.0f}s would pass the run deadline")
            self.sleep(wait)
        assert last is not None
        raise last


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _seconds(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", {}).get("code") or "bad_request")
    except (ValueError, AttributeError):
        return "bad_request"
