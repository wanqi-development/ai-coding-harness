"""Unified generation graph. Only validated planning results cross the analysis boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, NotRequired, TypedDict

from langgraph.errors import GraphBubbleUp, NodeCancelledError
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Send

from ai_coding_harness.config import Settings
from ai_coding_harness.tools.memory import normalize_profile_url

from .memory_basis import DocumentLink, PriorMemory, publication_links
from .memory_checkpoint import RepositoryCheckpoint
from .memory_correction import DraftProgress
from .memory_diagnostics import failure_detail
from .memory_draft import VerifiedDocument, VerifiedDraft, validate_documents
from .memory_plan import CheckedPlan, Delete
from .memory_progress import current, node
from .memory_recovery import prepare_generation, save_partial, save_result
from .memory_schedule import (
    BatchResult,
    available_documents,
    merge_batches,
    next_wave,
    upstream_for,
)
from .memory_snapshot import source_tree
from .memory_timeout import is_timeout
from .memory_writer import WRITERS, Batch, write_batch


@dataclass(frozen=True)
class GenerationContext:
    """Per-invocation resources, never checkpoint channels."""

    sandbox: Any
    directory: str
    model: Any
    settings: Settings
    project_url: str = field(kw_only=True)
    terms: tuple[str, ...] = field(default=(), repr=False)
    prior: PriorMemory = field(default_factory=PriorMemory)
    checkpoint: RepositoryCheckpoint | None = None
    on_rebuild: Callable[[], Awaitable[None]] | None = None


class GenerationInput(TypedDict):
    commit: str
    force: NotRequired[bool]


class GenerationOutput(GenerationInput):
    plan: CheckedPlan
    batches: Annotated[dict[str, BatchResult], merge_batches]
    draft: VerifiedDraft | None
    links: list[DocumentLink]


@dataclass(frozen=True)
class Job:
    batch: Batch
    upstream: tuple[VerifiedDocument, ...]


class GenerationState(GenerationOutput):
    wave: list[Job]
    prior: PriorMemory


async def analyze_repository(
    state: GenerationInput, runtime: Runtime[GenerationContext],
):
    with node("analysis"):
        progress = current.get()
        if progress:
            progress.send("running")
        result = await prepare_generation(runtime.context, state["commit"], state.get("force", False))
        if result["plan"].analysis.scope == "full" and runtime.context.on_rebuild:
            await runtime.context.on_rebuild()
        if progress:
            progress.planned(result["plan"], result["batches"])
        return result


def schedule(state: GenerationState, runtime: Runtime[GenerationContext]):
    ctx = replace(runtime.context, prior=state["prior"])
    commit, plan, results = state["commit"], state["plan"], state["batches"]
    available = available_documents(commit, plan, ctx.prior, results)
    wave = next_wave(ctx, commit, plan, results, available)
    return {"wave": [
        Job(batch, () if batch.blocked else upstream_for(plan, batch.numbers, available))
        for batch in wave
    ]}


def dispatch(state: GenerationState):
    if not state["wave"]:
        return "merge"
    return [
        Send(job.batch.writer, {"commit": state["commit"], "plan": state["plan"],
                                "prior": state["prior"], "job": job})
        for job in state["wave"]
    ]


async def generate_batch(state, runtime: Runtime[GenerationContext]):
    batch = state["job"].batch
    with node(batch.writer, batch.numbers[0]):
        progress = current.get()
        if progress and not batch.blocked:
            progress.send("running", size=len(batch.numbers))
        result = await _write(state, runtime, progress)
        if progress:
            progress.batch(result)
        return {"batches": {batch.numbers[0]: result}}


async def _write(state, runtime, progress):
    job = state["job"]
    batch = job.batch
    draft = DraftProgress(batch.numbers[0])
    checkpoint = runtime.context.checkpoint
    saving = False

    async def persist():
        nonlocal saving
        if checkpoint:
            saving = True
            await save_partial(checkpoint, batch, draft)
            saving = False

    if batch.blocked:
        result = BatchResult(batch, "blocked")
    else:
        try:
            docs = await write_batch(
                replace(runtime.context, prior=state["prior"]), state["commit"],
                state["plan"], batch, job.upstream, draft, persist,
            )
            result = BatchResult(batch, "success", docs)
        except (GraphBubbleUp, NodeCancelledError):
            raise
        # Model providers use different exception types. Isolate failures at the batch boundary.
        except Exception as exc:
            if saving:
                raise
            draft.abort(batch.numbers, exc)
            if progress:
                progress.failure(exc)
                progress.timed_out |= is_timeout(exc)
            result = BatchResult(batch, "failed", tuple(draft.verified.values()), error=failure_detail(exc))
    if checkpoint:
        await save_result(checkpoint, result, draft=draft)
    return result


async def merge(state: GenerationState, runtime: Runtime[GenerationContext]):
    with node("merge"):
        return await _merge(state, replace(runtime.context, prior=state["prior"]))


async def _merge(state, ctx):
    commit, plan, results = state["commit"], state["plan"], state["batches"]
    if any(result.status != "success" for result in results.values()):
        return {"draft": None}
    if progress := current.get():
        progress.send("validating")
    available = available_documents(commit, plan, ctx.prior, results)
    expected = [key for key, op in plan.analysis.documents.entries() if not isinstance(op, Delete)]
    if set(expected) != available.keys():
        raise ValueError("出稿结果与最终文档清单不一致。")
    ordered = []
    for key in expected:
        doc = available[key]
        if doc.kind == "profile":
            content = normalize_profile_url(doc.content, ctx.project_url)
            doc = doc.model_copy(update={"content": content})
        ordered.append(doc)
    paths = await source_tree(ctx.sandbox, ctx.directory, commit, ctx.terms)
    draft = VerifiedDraft(documents=validate_documents(ordered, paths, ctx.terms))
    if ctx.checkpoint:
        await save_result(ctx.checkpoint)
    links = publication_links(plan, ctx.prior)
    if progress:
        progress.send("validated")
    return {"draft": draft, "links": links}


def build_generation_graph():
    graph = StateGraph(
        GenerationState, input_schema=GenerationInput, output_schema=GenerationOutput,
        context_schema=GenerationContext,
    )
    graph.add_node("analyze", analyze_repository)
    graph.add_node("schedule", schedule)
    graph.add_node("merge", merge)
    graph.add_edge(START, "analyze")
    graph.add_edge("analyze", "schedule")
    graph.add_conditional_edges("schedule", dispatch, [*WRITERS, "merge"])
    for name in WRITERS:
        graph.add_node(name, generate_batch)
        graph.add_edge(name, "schedule")
    graph.add_edge("merge", END)
    # A chain of 40 individual drafts requires two supersteps per document.
    return graph.compile(name="repository_memory").with_config(recursion_limit=90)
