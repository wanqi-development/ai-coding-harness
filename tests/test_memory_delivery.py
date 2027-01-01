"""Refresh the real service with Git, PostgreSQL checkpoints and deterministic messages."""

import json
import logging
from unittest.mock import AsyncMock

from ai_coding_harness.server import repository_memory
from ai_coding_harness.server.memory_publication import intact, read_publication
from tests.test_manual_memory import refresh, unbound
from tests.test_memory_graph import plan
from tests.test_memory_initialization import env, reply  # noqa: F401
from tests.test_memory_recovery import saver  # noqa: F401
from tests.test_memory_refresh import repo, state, text  # noqa: F401
from tests.test_memory_scheduling import body, spec


async def test_contract_identity_survives_numbered_drafts_and_invalid_replan(repo, saver):  # noqa: F811
    """Regression: a contract writer supplies bodies without slugs, even out of order."""
    repo.service.checkpointer = saver
    repo.service.model_for = lambda *_: repo.model
    repo.model.model_name = "local"
    contracts = {"login-api": "登录契约正文", "logout-api": "退出契约正文"}
    drafted = []

    async def respond(messages, **kwargs):
        fixed = json.loads(messages[1].content)["context"]
        if "template" not in fixed:
            if fixed["previous"]:
                invalid = plan("reuse")
                invalid["documents"]["contract"] = {"": spec()}
                return reply(invalid)
            initial = plan()
            initial["documents"]["contract"] = {slug: spec() for slug in contracts}
            return reply(initial)
        items = body(fixed)
        for number, target in fixed["targets"].items():
            if target["kind"] == "contract":
                drafted.append(target["slug"])
                items[number]["content"] = contracts[target["slug"]]
                assert set(items[number]) == {"content", "source_paths"}
        return reply(dict(reversed(items.items())))

    repo.model.ainvoke.side_effect = respond
    first = unbound(repo)
    published = await refresh(repo, first)
    assert published["updated"] and sorted(drafted) == sorted(contracts)
    assert sum(e["type"] == "memory_changed" for e in first.events.drain()) == 1
    receipt = await read_publication(repo.store, repo.key, repo.rid)
    assert {d.slug: d.content for d in receipt.draft.documents if d.kind == "contract"} == contracts
    profile = next(d for d in receipt.draft.documents if d.kind == "profile")
    index = await text(repo)
    for line in (f"- **项目地址**：{repo.session.repo.web_url}", "- **技术栈**：Python"):
        assert line in profile.content and index.count(line) == 1
    assert "启动方式" not in profile.content and "None" not in profile.content
    for slug, content in contracts.items():
        path = f"contracts/{slug}.md"
        detail = await repo.service.read_document(repo.session, repo.db.binding_id, path)
        assert detail.commit_sha == repo.old and content in detail.content

    repo.commit("changed()")
    repo.model.ainvoke.reset_mock()
    retry = unbound(repo)
    rejected = await refresh(repo, retry)
    assert not rejected["ok"] and rejected["details"]["previous_available"]
    assert repo.model.ainvoke.await_count == 3
    assert all(e["type"] != "memory_changed" for e in retry.events.drain())
    assert (await state(repo)).commit_sha == repo.old
    assert await read_publication(repo.store, repo.key, repo.rid) == receipt
    old = await repo.service.read_document(repo.session, repo.db.binding_id, "contracts/login-api.md")
    assert old.status == "stale" and contracts["login-api"] in old.content


async def test_service_resumes_siblings_then_candidate_then_reuses_receipt(
    repo, saver, caplog, monkeypatch,  # noqa: F811
):
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    repo.service.checkpointer = saver
    repo.service.model_for = lambda *_: repo.model
    repo.model.model_name = "local"
    calls = []
    first = True

    async def respond(messages, **kwargs):
        nonlocal first
        fixed = json.loads(messages[1].content)["context"]
        if "template" not in fixed:
            calls.append("analysis")
            if first:
                first = False
                return reply({"action": "search_paths", "query": "private-query", "limit": 2})
            if fixed["previous"]:
                assert "app" in fixed["previous_modules"]
                contract = next(d for d in fixed["previous"] if d["kind"] == "contract")
                assert contract["requires_body"] == [{"kind": "profile", "slug": ""}]
                result = plan("reuse")
                result["documents"]["domain"]["users"] = {"op": "reuse"}
                result["documents"]["contract"]["login"] = {"op": "reuse"}
            else:
                result = plan()
                result["documents"]["domain"]["users"] = spec()
                result["documents"]["contract"]["login"] = spec(
                    requires_body=[{"kind": "profile"}], modules=["app"],
                )
            return reply(result)
        kind = next(iter(fixed["targets"].values()))["kind"]
        calls.append(kind)
        if kind == "profile" and calls.count("profile") == 1:
            raise RuntimeError("private-client-error")
        msg = reply(body(fixed))
        msg.usage_metadata = {"input_tokens": 42, "output_tokens": 5, "total_tokens": 47}
        return msg

    repo.model.ainvoke.side_effect = respond
    initial = unbound(repo)
    failed = await refresh(repo, initial)
    assert not failed["ok"] and await text(repo) is None
    events = initial.events.drain()
    assert events[-1]["completed"] == 1 and events[-1]["failed"] == 4 and events[-1]["blocked"] == 1
    assert "blocked" in {e["status"] for e in events}
    assert "contract" not in calls and "domain" in calls
    with monkeypatch.context() as patch:
        patch.setattr(repository_memory, "publish_documents", AsyncMock(side_effect=RuntimeError("unavailable")))
        second = unbound(repo)
        error = await refresh(repo, second)
        assert error["details"]["stage"] == "publish"
        assert await text(repo) is None and (await state(repo)).commit_sha is None
        end = second.events.drain()[-1]
        assert end["completed"] == end["total"] == 5 and end["restored"] == 1
        assert calls.count("domain") == 1 and calls.count("analysis") == 2
    calls.clear()
    third = unbound(repo)
    result = await refresh(repo, third)
    assert result["updated"] and not calls
    assert result["progress"]["total"] == 0 and result["progress"]["restored"] == 6
    assert sum(e["type"] == "memory_changed" for e in third.events.drain()) == 1
    assert await saver.aget_tuple({"configurable": {
        "thread_id": f"repository-memory:{repo.rid}", "checkpoint_ns": "",
    }}) is None
    receipt = await read_publication(repo.store, repo.key, repo.rid)
    assert receipt.prior().associations["contract", "login"] == ["app"]
    (repo.root / "notes.md").write_text("documentation")
    head = repo.commit("login()")
    updated = await refresh(repo, unbound(repo))
    assert updated["commit_sha"] == head and calls == ["analysis"]
    assert updated["progress"]["total"] == 0 and updated["progress"]["reused"] == 6
    assert all(d.verified_commit == head for d in (await read_publication(repo.store, repo.key, repo.rid)).draft.documents)
    log = caplog.text
    for item in ("event=checkpoint_saved", "point=candidate", "event=explore", "action=search_paths",
                 "input_tokens=42", "total_tokens=unknown", "previous_refresh_id=" + end["refresh_id"]):
        assert item in log
    for item in ("private-query", "private-client-error", "app.py", "login()", "正文 D"):
        assert item not in log


async def test_exhausted_corrections_save_only_verified_siblings_and_resume(repo, saver, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    repo.service.checkpointer = saver
    repo.service.model_for = lambda *_: repo.model
    repo.model.model_name = "local"
    calls = []

    async def respond(messages, **kwargs):
        fixed = json.loads(messages[1].content)["context"]
        if "template" not in fixed:
            calls.append("analysis")
            return reply(plan())
        calls.append(tuple(fixed["template"]))
        items = body(fixed)
        if len(calls) <= 4:
            items["D002"]["source_paths"] = ["never-read.py"]
            items["D002"]["content"] = "rejected-private-body"
        if "D003" in items:
            items["D003"]["content"] = "verified-on-first-pass"
        return reply(items)

    repo.model.ainvoke.side_effect = respond
    initial = unbound(repo)
    failed = await refresh(repo, initial)
    assert not failed["ok"] and not await text(repo) and (await state(repo)).commit_sha is None
    events = initial.events.drain()
    assert events[-1]["completed"] == 3 and events[-1]["failed"] == 1
    assert not any(event["type"] == "memory_changed" for event in events)
    assert calls == ["analysis", ("D001", "D002", "D003", "D004"), ("D002",), ("D002",)]
    config = {"configurable": {"thread_id": f"repository-memory:{repo.rid}", "checkpoint_ns": ""}}
    raw = (await saver.aget_tuple(config)).checkpoint["channel_values"]["progress"]
    saved = json.loads(json.loads(raw)["progress"])
    assert saved["partial"] == {}
    assert list(saved["outcomes"]) == ["D002"]
    failure = saved["outcomes"]["D002"]
    assert (failure["batch"], failure["scope"], failure["attempts"], failure["status"]) == (
        "D001", "document", 2, "exhausted",
    )
    diagnostic = failure["diagnostic"]
    assert diagnostic["reason"] == "unknown_source" and diagnostic["failure_step"] == "evidence"
    assert diagnostic["field"].endswith("source_paths")
    assert "verified-on-first-pass" in raw
    assert "rejected-private-body" not in raw + caplog.text + str(failed)
    assert "never-read.py" not in raw + caplog.text

    second = unbound(repo)
    published = await refresh(repo, second)
    assert published["updated"] and published["progress"]["restored"] == 3
    assert len(calls) == 5 and calls[-1] == ("D002",)
    assert await saver.aget_tuple(config) is None
    assert sum(e["type"] == "memory_changed" for e in second.events.drain()) == 1
    receipt = await read_publication(repo.store, repo.key, repo.rid)
    assert len(receipt.draft.documents) == 4
    assert receipt.draft.documents[2].content == "verified-on-first-pass"


async def test_forced_plan_exhaustion_retains_publication_and_safe_failure(repo, saver, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    repo.service.checkpointer = saver
    repo.service.model_for = lambda *_: repo.model
    repo.model.model_name = "local"
    corrections = []
    invalid = "never-persist-this-response" * 10

    async def respond(messages, **kwargs):
        fixed = json.loads(messages[1].content)["context"]
        if "template" in fixed:
            return reply(body(fixed))
        if not fixed["previous"]:
            return reply(plan())
        if "correction" in fixed:
            correction = fixed["correction"]
            corrections.append(correction["attempt"])
            assert correction["allowed"] == {"/documents/foundation/profile/summary": "replace"}
            return reply({"action": "patch_plan", "patches": [{
                "op": "replace", "path": "/documents/foundation/profile/summary", "value": invalid,
            }]})
        result = plan("update")
        result["documents"]["foundation"]["profile"]["summary"] = invalid
        return reply(result)

    repo.model.ainvoke.side_effect = respond
    assert (await refresh(repo, unbound(repo)))["updated"]
    original = await read_publication(repo.store, repo.key, repo.rid)
    old = await text(repo)
    turn = unbound(repo)
    failed = await refresh(repo, turn, force_rebuild=True)
    assert not failed["ok"] and corrections == [1, 2]
    assert not any(e["type"] == "memory_changed" for e in turn.events.drain())
    assert await read_publication(repo.store, repo.key, repo.rid) == original
    assert await text(repo) == old
    config = {"configurable": {"thread_id": f"repository-memory:{repo.rid}", "checkpoint_ns": ""}}
    raw = (await saver.aget_tuple(config)).checkpoint["channel_values"]["progress"]
    assert "never-persist" not in raw + caplog.text + str(failed)
    saved = json.loads(raw)
    assert saved["progress"] is None
    assert saved["plan_failure"] == {
        "status": "exhausted", "attempts": 2, "errors": [{
            "field": "documents.foundation.profile.summary", "reason": "string_too_long",
            "expected_max": 180, "actual_length": len(invalid),
        }],
    }
    for event in ("plan_invalid", "plan_patch_applied", "plan_correction_start",
                  "plan_correction_end", "plan_correction_exhausted"):
        assert f"event={event}" in caplog.text
    assert "field=documents.foundation.profile.summary" in caplog.text


async def test_plan_patch_fixes_multiple_errors_before_any_writer(repo, saver, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger=repository_memory.__name__)
    repo.service.checkpointer = saver
    repo.service.model_for = lambda *_: repo.model
    repo.model.model_name = "local"
    calls = []

    async def respond(messages, **kwargs):
        fixed = json.loads(messages[1].content)["context"]
        if "template" in fixed:
            calls.append("draft")
            return reply(body(fixed))
        if "correction" in fixed:
            calls.append("patch")
            instruction = fixed["correction"]
            assert instruction["mode"] == "patch" and instruction["attempt"] == 1
            assert instruction["allowed"] == {
                "/documents/contract/user-login/title": "replace",
                "/documents/contract/user-login/summary": "replace",
            }
            return reply({"action": "patch_plan", "patches": [
                {"op": "replace", "path": "/documents/contract/user-login/title", "value": "登录"},
                {"op": "replace", "path": "/documents/contract/user-login/summary", "value": "登录契约"},
            ]})
        calls.append("plan")
        initial = plan()
        initial["documents"]["contract"]["user-login"] = {
            **spec(), "title": "rejected-title" * 12, "summary": "rejected-summary" * 15,
        }
        return reply(initial)

    repo.model.ainvoke.side_effect = respond
    result = await refresh(repo, unbound(repo), force_rebuild=True)
    assert result["updated"] and result["progress"]["completed"] == 5
    assert calls == ["plan", "patch", "draft", "draft"]
    assert "rejected-" not in caplog.text
    for name in ("summary", "title"):
        assert f"field=documents.contract.user-login.{name} reason=string_too_long" in caplog.text
    publication = await read_publication(repo.store, repo.key, repo.rid)
    assert await intact(repo.store, publication, repo.key)
    contract, = [d for d in publication.draft.documents if d.kind == "contract"]
    assert (contract.title, contract.summary) == ("登录", "登录契约")
    assert await saver.aget_tuple({"configurable": {
        "thread_id": f"repository-memory:{repo.rid}", "checkpoint_ns": "",
    }}) is None
