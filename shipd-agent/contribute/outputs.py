"""Structured results each authoring stage returns, and their JSON Schemas.

The coding-agent CLIs enforce these schemas on the final message
(``claude --json-schema``, ``codex --output-schema``). Pydantic then validates
the result again, since the CLIs only see the strict subset of the schema.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16_000)]
Evidence = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Idea(Strict):
    title: Short
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    behaviours: Annotated[list[Short], Field(min_length=1, max_length=7)]
    subsystems: Annotated[list[Short], Field(min_length=1, max_length=12)]
    difficulty: Literal[1, 2, 3, 4, 5]
    difficulty_rationale: Evidence
    test_strategy: Evidence
    search_terms: Annotated[list[Short], Field(min_length=1, max_length=6)]
    risks: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class IdeateOutput(Strict):
    ideas: Annotated[list[Idea], Field(min_length=1, max_length=8)]


class PlanOutput(Strict):
    title: Short
    description: Text


class EnvironmentOutput(Strict):
    dockerfile: Text
    environment: Text


class TestsOutput(Strict):
    summary: Evidence
    base_exclusions: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]


class SolutionOutput(Strict):
    approach: Text


class Band(Strict):
    score: Literal[1, 2, 3]
    evidence: Evidence


class Assessment(Strict):
    problem: Band
    tests: Band
    solution: Band
    difficulty: Band
    upstream_overlap: Literal["clear", "possible", "confirmed"]
    upstream_evidence: Evidence

    def receipt(self, reviewer: str) -> dict[str, Any]:
        bands = (self.problem, self.tests, self.solution)
        approved = (
            all(band.score == 3 for band in bands)
            and self.difficulty.score >= 2
            and self.upstream_overlap == "clear"
        )
        warnings = []
        if self.difficulty.score == 2:
            warnings.append("Difficulty is uncertain: run the Quick Check before buying the Full Evaluation.")
        return {
            **self.model_dump(), "reviewer": reviewer, "warnings": warnings,
            "verdict": "approve" if approved else "request_changes",
        }


OUTPUTS: dict[str, type[Strict]] = {
    "ideate": IdeateOutput,
    "plan": PlanOutput,
    "environment": EnvironmentOutput,
    "tests": TestsOutput,
    "solution": SolutionOutput,
    "review": Assessment,
}

# Keywords outside the strict structured-output subset. Pydantic still checks them.
_UNSUPPORTED = ("minLength", "maxLength", "minItems", "maxItems", "title", "default", "pattern")


def strict_schema(model: type[BaseModel]) -> dict:
    """The model's schema with every property required and no extra keys."""
    schema = copy.deepcopy(model.model_json_schema())

    # Visit schema positions only: a "properties" map is keyed by field names,
    # and a field may be called "title".
    def visit(node: Any) -> None:
        if isinstance(node, list):
            for value in node:
                visit(value)
            return
        if not isinstance(node, dict):
            return
        for key in _UNSUPPORTED:
            node.pop(key, None)
        if "properties" in node:
            node["required"] = list(node["properties"])
            node["additionalProperties"] = False
            for value in node["properties"].values():
                visit(value)
        for value in node.get("$defs", {}).values():
            visit(value)
        for key in ("items", "anyOf", "allOf", "oneOf", "prefixItems"):
            if key in node:
                visit(node[key])

    visit(schema)
    return schema


def parse_json(text: str) -> dict:
    """The JSON object a model returned, tolerating prose or a fence around it.

    The last top-level object wins, since agents explain their work first.
    """
    cleaned = text.strip()
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        return value
    decoder = json.JSONDecoder()
    found = None
    index = 0
    while (index := cleaned.find("{", index)) != -1:
        try:
            value, end = decoder.raw_decode(cleaned, index)
        except json.JSONDecodeError:
            index += 1
            continue
        if isinstance(value, dict):
            found = value
        index = end
    if found is None:
        raise ValueError("The provider did not return a JSON object.")
    return found


def describe(stage: str) -> str:
    """A compact field list for prompts, for providers without schema enforcement."""
    schema = strict_schema(OUTPUTS[stage])
    return re.sub(r"\s+", " ", json.dumps(schema))
