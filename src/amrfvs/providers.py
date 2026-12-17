"""One small interface over many AI providers: `llm.complete(system, prompt) -> str`.

Anthropic is called through the official `anthropic` SDK. Every other provider
(OpenAI, Gemini, OpenRouter, DeepSeek, Mistral, Groq, Ollama, any custom endpoint)
is called through the `openai` SDK's Chat Completions API, which they all expose.
"""
from __future__ import annotations

from typing import Callable, Protocol

from .config import Settings, get_ai_key


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    name: str

    def complete(self, system: str, prompt: str) -> str: ...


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

    def complete(self, system: str, prompt: str) -> str:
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
            if self.effort:
                params["output_config"] = {"effort": self.effort}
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


class OpenAICompatLLM:
    def __init__(self, provider: str, model: str, api_key: str | None, base_url: str | None):
        import openai

        self._o = openai
        self.client = openai.OpenAI(api_key=api_key or "not-needed", base_url=base_url or None, timeout=3600.0)
        self.provider = provider
        self.model = model
        self.name = f"{provider}:{model}"

    def complete(self, system: str, prompt: str) -> str:
        o = self._o
        try:
            r = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            )
        except o.AuthenticationError as e:
            raise LLMError(f"{self.provider} rejected the API key (401). Run `amrfvs init` to enter a new one.") from e
        except o.NotFoundError as e:
            raise LLMError(f"{self.provider}: model {self.model!r} not found.") from e
        except o.RateLimitError as e:
            raise LLMError(f"{self.provider} rate limit reached after retries.") from e
        except o.APIStatusError as e:
            raise LLMError(f"{self.provider} API error {e.status_code}: {e.message}") from e
        except o.APIConnectionError as e:
            raise LLMError(f"Could not reach {self.provider}: {e}") from e
        if not r.choices:
            raise LLMError(f"{self.provider} returned no choices.")
        text = r.choices[0].message.content or ""
        if not text.strip():
            raise LLMError(f"Empty response from {self.name} (finish_reason={r.choices[0].finish_reason}).")
        return text


class ScriptedLLM:
    """Test double: returns responses from a function or a list."""

    def __init__(self, responder: Callable[[str, str], str] | list[str]):
        self.name = "scripted"
        self.calls: list[tuple[str, str]] = []
        self._responder = responder

    def complete(self, system: str, prompt: str) -> str:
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
        return OpenAICompatLLM(s.provider, s.model, key, s.resolved_base_url())
    except Exception as e:  # SDK constructors raise when no credentials can be found
        raise LLMError(f"Could not set up {info['label']}: {e}") from e
