"""Structured trace of an agent run: the observability layer's raw material.

One `RunTrace` per run, one `TurnTrace` per model call, one `ToolCallTrace`
per tool call inside a turn. Everything is plain JSON (`model_dump_json`), so
increment 10 can aggregate latency, tokens and tool error rates without
touching the loop.

`agent` is recorded on the run and on every turn from the start: a single
agent is just a run where it is always the same name, and a multi-agent run
is the same structure with the name changing at agent boundaries.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field

from meridian.pricing import cost_usd

TRACE_SCHEMA_VERSION = 1

# How a tool call failed. "tool_error": the tool rejected the call (bad
# arguments, unknown service, ...) with a message written for the model.
# "internal_error": the tool raised something it was not meant to; a bug,
# reported to the model as a generic failure and kept in full here.
ErrorKind = Literal["tool_error", "internal_error"]

FailureReason = Literal["api_error", "no_report", "invalid_report", "max_iterations", "unexpected_stop"]


class ToolCallTrace(BaseModel):
    tool_use_id: str
    name: str
    arguments: Any  # exactly what the model sent, even if malformed
    result: str  # exactly what the model was shown (JSON text)
    is_error: bool
    error_kind: ErrorKind | None = None
    error_detail: str | None = None  # traceback for internal errors; never sent to the model
    duration_ms: float


class TurnTrace(BaseModel):
    index: int
    agent: str
    duration_ms: float  # the model call only
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    stop_reason: str | None
    text: str = ""  # the model's prose this turn
    tool_calls: list[ToolCallTrace] = Field(default_factory=list)
    forced_tool: str | None = None  # set when tool_choice forced a specific tool
    notes: list[str] = Field(default_factory=list)  # loop interventions: nudges, truncation, ...
    error: str | None = None  # set when the model call itself failed


class RunTrace(BaseModel):
    schema_version: int = TRACE_SCHEMA_VERSION
    run_id: str
    agent: str
    incident_id: str | None
    model: str
    system_prompt_sha: str  # short hash: attributes behaviour changes to prompt changes
    tool_names: list[str]
    task: str  # the first user message
    started_at: datetime
    duration_ms: float = 0.0
    status: Literal["completed", "failed"] = "failed"
    failure_reason: FailureReason | None = None
    turns: list[TurnTrace] = Field(default_factory=list)

    @computed_field
    @property
    def input_tokens(self) -> int:
        return sum(t.input_tokens for t in self.turns)

    @computed_field
    @property
    def output_tokens(self) -> int:
        return sum(t.output_tokens for t in self.turns)

    @computed_field
    @property
    def cache_read_tokens(self) -> int:
        return sum(t.cache_read_tokens for t in self.turns)

    @computed_field
    @property
    def cache_creation_tokens(self) -> int:
        return sum(t.cache_creation_tokens for t in self.turns)

    @computed_field
    @property
    def model_latency_ms(self) -> float:
        return round(sum(t.duration_ms for t in self.turns), 3)

    @computed_field
    @property
    def tool_latency_ms(self) -> float:
        return round(sum(c.duration_ms for t in self.turns for c in t.tool_calls), 3)

    @computed_field
    @property
    def cost_usd(self) -> float | None:
        """At list price for `model`; None when the model has no listed price."""
        return self.cost_at(self.model)

    def cost_at(self, model: str) -> float | None:
        return cost_usd(model, self.input_tokens, self.output_tokens, self.cache_read_tokens, self.cache_creation_tokens)

    @computed_field
    @property
    def model_calls(self) -> int:
        return len(self.turns)

    @computed_field
    @property
    def tool_calls(self) -> int:
        return sum(len(t.tool_calls) for t in self.turns)

    @computed_field
    @property
    def tool_errors(self) -> int:
        return sum(1 for t in self.turns for c in t.tool_calls if c.is_error)

    def calls(self, name: str | None = None) -> list[ToolCallTrace]:
        return [c for t in self.turns for c in t.tool_calls if name is None or c.name == name]


# ----------------------------------------------------------- multi-agent runs
#
# A multi-agent run is several RunTraces (one per agent, each with its own
# tool list, turns and tool calls, exactly as above) joined by HandoffTraces:
# what each agent passed on, to whom, validated against which schema.

HandoffSource = Literal["agent", "system_fallback"]


class HandoffTrace(BaseModel):
    from_agent: str
    to_agent: str  # "output" for the final packet
    schema_name: str
    source: HandoffSource  # "system_fallback": the pipeline wrote it because the agent failed
    valid: bool
    payload: dict[str, Any] | None  # exactly the JSON the receiving agent is shown
    error: str | None = None


class PipelineTrace(BaseModel):
    schema_version: int = TRACE_SCHEMA_VERSION
    run_id: str
    architecture: Literal["multi-agent"] = "multi-agent"
    incident_id: str | None
    model: str
    started_at: datetime
    duration_ms: float = 0.0
    status: Literal["completed", "partial", "failed"] = "failed"
    path: list[str] = Field(default_factory=list)  # graph nodes in the order they ran
    failures: list[str] = Field(default_factory=list)  # "agent: reason"
    agents: list[RunTrace] = Field(default_factory=list)
    handoffs: list[HandoffTrace] = Field(default_factory=list)

    # The same totals a single-agent RunTrace exposes, so the two
    # architectures are compared on identical fields.
    @computed_field
    @property
    def input_tokens(self) -> int:
        return sum(a.input_tokens for a in self.agents)

    @computed_field
    @property
    def output_tokens(self) -> int:
        return sum(a.output_tokens for a in self.agents)

    @computed_field
    @property
    def model_calls(self) -> int:
        return sum(a.model_calls for a in self.agents)

    @computed_field
    @property
    def tool_calls(self) -> int:
        return sum(a.tool_calls for a in self.agents)

    @computed_field
    @property
    def tool_errors(self) -> int:
        return sum(a.tool_errors for a in self.agents)

    @computed_field
    @property
    def cost_usd(self) -> float | None:
        costs = [a.cost_usd for a in self.agents]
        return None if None in costs else sum(costs)

    def agent(self, name: str) -> RunTrace | None:
        return next((a for a in self.agents if a.agent == name), None)

    def calls(self, name: str | None = None) -> list[ToolCallTrace]:
        return [c for a in self.agents for c in a.calls(name)]
