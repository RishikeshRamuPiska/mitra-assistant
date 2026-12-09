"""The chat models the benchmark compares (docs/MODEL_BENCHMARK_PLAN.md §1), the ones that play the customer or
judge (§11), and how each is called."""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass

from openai import AsyncOpenAI

from agentic.agents.assistant import agent
from agentic.core.config import settings

# OpenAI's reasoning models think before they answer; a turn of the customer or a verdict can take far longer than
# the agent's 15-second chat timeout.
_OPENAI_TIMEOUT_S = 120


@dataclass(frozen=True)
class Model:
    id: str
    endpoint: str  # Sarvam's own models answer on /v1, the open-weight ones only on /v2 (plan step 0); OpenAI: /v1
    reasoning_effort: str | None = None  # None goes out as JSON null: thinking off, or as low as the model goes
    # "sarvam": Chat Completions on api.sarvam.ai. "openai": the Responses API on api.openai.com, never a
    # candidate (a customer or the judge only), with the openai.api-key setting.
    provider: str = "sarvam"

    @property
    def price(self) -> tuple[float, float, float]:
        """₹ per million tokens (input, cached input, output), from pricing.inr-per-million: one list
        for the service and the evals."""
        try:
            return settings.model_prices[self.id]
        except KeyError:
            raise RuntimeError(f"no price for {self.id}: add it to pricing.inr-per-million") from None

    def cost_inr(self, input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
        """What one call cost: cached input at its own price, reasoning tokens counted as output."""
        price_in, price_cached, price_out = self.price
        return ((input_tokens - cached_tokens) * price_in + cached_tokens * price_cached
                + output_tokens * price_out) / 1e6


MODELS = {m.id: m for m in (
    Model("sarvam-105b", "v1"),
    Model("sarvam-105b-conversations", "v1"),
    Model("glm5.3-flash", "v2"),  # null still thinks for 5-15 tokens; "none" is a 400
    Model("deepseekv4.1-flash-1017", "v2"),
    Model("gemma4", "v2"),
)}

# OpenAI's, from outside every candidate's family: an OpenAI customer lets glm5.3-flash into the task rounds,
# which glm5.3 as the customer keeps out (plan §11). GPT-6.1 Sol takes low, medium (default), high, xhigh and max;
# GPT-6.1 Terra (half the price) also none (developers.openai.com model pages, 2026-11-23).
OPENAI_CUSTOMERS = {m.id: m for m in (
    Model("gpt-6.1-sol", "v1", "low", provider="openai"),
    Model("gpt-6.1-terra", "v1", "low", provider="openai"),
)}

# Who can play the customer in a goal-based task (plan §4): never a candidate in the same run, or it favours
# its own style. glm5.3 is too costly to be a candidate but caught Mitra's mistakes and held a budget where
# gemma4 quit at once (2026-11-16 probe); its sibling glm5.3-flash stays out of those runs.
CUSTOMERS = {m.id: m for m in (
    Model("glm5.3", "v2"),  # null still thinks for 16-35 tokens, like glm5.3-flash
    *OPENAI_CUSTOMERS.values(),
    *MODELS.values(),
)}

# Who reads each conversation and judges what the rules can't (evals/graders/judge.py, plan §11): an OpenAI model,
# so never a candidate, and never the customer of the same run. GPT-6.2 Sol rejects reasoning effort "none".
JUDGES = {m.id: m for m in (
    Model("gpt-6.2-sol", "v1", "low", provider="openai"),
    Model("gpt-6.1-sol", "v1", "low", provider="openai"),
    Model("gpt-6.1-terra", "v1", "low", provider="openai"),  # half the price, if it agrees as well (Q19)
)}


def client(model: Model, max_retries: int = 1) -> AsyncOpenAI:
    """An API client for this model's provider and endpoint."""
    if model.provider == "openai":
        if not settings.openai_api_key:
            raise RuntimeError(f"{model.id} needs openai.api-key (OPENAI_API_KEY in .env)")
        return AsyncOpenAI(api_key=settings.openai_api_key, base_url=f"https://api.openai.com/{model.endpoint}",
                           timeout=_OPENAI_TIMEOUT_S, max_retries=max_retries)
    # Same client settings as core/llm.py, on the model's own endpoint.
    return AsyncOpenAI(api_key=settings.sarvam_api_key, base_url=f"https://api.sarvam.ai/{model.endpoint}",
                       default_headers={"api-subscription-key": settings.sarvam_api_key},
                       timeout=settings.chat_timeout_seconds, max_retries=max_retries)


def use(model: Model) -> AsyncOpenAI:
    """A client for this candidate, with the agent set to its reasoning setting (this process only)."""
    model.price  # noqa: B018 -- fail before the run, not after it, when the model has no price
    agent.settings = dataclasses.replace(agent.settings, reasoning_effort=model.reasoning_effort)
    return client(model)
