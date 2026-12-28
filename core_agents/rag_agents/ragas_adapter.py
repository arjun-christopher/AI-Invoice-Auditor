"""Connects RAGAS metrics to our own LLM gateway (LiteLLM -> Bedrock).

RAGAS 0.4 metrics need an "instructor" LLM (structured output) and, for
answer relevancy, an embeddings model. Instead of pulling in extra client
libraries, these two small adapters reuse integrations/llm.py: the prompt asks
for JSON matching the metric's Pydantic schema, and the reply is validated
with that schema (one retry on bad JSON).
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from ragas.embeddings.base import BaseRagasEmbedding
from ragas.llms.base import InstructorBaseRagasLLM

from config import prompts
from integrations import llm

T = TypeVar("T", bound=BaseModel)


class GatewayRagasLLM(InstructorBaseRagasLLM):
    """Adapter exposing ``integrations.llm`` as a structured-output RAGAS judge LLM."""

    def __init__(self, model: str) -> None:
        """Initialize the adapter with the gateway model name to invoke."""
        self.model = model

    def generate(self, prompt: str, response_model: type[T]) -> T:
        """Generate and validate a JSON response matching ``response_model``.

        Appends the Pydantic JSON schema to ``prompt``, calls ``llm.complete_json``,
        and retries once with the validation error if JSON parsing or schema
        validation fails. Raises ``llm.LLMOutputError`` after two failed attempts.
        """
        schema = json.dumps(response_model.model_json_schema())
        system = prompts.persona("reflection_judge")
        full = (f"{prompt}\n\nReturn ONLY a JSON object that matches this JSON schema "
                f"(no prose, no markdown):\n{schema}")
        last: Exception | None = None
        for _ in range(2):
            try:
                return response_model.model_validate(
                    llm.complete_json(full, model=self.model, system=system, max_tokens=2048))
            except (llm.LLMOutputError, ValidationError) as exc:
                last = exc
                full += f"\n\nYour previous answer was invalid: {exc}. Return valid JSON only."
        raise llm.LLMOutputError(f"RAGAS judge output invalid: {last}")

    async def agenerate(self, prompt: str, response_model: type[T]) -> T:
        """Asynchronously execute ``generate`` in a background thread."""
        return await asyncio.to_thread(self.generate, prompt, response_model)


class GatewayRagasEmbeddings(BaseRagasEmbedding):
    """Adapter exposing ``integrations.llm.embed`` to RAGAS embedding-based metrics."""

    def __init__(self) -> None:
        """Initialize the base RAGAS embedding interface."""
        super().__init__()

    def embed_text(self, text: str, **kwargs: Any) -> list[float]:
        """Compute and return the evaluation embedding vector for a single string."""
        return llm.embed([text], input_type="eval")[0]

    async def aembed_text(self, text: str, **kwargs: Any) -> list[float]:
        """Asynchronously compute the embedding vector for a single string."""
        return await asyncio.to_thread(self.embed_text, text)

    def embed_texts(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        """Compute and return evaluation embedding vectors for a batch of strings."""
        return llm.embed(list(texts), input_type="eval")

    async def aembed_texts(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        """Asynchronously compute embedding vectors for a batch of strings."""
        return await asyncio.to_thread(self.embed_texts, texts)
