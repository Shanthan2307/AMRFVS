"""One small interface over many AI providers: `llm.complete(system, prompt) -> str`.

Anthropic is called through the official `anthropic` SDK. Every other provider
(OpenAI, Gemini, OpenRouter, DeepSeek, Mistral, Groq, Ollama, any custom endpoint)
is called through the `openai` SDK's Chat Completions API, which they all expose.
"""
from __future__ import annotations

import re
import time

from typing import Callable, Protocol

from .config import Settings, get_ai_key


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    name: str

    def complete(self, system: str, prompt: str, think: bool = True) -> str: ...


# Claude models that take adaptive thinking + effort.
_ADAPTIVE_PREFIXES = (
    "claude-opus-5", "claude-fable", "claude-mythos", "claude-sonnet-5", "claude-haiku-5",
    "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-4-6",
)
# Claude models that support the server-side refusal fallback.
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}


class AnthropicLLM:
    def __init__(self, model: str, api_key: str | None = None, effort: str = "high", base_url: str | None = None):
        import anthropic

        self._a = anthropic
        kw: dict = {"timeout": 3600.0}
        if api_key:
            kw["api_key"] = api_key
        if base_url:
            kw["base_url"] = base_url
        self.client = anthropic.Anthropic(**kw)
        self.model = model
        self.effort = effort
        self.name = f"anthropic:{model}"

    def complete(self, system: str, prompt: str, think: bool = True) -> str:
        a = self._a
        params: dict = {
            "model": self.model,
            "max_tokens": 64000,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "cache_control": {"type": "ephemeral"},
        }
        if self.model.startswith(_ADAPTIVE_PREFIXES):
            params["thinking"] = {"type": "adaptive"}
            effort = self.effort if think else "low"
            if effort:
                params["output_config"] = {"effort": effort}
        try:
            if self.model in _FALLBACK_MODELS:
                with self.client.beta.messages.stream(
                    **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
                ) as stream:
                    msg = stream.get_final_message()
            else:
                with self.client.messages.stream(**params) as stream:
                    msg = stream.get_final_message()
        except a.AuthenticationError as e:
            raise LLMError("Anthropic rejected the API key (401). Run `amrfvs init` to enter a new one.") from e
        except a.PermissionDeniedError as e:
            raise LLMError(f"Anthropic: permission denied for model {self.model!r}: {e.message}") from e
        except a.NotFoundError as e:
            raise LLMError(f"Anthropic: model {self.model!r} not found. Change it with `amrfvs config set model ...`.") from e
        except a.RateLimitError as e:
            raise LLMError("Anthropic rate limit reached after retries; try again later.") from e
        except a.APIStatusError as e:
            raise LLMError(f"Anthropic API error {e.status_code}: {e.message}") from e
        except a.APIConnectionError as e:
            raise LLMError(f"Could not reach the Anthropic API: {e}") from e
        except a.CredentialsError as e:
            raise LLMError(
                "No Anthropic credentials found: no key stored by `amrfvs config set-key ai` "
                "(or the keychain refused access), no ANTHROPIC_API_KEY, and no `ant auth login` sign-in."
            ) from e
        except a.AnthropicError as e:
            raise LLMError(f"Anthropic: {e}") from e
        if msg.stop_reason == "refusal":
            raise LLMError("The model declined this request (stop_reason=refusal).")
        text = "".join(getattr(b, "text", "") for b in msg.content if b.type == "text")
        if not text.strip():
            raise LLMError(f"Empty response from {self.model} (stop_reason={msg.stop_reason}).")
        return text


class _ThinkingExhausted(LLMError):
    """The model spent its whole output budget thinking and wrote no answer."""


class OpenAICompatLLM:
    STALL_SECONDS = 300.0
    ATTEMPTS = 3
    # Servers that switch a model's thinking off through its chat template (vLLM-style).
    NO_THINK_PROVIDERS = ("featherless", "custom")

    def __init__(self, provider: str, model: str, api_key: str | None, base_url: str | None,
                 max_tokens: int | None = 32768):
        import openai

        self._o = openai
        # Streamed, with a short gap limit: a connection that goes quiet (e.g. after the laptop
        # slept) fails after STALL_SECONDS instead of hanging for hours.
        self.client = openai.OpenAI(
            api_key=api_key or "not-needed", base_url=base_url or None, max_retries=2,
            timeout=openai.Timeout(connect=30.0, read=self.STALL_SECONDS, write=120.0, pool=60.0),
        )
        try:  # openai >= 3 ships its own HTTP library; older versions use httpx
            import httpx2 as _h
        except ImportError:
            import httpx as _h
        self._transport_error = _h.TransportError
        self.provider = provider
        self.model = model
        self.name = f"{provider}:{model}"
        # Reasoning models spend output tokens thinking before they answer; providers' default
        # limits are often too small. OpenAI's own API takes max_completion_tokens instead.
        self.max_tokens = max_tokens
        self._max_param = "max_completion_tokens" if provider == "openai" else "max_tokens"
        self._can_stop_thinking = provider in self.NO_THINK_PROVIDERS

    def complete(self, system: str, prompt: str, think: bool = True) -> str:
        o = self._o
        last: Exception | None = None
        think = think or not self._can_stop_thinking
        for attempt in range(self.ATTEMPTS):
            try:
                return self._stream_once(system, prompt, think)
            except _ThinkingExhausted:
                if not think:
                    raise
                think = False  # it thought until the budget ran out: ask again without thinking
                continue
            except o.AuthenticationError as e:
                raise LLMError(f"{self.provider} rejected the API key (401). Run `amrfvs init` to enter a new one.") from e
            except o.NotFoundError as e:
                raise LLMError(f"{self.provider}: model {self.model!r} not found.") from e
            except o.RateLimitError as e:
                last = e
            except o.APIStatusError as e:
                if not think and e.status_code == 400 and "chat_template" in str(e.message):
                    self._can_stop_thinking = think = True  # this server does not take the switch
                    continue
                cap = _limit_from_error(e, self.max_tokens) if self.max_tokens else None
                if e.status_code == 400 and cap and cap < self.max_tokens:
                    self.max_tokens = cap  # provider told us its limit: use it and retry now
                    continue
                if e.status_code < 500:
                    raise LLMError(f"{self.provider} API error {e.status_code}: {e.message}") from e
                last = e
            except o.APIConnectionError as e:  # includes timeouts and stalled streams
                last = e
            time.sleep(min(60, 10 * 2 ** attempt))
        raise LLMError(f"{self.name} failed after {self.ATTEMPTS} attempts: {last}") from last

    def _stream_once(self, system: str, prompt: str, think: bool = True) -> str:
        parts: list[str] = []
        finish = None
        try:
            extra: dict = {self._max_param: self.max_tokens} if self.max_tokens else {}
            if not think:
                extra["extra_body"] = {"chat_template_kwargs": {"thinking": False, "enable_thinking": False}}
            stream = self.client.chat.completions.create(
                model=self.model, stream=True, **extra,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            )
            with stream:
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    ch = chunk.choices[0]
                    if ch.delta and ch.delta.content:
                        parts.append(ch.delta.content)
                    finish = ch.finish_reason or finish
        except self._transport_error as e:
            # Raised mid-stream, outside the SDK's own error mapping.
            raise self._o.APIConnectionError(message=f"stream stalled or dropped: {e}", request=None) from e
        text = "".join(parts)
        if not text.strip():
            if finish == "length":
                if think and self._can_stop_thinking:
                    raise _ThinkingExhausted("output budget spent on thinking")
                raise LLMError(
                    f"{self.name} used its whole output budget ({self.max_tokens or 'provider default'} tokens) "
                    "before answering (reasoning models think first). Raise it with "
                    "`amrfvs config set max_output_tokens <n>` or pick a model with a larger output limit.")
            raise LLMError(f"Empty response from {self.name} (finish_reason={finish}).")
        return text


def _limit_from_error(e, requested: int) -> int | None:
    """The provider's output-token maximum from a 'max_tokens too large' error, if it names one:
    the largest number in the message below what we asked for."""
    msg = str(getattr(e, "message", "") or e)
    if "token" not in msg.lower():
        return None
    nums = [int(n) for n in re.findall(r"(?<![\d.])(\d{3,7})(?!\d|\.\d)", msg)]
    below = [n for n in nums if 256 <= n < requested]
    return max(below) if below else None


class ScriptedLLM:
    """Test double: returns responses from a function or a list."""

    def __init__(self, responder: Callable[[str, str], str] | list[str]):
        self.name = "scripted"
        self.calls: list[tuple[str, str]] = []
        self._responder = responder

    def complete(self, system: str, prompt: str, think: bool = True) -> str:
        self.calls.append((system, prompt))
        if callable(self._responder):
            return self._responder(system, prompt)
        if not self._responder:
            raise LLMError("ScriptedLLM ran out of responses")
        return self._responder.pop(0)


def make_llm(s: Settings) -> LLM:
    key, _ = get_ai_key(s)
    info = s.provider_info
    # Anthropic without a stored key falls back to the SDK's own credential lookup
    # (ANTHROPIC_API_KEY or an `ant auth login` sign-in).
    if info.get("key") and not key and info["kind"] != "anthropic":
        raise LLMError(
            f"No API key for {info['label']}. Run `amrfvs init`, or set "
            f"{info.get('env') or 'AMRFVS_AI_API_KEY'} in your environment."
        )
    if not s.model:
        raise LLMError("No model configured. Run `amrfvs config set model <model-name>`.")
    try:
        if info["kind"] == "anthropic":
            return AnthropicLLM(s.model, key, s.effort, s.base_url or None)
        return OpenAICompatLLM(s.provider, s.model, key, s.resolved_base_url(), max_tokens=s.max_output_tokens)
    except Exception as e:  # SDK constructors raise when no credentials can be found
        raise LLMError(f"Could not set up {info['label']}: {e}") from e
