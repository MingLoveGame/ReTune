from __future__ import annotations

from dataclasses import dataclass

from .client import ChatClient
from .dual_llm import extract_json
from .prompts import categorical_recommendation_prompt


@dataclass
class CategoricalRecommendation:
    parameter_name: str
    value: str | None
    reason: str | None = None
    raw: str | None = None


class CategoricalRecommender:
    """LLM-based recommendation for small semantic value spaces."""

    def __init__(self, client: ChatClient) -> None:
        self.client = client

    def recommend(
        self,
        parameter_name: str,
        candidates: list[str],
        workload_context: str,
    ) -> CategoricalRecommendation:
        system, prompt = categorical_recommendation_prompt(parameter_name, candidates, workload_context)
        answer = self.client.chat(system, prompt)
        payload = extract_json(answer) or {}
        value = payload.get("value")
        if value is not None and value not in candidates:
            value = None
        return CategoricalRecommendation(
            parameter_name=parameter_name,
            value=value,
            reason=payload.get("reason"),
            raw=answer,
        )

