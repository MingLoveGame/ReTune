from __future__ import annotations

import textwrap


def maven_parameter_prompt(parameter_name: str, source_context: str, hardware_context: str = "") -> tuple[str, str]:
    system = (
        "You are LLM-Maven in LaTune. Select and describe file-system tuning "
        "parameters from source code, workload context, and hardware context."
    )
    prompt = textwrap.dedent(
        f"""
        Task:
        Analyze one parameter and infer whether it should be selected for tuning.

        Parameter:
        {parameter_name}

        Hardware context:
        {hardware_context or "unknown"}

        Source/document context:
        {source_context}

        Return JSON only:
        {{
          "param_name": "{parameter_name}",
          "param_info": null,
          "importance": 0,
          "param_type": "numeric or categorical",
          "dependence": null,
          "suggested_values": null,
          "min_value": null,
          "max_value": null
        }}
        """
    ).strip()
    return system, prompt


def admin_verification_prompt(parameter_name: str, maven_answer: str, official_context: str = "") -> tuple[str, str]:
    system = (
        "You are LLM-Admin in LaTune. Verify Maven's tuning suggestion against "
        "official parameter documentation and safety constraints."
    )
    prompt = textwrap.dedent(
        f"""
        Parameter:
        {parameter_name}

        Official/context information:
        {official_context or "unknown"}

        Maven answer:
        {maven_answer}

        Return JSON only:
        {{
          "Judgment": true,
          "Suggestion": null
        }}
        """
    ).strip()
    return system, prompt


def categorical_recommendation_prompt(parameter_name: str, candidates: list[str], workload_context: str) -> tuple[str, str]:
    system = "You are LLM-Maven in LaTune. Recommend categorical file-system parameter values."
    prompt = textwrap.dedent(
        f"""
        Parameter:
        {parameter_name}

        Candidate values:
        {candidates}

        Workload context:
        {workload_context}

        Return JSON only:
        {{
          "param_name": "{parameter_name}",
          "value": null,
          "reason": null
        }}
        """
    ).strip()
    return system, prompt

