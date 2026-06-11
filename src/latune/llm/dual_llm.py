from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .client import ChatClient
from .prompts import admin_verification_prompt, maven_parameter_prompt


@dataclass
class DualLLMSelector:
    maven: ChatClient
    admin: ChatClient
    max_rounds: int = 3

    def analyze_parameter(
        self,
        parameter_name: str,
        source_context: str,
        official_context: str = "",
        hardware_context: str = "",
    ) -> dict:
        system, prompt = maven_parameter_prompt(parameter_name, source_context, hardware_context)
        maven_answer = self.maven.chat(system, prompt)
        for round_id in range(self.max_rounds):
            admin_system, admin_prompt = admin_verification_prompt(parameter_name, maven_answer, official_context)
            admin_answer = self.admin.chat(admin_system, admin_prompt)
            admin_json = extract_json(admin_answer) or {}
            if admin_json.get("Judgment") is True:
                result = extract_json(maven_answer) or {"raw": maven_answer}
                result["verified"] = True
                result["verification_round"] = round_id
                return result
            suggestion = admin_json.get("Suggestion") or admin_answer
            maven_answer = self.maven.chat(system, prompt + "\n\nRevise using this verifier feedback:\n" + suggestion)
        result = extract_json(maven_answer) or {"raw": maven_answer}
        result["verified"] = False
        result["verification_round"] = self.max_rounds
        return result


def extract_json(content: str) -> dict | None:
    match = re.search(r"\{.*\}", content, flags=re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None

