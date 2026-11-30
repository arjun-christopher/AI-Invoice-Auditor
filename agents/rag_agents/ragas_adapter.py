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
    def __init__(self, model: str) -> None:
        self.model = model

    def generate(self, prompt: str, response_model: type[T]) -> T:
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
        return await asyncio.to_thread(self.generate, prompt, response_model)


class GatewayRagasEmbeddings(BaseRagasEmbedding):
    def __init__(self) -> None:
        super().__init__()

    def embed_text(self, text: str, **kwargs: Any) -> list[float]:
        return llm.embed([text], input_type="eval")[0]

    async def aembed_text(self, text: str, **kwargs: Any) -> list[float]:
        return await asyncio.to_thread(self.embed_text, text)

    def embed_texts(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        return llm.embed(list(texts), input_type="eval")

    async def aembed_texts(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        return await asyncio.to_thread(self.embed_texts, texts)
