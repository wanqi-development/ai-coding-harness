"""Unified generation graph. Only validated planning results cross the analysis boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from ai_coding_harness.config import Settings

from .memory_analysis import analyze
from .memory_basis import PriorMemory
from .memory_plan import CheckedPlan


@dataclass(frozen=True)
class GenerationContext:
    """Per-invocation resources, never checkpoint channels."""

    sandbox: Any
    directory: str
    model: Any
    settings: Settings
    terms: tuple[str, ...] = field(default=(), repr=False)
    prior: PriorMemory = field(default_factory=PriorMemory)


class GenerationInput(TypedDict):
    commit: str
    force: NotRequired[bool]


class GenerationState(GenerationInput):
    plan: CheckedPlan


async def analyze_repository(
    state: GenerationInput, runtime: Runtime[GenerationContext],
) -> dict[str, CheckedPlan]:
    ctx = runtime.context
    plan = await analyze(
        ctx.sandbox, ctx.directory, state["commit"], ctx.model, ctx.settings, ctx.terms,
        prior=ctx.prior, force=state.get("force", False),
    )
    return {"plan": plan}


def build_generation_graph():
    graph = StateGraph(GenerationState, input_schema=GenerationInput, context_schema=GenerationContext)
    graph.add_node("analyze", analyze_repository)
    graph.add_edge(START, "analyze")
    graph.add_edge("analyze", END)
    return graph.compile(name="repository_memory")
