"""Deterministic analysis and independent batch replies for service-level tests."""

import json
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage

from ai_coding_harness.server.memory_draft import _FOUNDATION


def profile_content(stack="Python"):
    return {"tech_stack": stack, "startup": None, "test_build": None, "conventions": None}


def publications(turn):
    return [event for event in turn.events.drain() if event["type"] == "memory_changed"]


class DocumentClient:
    """Script an inventory or a set of edits, then answer numbered writer requests."""

    model_name = "test"
    _llm_type = "test"

    def __init__(self, analysis):
        self.analysis = analysis
        self.writer = AsyncMock(side_effect=self.write)
        self.docs = {}

    async def ainvoke(self, messages, **kwargs):
        fixed = json.loads(messages[1].content)["context"]
        if "template" in fixed:
            return await self.writer(fixed)
        reply = await self.analysis.ainvoke(messages, **kwargs)
        data = json.loads(reply.content)
        if "profile" not in data and "upsert" not in data:
            return reply
        return self.plan(fixed, data)

    def plan(self, fixed, data):
        old = {(d["kind"], d["slug"]) for d in fixed["previous"]}
        full = "profile" in data
        docs = data["documents"] if full else data["upsert"]
        self.docs = {(doc["kind"], doc.get("slug", "")): doc for doc in docs}
        actions = {}
        if full:
            self.docs.update({key: data[name] for name, key in _FOUNDATION.items()})
        else:
            actions = {key: {"op": "reuse", "reason": "本次变化不影响此条"} for key in old}
        for key, doc in self.docs.items():
            item = {"op": "update" if key in old else "create", "source_paths": doc["source_paths"]}
            if key not in _FOUNDATION.values():
                item.update(title=doc.get("title", "示例"), summary="说明")
            if "domain" in doc:
                item["domain"] = doc["domain"]
            actions[key] = item
        for doc in data.get("delete", []):
            actions[doc["kind"], doc["slug"]] = {
                "op": "delete", "reason": "已删除", "evidence": doc["evidence"],
            }
        groups = {k: {} for k in ("architecture", "domain", "feature", "contract", "operation")}
        groups.update(foundation={name: actions.pop(key) for name, key in _FOUNDATION.items()},
                      gaps=None, risks=None)
        for (kind, slug), item in actions.items():
            groups[kind][slug] = item
        return AIMessage(content=json.dumps({
            "action": "submit_plan", "scope": "full" if full else "incremental",
            "repository": {"summary": "测试", "entrypoints": ["app.py"], "tech_stack": ["Python"],
                           "source_paths": ["app.py"]},
            "modules": {}, "documents": groups,
        }))

    def write(self, fixed):
        items = {}
        for number, target in fixed["targets"].items():
            item = self.docs[target["kind"], target["slug"]]
            content = item["content"]
            if target["kind"] == "profile":
                content = profile_content(content.removeprefix("- **技术栈**："))
            items[number] = {"content": content, "source_paths": item["source_paths"]}
        return AIMessage(content=json.dumps(items))
