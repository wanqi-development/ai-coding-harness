"""Dispatch independent memory drafts in bounded waves, merging only verified bodies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .memory_draft import VerifiedDocument
from .memory_plan import CheckedPlan, Key, Reuse
from .memory_writer import Batch, fits_batch, writer_for


@dataclass(frozen=True)
class BatchResult:
    batch: Batch
    status: Literal["success", "failed", "blocked"]
    documents: tuple[VerifiedDocument, ...] = ()
    error: str = ""


def merge_batches(left: dict[str, BatchResult], right: dict[str, BatchResult]):
    if left.keys() & right.keys():
        raise ValueError("出稿批次重复完成。")
    return left | right


def available_documents(commit, plan, prior, results) -> dict[Key, VerifiedDocument]:
    actions = dict(plan.analysis.documents.entries())
    documents = {
        (doc.kind, doc.slug): doc.model_copy(update={"verified_commit": commit})
        for doc in prior.documents if isinstance(actions[doc.kind, doc.slug], Reuse)
    }
    for result in results.values():
        if result.status == "success":
            for doc in result.documents:
                documents[doc.kind, doc.slug] = doc
    return documents


def upstream_for(plan, numbers, available):
    keys = {key for n in numbers for key in plan.targets[n].dependencies}
    return tuple(available[key] for key in sorted(keys))


def next_wave(ctx, commit: str, plan: CheckedPlan, results: dict[str, BatchResult], available):
    completed = {number for r in results.values() for number in r.batch.numbers}
    unavailable = {
        plan.targets[number].key for r in results.values() if r.status != "success"
        for number in r.batch.numbers
    }
    groups = {}
    for number, target in plan.targets.items():
        if number in completed:
            continue
        blocked = bool(target.dependencies & unavailable)
        if not blocked and not target.dependencies <= available.keys():
            continue
        # Never let a dependency of one document block its independent siblings.
        key = writer_for(target.key), target.dependencies, blocked
        groups.setdefault(key, []).append(number)

    wave = []
    for (writer, _, blocked), numbers in groups.items():
        if blocked:
            wave.append(Batch(writer, tuple(numbers), blocked=True))
        else:
            upstream = upstream_for(plan, numbers, available)
            current = {}
            for number in numbers:
                candidate = {**current, number: plan.targets[number]}
                if current and not fits_batch(ctx, commit, plan, candidate, upstream):
                    wave.append(Batch(writer, tuple(current)))
                    if len(wave) == 3:
                        return wave
                    current = {}
                current[number] = plan.targets[number]
            wave.append(Batch(writer, tuple(current)))
        if len(wave) == 3:
            return wave
    if not wave and len(completed) != len(plan.targets):
        raise ValueError("未完成的出稿任务没有可用的上游结果。")
    return wave
