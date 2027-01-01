"""Resume validated generation results without checkpointing exploration or runtime objects."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

from pydantic import BaseModel, Field, OnErrorOmit

from ai_coding_harness.tools.memory import profile_fields

from . import memory_analysis, memory_writer
from .memory_basis import PlanningBasis, PriorMemory
from .memory_draft import VerifiedDocument, _validate_entries
from .memory_increment import change_materials
from .memory_plan import AnalysisPlan, Key, Module, Write, parse_plan
from .memory_requests import _SAFETY
from .memory_schedule import BatchResult, available_documents, merge_batches
from .memory_snapshot import source_tree
from .memory_timeout import MemoryModel


class Seed(BaseModel):
    """Prior results inherited from an unpublished target, including failed identities."""

    documents: tuple[VerifiedDocument, ...]
    modules: dict[str, Module]
    associations: list[tuple[Key, list[str]]]
    failed: list[Key]
    body_dependencies: list[tuple[Key, list[Key]]]

    @classmethod
    def capture(cls, prior):
        return cls(documents=prior.documents, modules=prior.modules,
                   associations=sorted(prior.associations.items()), failed=sorted(prior.failed),
                   body_dependencies=sorted(prior.body_dependencies.items()))

    def restore(self):
        return PriorMemory(self.documents, self.modules, dict(self.associations),
                           frozenset(self.failed), dict(self.body_dependencies))


class Progress(BaseModel):
    commit: str
    seed: Seed | None
    analysis: AnalysisPlan
    batches: dict[str, OnErrorOmit[BatchResult]] = Field(default_factory=dict)
    complete: bool = False


def _signature(ctx, *, legacy_profile=False):
    clients = [ctx.model]
    if isinstance(ctx.model, MemoryModel):
        clients = [ctx.model.client]
        if ctx.model.router:
            clients.append(ctx.model.router.fallback)
    names = []
    for client in clients:
        name = getattr(client, "model_name", None) or getattr(client, "model", None)
        names.append(name if isinstance(name, str) else type(client).__name__)
    instruction, writers = memory_writer._INSTRUCTION, memory_writer.WRITERS
    if legacy_profile:
        # Only the input protocol changed. Saved documents still contain rendered
        # Markdown and must pass the normal commit, source and dependency checks.
        instruction = "只为本批 template 中的编号写中文 Markdown 正文。" + instruction.partition("。")[2]
        writers = {**writers, "foundation": (
            "profile 每行按 - **字段**：值 写技术栈、启动方式、测试 / 构建、已知约定。"
            "directory 写语义目录和入口，overview 写系统架构，modules 写模块职责及依赖。"
        )}
    basis = [
        "repository-generation-v1", names, _SAFETY, memory_analysis._INSTRUCTION,
        instruction, writers, Seed.capture(ctx.prior).model_dump(),
    ]
    return hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()


def _valid_batch(key, result, plan, commit, paths, terms):
    batch = result.batch
    if (result.status != "success" or batch.blocked or not batch.numbers
            or batch.numbers[0] != key or len(batch.numbers) != len(result.documents)):
        return False
    for number, doc in zip(batch.numbers, result.documents, strict=True):
        target = plan.targets.get(number)
        if (not target or target.key != (doc.kind, doc.slug)
                or memory_writer.writer_for(target.key) != batch.writer
                or doc.verified_commit != commit or doc.title != (target.spec.title or "")
                or doc.summary != (target.spec.summary or "") or doc.domain != (target.spec.domain or "")
                or (doc.kind == "profile" and profile_fields(doc.content)[1])):
            return False
    try:
        _validate_entries(result.documents, paths, terms)
    except ValueError:
        return False
    return True


async def _restore(ctx, raw):
    saved = Progress.model_validate_json(raw)
    prior = saved.seed.restore() if saved.seed else ctx.prior
    args = ctx.sandbox, ctx.directory, saved.commit
    paths = set(await source_tree(*args, ctx.terms))
    bases = {doc.verified_commit for doc in prior.documents}
    deltas = await change_materials(*args, bases, ctx.terms) if bases else {}
    basis = PlanningBasis.build(prior, deltas, paths, force=False)
    plan = parse_plan(
        saved.analysis.model_dump_json(), paths=paths, previous=list(prior.documents),
        changes=set().union(*basis.deletion_paths().values()), terms=ctx.terms,
        require_full=basis.require_full,
    )
    basis.validate_actions(dict(plan.analysis.documents.entries()))
    available = available_documents(saved.commit, plan, prior, {})
    _validate_entries(available.values(), paths, ctx.terms)
    valid = {}
    # Rebuild in dependency order. An invalid upstream invalidates its consumers too.
    pending = {
        k: r for k, r in saved.batches.items()
        if _valid_batch(k, r, plan, saved.commit, paths, ctx.terms)
    }
    while pending:
        ready = {
            k for k, r in pending.items()
            if all(plan.targets[n].dependencies <= available.keys() for n in r.batch.numbers)
        }
        if not ready:
            break
        for key in sorted(ready):
            result = pending.pop(key)
            for doc in result.documents:
                if (doc.kind, doc.slug) in available:
                    raise ValueError("恢复记录包含重复文档。")
                available[doc.kind, doc.slug] = doc
            valid[key] = result
    return saved.commit, prior, plan, valid, available


def _advance(prior, plan, available):
    # Keep the original inventory until the next analysis explicitly confirms deletions.
    documents = {(d.kind, d.slug): d for d in prior.documents}
    documents.update(available)
    links = prior.associations.copy()
    dependencies = prior.body_dependencies.copy()
    failed = set()
    for key, op in plan.analysis.documents.entries():
        if isinstance(op, Write):
            if key in available:
                links[key] = op.modules
                dependencies[key] = [(ref.kind, ref.slug) for ref in op.requires_body]
            else:
                failed.add(key)
    return PriorMemory(tuple(documents.values()), plan.analysis.modules, links, frozenset(failed), dependencies)


async def prepare_generation(ctx, commit, force):
    checkpoint = ctx.checkpoint
    prior, plan, results = ctx.prior, None, {}
    if checkpoint:
        raw = await checkpoint.begin(
            commit, _signature(ctx), force=force, legacy_signature=_signature(ctx, legacy_profile=True),
        )
        if raw:
            try:
                old, seed, checked, valid, available = await _restore(ctx, raw)
            except ValueError:
                # An unreadable snapshot or incompatible plan requires fresh analysis.
                pass
            else:
                if old == commit:
                    prior, plan, results = seed, checked, valid
                else:
                    prior = _advance(seed, checked, available)
    if plan is None:
        plan = await memory_analysis.analyze(
            ctx.sandbox, ctx.directory, commit, ctx.model, ctx.settings, ctx.terms,
            prior=prior, force=force, on_rebuild=ctx.on_rebuild,
        )
    if checkpoint:
        saved = Progress(commit=commit, analysis=plan.analysis, batches=results,
                         seed=None if prior is ctx.prior else Seed.capture(prior))
        await checkpoint.update(lambda _: saved.model_dump_json(), point="plan")
    return {"prior": prior, "plan": plan, "batches": results}


async def save_result(checkpoint, result: BatchResult | None = None, *, verified=None):
    def update(raw):
        saved = Progress.model_validate_json(raw)
        if result is None:
            saved.complete = True
        elif result.status == "failed" and verified and len(verified) < len(result.batch.numbers):
            # Use the existing checkpoint format. Persist both parts in a single update;
            # only the successful subset is eligible for normal revalidation on resume.
            good = tuple(n for n in result.batch.numbers if n in verified)
            bad = tuple(n for n in result.batch.numbers if n not in verified)
            saved.batches = merge_batches(saved.batches, {
                good[0]: BatchResult(replace(result.batch, numbers=good), "success", tuple(verified[n] for n in good)),
                bad[0]: BatchResult(replace(result.batch, numbers=bad), "failed", error=result.error),
            })
        else:
            saved.batches = merge_batches(saved.batches, {result.batch.numbers[0]: result})
        return saved.model_dump_json()

    await checkpoint.update(update, point="candidate" if result is None else "batch")
