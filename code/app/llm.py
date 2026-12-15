from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx


class JsonModel(Protocol):
    def complete(
        self, operation: str, system: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...


class ModelError(RuntimeError):
    pass


class TransientModelError(ModelError):
    pass


class OpenAICompatibleModels:
    def __init__(self, trace: Callable[[dict[str, Any]], None]):
        self.trace = trace
        self.providers = self._configured_providers()
        if not self.providers:
            raise ModelError(
                "No model provider configured; set GEMINI_API_KEY or GROQ_API_KEY in code/.env"
            )

    @staticmethod
    def _configured_providers() -> list[tuple[str, str, str, str]]:
        providers: list[tuple[str, str, str, str]] = []
        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
        gemini_base = os.environ.get("GEMINI_BASE_URL", "").strip().rstrip("/")
        if gemini_key and gemini_base:
            providers.append((
                "gemini",
                f"{gemini_base}/v1beta/openai/chat/completions",
                gemini_key,
                "gemini-3.1-flash-lite",
            ))
        groq_key = os.environ.get("GROQ_API_KEY", "").strip()
        groq_base = os.environ.get("GROQ_BASE_URL", "").strip().rstrip("/")
        if groq_key and groq_base:
            providers.append((
                "groq",
                f"{groq_base}/openai/v1/chat/completions",
                groq_key,
                "openai/gpt-oss-120b",
            ))
        return providers

    def complete(
        self, operation: str, system: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        preferred = "groq" if operation.startswith("specialist.") else "gemini"
        ordered = sorted(self.providers, key=lambda provider: provider[0] != preferred)
        for provider_index, (name, url, key, model) in enumerate(ordered):
            for attempt in range(2):
                started = time.monotonic()
                try:
                    response = httpx.post(
                        url,
                        headers={"Authorization": f"Bearer {key}"},
                        json={
                            "model": model,
                            "temperature": 0,
                            "response_format": {"type": "json_object"},
                            "messages": [
                                {"role": "system", "content": system},
                                {
                                    "role": "user",
                                    "content": json.dumps(payload, ensure_ascii=True),
                                },
                            ],
                        },
                        timeout=httpx.Timeout(30.0, connect=8.0),
                    )
                    if response.status_code in {408, 425, 429} or response.status_code >= 500:
                        raise TransientModelError(
                            f"transient HTTP status {response.status_code}"
                        )
                    if response.status_code >= 400:
                        raise ModelError(f"model provider returned HTTP {response.status_code}")
                    data = response.json()
                    content = data["choices"][0]["message"]["content"]
                    result = json.loads(content)
                    if not isinstance(result, dict):
                        raise ModelError("model returned JSON that is not an object")
                    usage = data.get("usage") or {}
                    self.trace({
                        "kind": "model",
                        "operation": operation,
                        "provider": name,
                        "model": model,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        "input_tokens": usage.get("prompt_tokens"),
                        "output_tokens": usage.get("completion_tokens"),
                        "attempt": attempt + 1,
                    })
                    return result
                except TransientModelError as exc:
                    last_error = exc
                    self.trace({
                        "kind": "model",
                        "operation": operation,
                        "provider": name,
                        "model": model,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        "input_tokens": None,
                        "output_tokens": None,
                        "attempt": attempt + 1,
                        "error": str(exc),
                    })
                    if attempt == 0:
                        time.sleep(0.35)
                except httpx.TransportError as exc:
                    last_error = TransientModelError("model provider transport failure")
                    self.trace({
                        "kind": "model",
                        "operation": operation,
                        "provider": name,
                        "model": model,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        "input_tokens": None,
                        "output_tokens": None,
                        "attempt": attempt + 1,
                        "error": type(exc).__name__,
                    })
                    if attempt == 0:
                        time.sleep(0.35)
                except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                    self.trace({
                        "kind": "model",
                        "operation": operation,
                        "provider": name,
                        "model": model,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        "input_tokens": None,
                        "output_tokens": None,
                        "attempt": attempt + 1,
                        "error": type(exc).__name__,
                    })
                    raise ModelError("model provider returned a malformed JSON response") from exc
                except ModelError as exc:
                    self.trace({
                        "kind": "model",
                        "operation": operation,
                        "provider": name,
                        "model": model,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        "input_tokens": None,
                        "output_tokens": None,
                        "attempt": attempt + 1,
                        "error": str(exc),
                    })
                    raise
            if provider_index + 1 < len(ordered):
                continue
        raise ModelError(f"configured model providers failed transiently: {last_error}")
