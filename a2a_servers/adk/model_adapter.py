"""Google ADK ``LiteLlm`` adapter routing all ADK model calls through ``integrations/llm.py``.

Zero Gemini API keys (``GOOGLE_API_KEY``) or Vertex AI dependencies are required:
every Google ADK agent automatically inherits our AWS Bedrock primary models,
cascading ``LLM_CHAT_FALLBACKS``, local Ollama fallback, shared cooldowns, and
configured timeouts from ``integrations/llm.py`` (see docs/features/a2a_protocol.md).
"""
from __future__ import annotations

import logging
import time
from typing import Any, Literal

import litellm
from google.adk.models.lite_llm import LiteLlm, LiteLLMClient

from config.config import Settings, get_settings
from integrations import llm as llm_gateway

log = logging.getLogger("a2a.adk.model")

ModelTier = Literal["reasoning", "fast", "rag", "translation"]


def resolve_tier_model(tier: ModelTier = "fast", *, settings: Settings | None = None) -> str:
    """Resolve the active primary LiteLLM model ID for a task tier from ``config/config.py``."""
    s = settings or get_settings()
    raw = {
        "reasoning": s.LLM_REASONING_MODEL,
        "fast": s.LLM_FAST_MODEL,
        "rag": s.LLM_RAG_MODEL,
        "translation": s.LLM_TRANSLATION_MODEL,
    }[tier]
    candidates = llm_gateway._parse_model_list(raw)  # noqa: SLF001
    return candidates[0] if candidates else raw.strip()


class BedrockRouterLiteLLMClient(LiteLLMClient):
    """ADK ``LiteLLMClient`` backed by ``integrations/llm.py``'s LiteLLM Router.

    Ensures Google ADK ``LlmAgent`` calls use AWS Bedrock primary + cascading
    Bedrock fallbacks + local Ollama fallback with shared cooldown tracking.
    """

    def __init__(self, *, tier: ModelTier = "fast") -> None:
        """Initialize the client bound to a configured model tier (reasoning, fast, rag, translation)."""
        self.tier = tier

    def _prepare_target(self, requested_model: str) -> tuple[litellm.Router | None, str, set[str], dict[str, str], Settings]:
        """Resolve the LiteLLM Router, normalized model alias, routable set, Ollama targets, and settings."""
        s = get_settings()
        router, routable, task_aliases, ollama_targets, _ = llm_gateway._get_router(s)  # noqa: SLF001
        norm = llm_gateway._normalize_model_id(requested_model or resolve_tier_model(self.tier, settings=s))  # noqa: SLF001
        target = task_aliases.get(norm, norm)
        return router, target, routable, ollama_targets, s

    def _clean_kwargs(self, model: str, tools: Any, kwargs: dict[str, Any], s: Settings) -> dict[str, Any]:
        """Normalize completion kwargs, stripping empty tool lists and applying Ollama-specific overrides."""
        call_kw = dict(kwargs)
        call_kw.setdefault("timeout", s.LLM_TIMEOUT_SECONDS)
        if tools:
            call_kw["tools"] = tools
        # Avoid sending unsupported empty tools list to Bedrock Converse
        elif "tools" in call_kw and not call_kw["tools"]:
            call_kw.pop("tools", None)
        if llm_gateway._is_ollama_model(model):  # noqa: SLF001
            call_kw["timeout"] = s.OLLAMA_TIMEOUT_SECONDS
            if llm_gateway._ollama_thinking_disabled(model):  # noqa: SLF001
                call_kw.setdefault("think", False)
        return call_kw

    def _scrub_response(self, resp: Any) -> Any:
        """Sanitize text content on every choice message in-place via ``guardrails.sanitize_llm_response``."""
        from integrations import guardrails

        try:
            choices = getattr(resp, "choices", None)
            if choices:
                for ch in choices:
                    msg = getattr(ch, "message", None)
                    content = getattr(msg, "content", None)
                    if isinstance(content, str) and content:
                        msg.content = guardrails.sanitize_llm_response(content, stage=f"adk_{self.tier}")
        except Exception:  # noqa: BLE001
            pass
        return resp

    async def acompletion(
        self,
        model: Any,
        messages: Any,
        tools: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Execute an async chat completion through the shared LiteLLM Router with Ollama failover.

        Sanitizes input messages and output responses via guardrails, traces latency/usage/cost
        through ``observability.start_generation``, and falls back to the configured local Ollama
        deployment when a routed cloud model fails.
        """
        from integrations import guardrails, observability

        router, target, routable, ollama_targets, s = self._prepare_target(str(model or ""))
        call_kw = self._clean_kwargs(target, tools, kwargs, s)
        # Apply input guardrails and token budget clamp before dispatching to the model
        if isinstance(messages, list):
            messages, eff_max = guardrails.sanitize_messages_for_llm(
                messages, stage=f"adk_{self.tier}", max_tokens=call_kw.get("max_tokens")
            )
            if eff_max is not None:
                call_kw["max_tokens"] = eff_max

        t0 = time.perf_counter()
        failover_used = False
        stage = f"adk_{self.tier}"
        with observability.start_generation(
            f"llm.{stage}",
            model=target,
            as_type="generation",
            input_data=messages,
            metadata={"framework": "google-adk", "tier": self.tier, "requested_model": target},
            model_parameters={"max_tokens": call_kw.get("max_tokens"), "temperature": call_kw.get("temperature")},
        ) as gen:
            try:
                if router is not None and target in routable:
                    try:
                        resp = self._scrub_response(await router.acompletion(model=target, messages=messages, **call_kw))
                    except Exception as cloud_exc:  # noqa: BLE001
                        # Attempt local Ollama failover when a cloud deployment fails
                        ollama_key = "translation" if self.tier == "translation" else "default"
                        ollama_target = ollama_targets.get(ollama_key)
                        if llm_gateway._is_ollama_model(target) or not ollama_target or ollama_target not in routable:  # noqa: SLF001
                            raise
                        failover_used = True
                        log.warning(
                            "event=adk_llm_ollama_failover tier=%s requested=%s ollama=%s error=%s",
                            self.tier, target, ollama_target, type(cloud_exc).__name__,
                        )
                        ollama_kw = self._clean_kwargs(ollama_target, tools, kwargs, s)
                        try:
                            resp = self._scrub_response(await router.acompletion(model=ollama_target, messages=messages, **ollama_kw))
                        except Exception as ollama_exc:  # noqa: BLE001
                            log.warning("event=adk_llm_ollama_failed ollama=%s error=%s", ollama_target, ollama_exc)
                            raise cloud_exc from ollama_exc
                else:
                    # Direct LiteLLM call for unrouted models, attaching region or Ollama base URL
                    extra: dict[str, Any] = {}
                    if target.startswith("bedrock/") or "/" not in target:
                        extra["aws_region_name"] = s.AWS_REGION_NAME
                    elif llm_gateway._is_ollama_model(target):  # noqa: SLF001
                        api_base = llm_gateway._resolve_ollama_base(s)  # noqa: SLF001
                        if api_base:
                            extra["api_base"] = api_base
                    resp = self._scrub_response(await litellm.acompletion(model=target, messages=messages, **call_kw, **extra))
            except Exception:
                observability.observe_llm(
                    task=stage,
                    model_served=target,
                    outcome="error",
                    failover=failover_used,
                    duration_seconds=time.perf_counter() - t0,
                )
                raise

            # Record token usage, cost, and output preview on the active generation span
            served_model = getattr(resp, "model", None) or target
            usage, cost_usd = observability.extract_usage_and_cost(resp, served_model)
            out_preview = None
            try:
                choices = getattr(resp, "choices", None)
                if choices:
                    out_preview = getattr(getattr(choices[0], "message", None), "content", None)
            except Exception:  # noqa: BLE001
                out_preview = None
            gen.finish_generation(
                served_model=served_model,
                output=out_preview,
                usage=usage,
                cost_usd=cost_usd,
                failover=failover_used,
            )
            observability.observe_llm(
                task=stage,
                model_served=served_model,
                outcome="ok",
                failover=failover_used,
                duration_seconds=time.perf_counter() - t0,
                usage=usage,
                cost_usd=cost_usd,
            )
            return resp

    def completion(
        self,
        model: Any,
        messages: Any,
        tools: Any = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Execute a synchronous chat completion via the LiteLLM Router with Ollama failover.

        Sanitizes input messages before dispatch, scrubs non-streaming responses after completion,
        and falls back to direct ``litellm.completion`` when the target is not in the router.
        """
        from integrations import guardrails

        router, target, routable, ollama_targets, s = self._prepare_target(str(model or ""))
        call_kw = self._clean_kwargs(target, tools, kwargs, s)
        if isinstance(messages, list):
            messages, eff_max = guardrails.sanitize_messages_for_llm(
                messages, stage=f"adk_{self.tier}", max_tokens=call_kw.get("max_tokens")
            )
            if eff_max is not None:
                call_kw["max_tokens"] = eff_max
        if router is not None and target in routable:
            try:
                resp = router.completion(model=target, messages=messages, stream=stream, **call_kw)
                return resp if stream else self._scrub_response(resp)
            except Exception as cloud_exc:  # noqa: BLE001
                ollama_key = "translation" if self.tier == "translation" else "default"
                ollama_target = ollama_targets.get(ollama_key)
                if llm_gateway._is_ollama_model(target) or not ollama_target or ollama_target not in routable:  # noqa: SLF001
                    raise
                ollama_kw = self._clean_kwargs(ollama_target, tools, kwargs, s)
                try:
                    resp = router.completion(model=ollama_target, messages=messages, stream=stream, **ollama_kw)
                    return resp if stream else self._scrub_response(resp)
                except Exception as ollama_exc:  # noqa: BLE001
                    raise cloud_exc from ollama_exc

        extra: dict[str, Any] = {}
        if target.startswith("bedrock/") or "/" not in target:
            extra["aws_region_name"] = s.AWS_REGION_NAME
        resp = litellm.completion(model=target, messages=messages, stream=stream, **call_kw, **extra)
        return resp if stream else self._scrub_response(resp)


def make_adk_model(tier: ModelTier = "fast") -> LiteLlm:
    """Create a Google ADK ``LiteLlm`` model bound to our Bedrock/Ollama LiteLLM Router."""
    model_id = resolve_tier_model(tier)
    return LiteLlm(model=model_id, llm_client=BedrockRouterLiteLLMClient(tier=tier))
