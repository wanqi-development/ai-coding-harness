"""Transient per-node context. Raw exploration history never belongs in graph checkpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ai_coding_harness.config import Settings

from .memory_diagnostics import MemoryRuleError, ResponseInfo
from .memory_progress import record
from .memory_requests import ask, input_limit, request_tokens


@dataclass(frozen=True)
class Evidence:
    path: str
    text: str
    summary: str
    priority: int = 0

    def serialize(self, *, compact=False):
        return {
            "path": self.path,
            "summary": self.summary,
            **({} if compact else {"excerpt": self.text}),
        }


class NodeContext:
    """Keep protocol, goals, evidence summaries and recent reads within the model window."""

    def __init__(
        self, model, settings: Settings, node: Literal["analysis", "draft"],
        instruction: str, fixed: dict, materials: list[Evidence],
    ):
        if node == "analysis":
            cap = settings.memory_analysis_input_tokens
            percent = settings.memory_analysis_initial_percent
        elif node == "draft":
            cap = settings.memory_draft_input_tokens
            percent = settings.memory_draft_initial_percent
        else:
            raise ValueError("无效的仓库记忆节点。")
        self.model = model
        self.instruction = instruction
        self.limit = input_limit(model, cap=cap)
        self.max_reads = settings.memory_read_rounds
        self.read_limit = settings.memory_read_tokens
        self.read_tokens = 0
        self.data = {"context": fixed, "materials": [], "history": []}
        baseline = request_tokens(instruction, self.data)
        if baseline > self.limit:
            raise MemoryRuleError("固定上下文超出节点预算。", "input_budget_exceeded")
        self.initial_limit = baseline + (self.limit - baseline) * percent // 100
        self.deferred = []
        for item in sorted(materials, key=lambda item: -item.priority):
            self.data["materials"].append(item.serialize())
            if self.tokens > self.initial_limit:
                self.data["materials"][-1] = item.serialize(compact=True)
                if self.tokens > self.initial_limit:
                    self.data["materials"].pop()
                self.deferred.append(item.path)

        record("budget", initial_limit=self.initial_limit, limit=self.limit, deferred=len(self.deferred))

    @property
    def tokens(self):
        return request_tokens(self.instruction, self.data)

    def check_read(self):
        if len(self.data["history"]) >= self.max_reads or self.read_tokens >= self.read_limit:
            raise MemoryRuleError("已达到补读轮次或累计预算。", "read_budget_exceeded")

    def append_read(self, *, action: dict, result: dict, summary: str, paths: list[str]):
        """summary carries facts and pending goals. Drop old raw results before the newest."""
        self.check_read()
        if not summary.strip():
            raise ValueError("补读记录缺少事实摘要。")
        entry = {"action": action, "result": result, "summary": summary, "source_paths": paths}
        cost = request_tokens("", entry)
        if self.read_tokens + cost > self.read_limit:
            raise MemoryRuleError("超出补读累计预算。", "read_budget_exceeded")
        history = [*self.data["history"], entry]
        materials = list(self.data["materials"])
        candidate = {**self.data, "history": history, "materials": materials}
        for group, count in ((history, len(history) - 1), (materials, len(materials))):
            for index in range(count):
                if request_tokens(self.instruction, candidate) <= self.limit:
                    break
                pos = index if group is history else -index - 1
                if "result" in group[pos] or "excerpt" in group[pos]:
                    record("compress", source="history" if group is history else "materials")
                group[pos] = {
                    key: value for key, value in group[pos].items()
                    if key not in {"result", "excerpt"}
                }
        if request_tokens(self.instruction, candidate) > self.limit:
            raise MemoryRuleError("事实、证据及最新补读超出节点预算。", "input_budget_exceeded")
        self.data = candidate
        self.read_tokens += cost
        record("read_budget", rounds=len(history), tokens=self.read_tokens, limit=self.read_limit)

    async def invoke(self):
        info = ResponseInfo(step="request")
        response = await ask(self.model, self.instruction, self.data, info=info, cap=self.limit)
        self.finish = info.finish
        if info.finish in {"length", "max_tokens"}:
            raise MemoryRuleError("模型输出被截断。", "output_truncated")
        return response
