"""Run the compiled planning graph against immutable, real Git snapshots."""

import json

import pytest

from ai_coding_harness.server.memory_basis import PriorMemory
from ai_coding_harness.server.memory_diagnostics import MemoryRuleError
from ai_coding_harness.server.memory_draft import VerifiedDocument
from ai_coding_harness.server.memory_graph import GenerationContext, build_generation_graph
from ai_coding_harness.server.memory_plan import Module
from tests.memory_generation import profile_content
from tests.test_memory_initialization import env, reply  # noqa: F401
from tests.test_memory_refresh import repo  # noqa: F401


def previous(sha):
    return tuple(
        VerifiedDocument(kind=kind, slug=slug, source_paths=["app.py"],
                         verified_commit=sha,
                         content="- **技术栈**：Python" if kind == "profile" else "old draft must stay local")
        for kind, slug in (("profile", ""), ("directory", ""),
                           ("architecture", "overview"), ("architecture", "modules"))
    )


def plan(op="create", path="app.py"):
    item = {"op": op}
    if op != "reuse":
        item["source_paths"] = [path]
    return {
        "action": "submit_plan", "scope": "incremental" if op == "reuse" else "full",
        "repository": {"summary": "应用", "entrypoints": [path],
                       "tech_stack": ["Python"], "source_paths": [path]},
        "modules": {"app": {"name": "入口", "summary": "应用", "dependencies": [],
                            "source_paths": [path]}},
        "documents": {
            "foundation": {k: item.copy() for k in ("profile", "directory", "modules", "overview")},
            "architecture": {}, "feature": {}, "domain": {}, "operation": {},
            "contract": {}, "risks": None, "gaps": None,
        },
    }


async def run(case, commit, *responses, prior=None, force=False):
    context = GenerationContext(
        sandbox=case.runtime.sandbox, directory=case.session.target_binding.checkout_subdir,
        settings=case.settings, model=case.model, project_url=case.session.repo.web_url, prior=prior or PriorMemory(),
        terms=("private-example",),
    )
    analysis = iter(responses)

    async def respond(messages, **kwargs):
        fixed = json.loads(messages[1].content)["context"]
        if "template" not in fixed:
            if correction := fixed.get("correction"):
                if correction["mode"] == "patch":
                    # Keep the invalid planning decisions unchanged through both retries.
                    original = correction["original"]
                    patches = [{"op": op, "path": path, "value": original.get(path)}
                               for path, op in correction["allowed"].items()]
                    return reply({"action": "patch_plan", "patches": patches})
                return reply(responses[-1])
            return reply(next(analysis))
        return reply({
            n: {"content": profile_content() if target["kind"] == "profile" else "正文",
                "source_paths": target["source_paths"]}
            for n, target in fixed["targets"].items()
        })

    case.model.ainvoke.side_effect = respond
    result = await build_generation_graph().ainvoke({"commit": commit, "force": force}, context=context)
    assert result["draft"] is not None, result["batches"]
    return result


def payload(case, n=-1):
    calls = [json.loads(call.args[0][1].content) for call in case.model.ainvoke.await_args_list]
    return [data for data in calls if "template" not in data["context"]][n]


async def test_first_generation_explores_pinned_commit_and_keeps_graph_state_small(repo):  # noqa: F811
    for i in range(82):
        (repo.root / f"lib{i}.py").write_text("foo()", encoding="utf-8")
    (repo.root / "z.py").write_text("original('private-example')", encoding="utf-8")
    sha = repo.commit("main()")
    (repo.root / "z.py").write_text("uncommitted()", encoding="utf-8")
    request = {"action": "read_file", "path": "z.py", "start_line": 1, "end_line": 1}
    with pytest.raises(ValueError, match="未提供正文"):
        await run(repo, sha, plan(path="z.py"))
    result = await run(repo, sha, {**request, "summary": "核对入口"}, plan(path="z.py"))
    assert set(result) == {"commit", "force", "plan", "draft", "batches", "links"}
    assert list(result["plan"].targets) == ["D001", "D002", "D003", "D004"]
    assert payload(repo)["context"]["require_full"]
    history = payload(repo)["history"]
    assert history[0]["summary"] == "核对入口"
    assert "original" in str(history) and "private-example" not in str(history)
    assert "uncommitted" not in str(history) and "original" not in str(result)


async def test_same_commit_and_force_rebuild(repo):  # noqa: F811
    prior = PriorMemory(previous(repo.old))
    result = await run(repo, repo.old, plan("reuse"), prior=prior)
    assert not result["plan"].targets
    assert repo.session.repo.web_url in result["draft"].documents[0].content
    assert repo.session.repo.web_url not in prior.documents[0].content
    assert payload(repo)["context"]["changes"][repo.old]["paths"] == {}
    with pytest.raises(ValueError, match="完整规划"):
        await run(repo, repo.old, plan("reuse"), prior=prior, force=True)
    rebuilt = await run(repo, repo.old, plan("update"), prior=prior, force=True)
    assert len(rebuilt["plan"].targets) == 4
    assert "old draft must stay local" not in str(payload(repo))


async def test_new_file_rename_and_indirect_impact(repo):  # noqa: F811
    (repo.root / "db.py").write_text("save()", encoding="utf-8")
    base = repo.commit("api()")
    repo.git("mv", "db.py", "storage.py")
    (repo.root / "new.py").write_text("register()", encoding="utf-8")
    target = repo.commit("api()")
    prior = PriorMemory(previous(base), {
        "api": Module(name="API", summary="接口", source_paths=["app.py"], dependencies=["db"]),
        "db": Module(name="DB", summary="存储", source_paths=["db.py"], dependencies=[]),
    }, {("architecture", "overview"): ["api"]})
    response = plan("reuse")
    with pytest.raises(ValueError, match="说明依据"):
        await run(repo, target, response, prior=prior)
    response["documents"]["foundation"]["overview"] = {
        "op": "update", "source_paths": ["storage.py", "app.py"],
    }
    response["documents"]["contract"]["register"] = {
        "op": "create", "title": "注册", "summary": "注册接口", "source_paths": ["new.py"],
    }
    result = await run(repo, target, response, prior=prior)
    fixed = payload(repo)["context"]
    assert fixed["changes"][base]["paths"]["storage.py"]["old_path"] == "db.py"
    assert fixed["changes"][base]["paths"]["new.py"]["action"] == "add"
    assert fixed["previous"][2]["affected_modules"] == ["api"]
    assert [t.key for t in result["plan"].targets.values()] == [
        ("architecture", "overview"), ("contract", "register"),
    ]


async def test_unrelated_history_requires_reassessment(repo):  # noqa: F811
    prior = PriorMemory(previous(repo.old))
    repo.git("switch", "--orphan", "other")
    target = repo.commit("other()")
    with pytest.raises(ValueError, match="不能复用"):
        await run(repo, target, plan("reuse"), prior=prior)
    result = await run(repo, target, plan("update"), prior=prior)
    assert not payload(repo)["context"]["changes"][repo.old]["ancestor"]
    assert result["plan"].analysis.scope == "full"


async def test_bad_actions_and_exhausted_budget_stop_without_retry(repo):  # noqa: F811
    with pytest.raises(ValueError):
        await run(repo, repo.old, {"action": "shell", "command": "bad"})
    repo.model.ainvoke.assert_awaited_once()
    repo.settings.memory_read_rounds = 1
    request = {"action": "list_directory", "path": "."}
    with pytest.raises(MemoryRuleError, match="补读轮次"):
        await run(repo, repo.old, request, request, plan())
    assert repo.model.ainvoke.await_count == 3


async def test_large_change_inventory_keeps_counts_and_per_document_evidence(repo):  # noqa: F811
    for i in range(180):
        (repo.root / f"new_module_with_long_name_{i:03}.py").write_text("test()", encoding="utf-8")
    target = repo.commit("updated()")
    repo.settings.memory_analysis_input_tokens = 9000
    result = await run(repo, target, plan("update"), prior=PriorMemory(previous(repo.old)))
    fixed = payload(repo)["context"]
    delta = fixed["changes"][repo.old]
    assert not delta["complete"] and len(delta["paths"]) < delta["count"] == 181
    assert all(d["changed_sources"] == ["app.py"] for d in fixed["previous"])
    assert len(result["plan"].targets) == 4


async def test_writer_reads_extra_pinned_evidence_and_merges_deletion(repo):  # noqa: F811
    (repo.root / "obsolete.py").write_text("old()", encoding="utf-8")
    base = repo.commit("main()")
    repo.git("rm", "obsolete.py")
    (repo.root / "impl.py").write_text("run('private-example')", encoding="utf-8")
    commit = repo.commit("main()")
    (repo.root / "impl.py").write_text("uncommitted()", encoding="utf-8")

    old = VerifiedDocument(kind="operation", slug="old", source_paths=["obsolete.py"],
                           content="旧内容", verified_commit=base)
    prior = PriorMemory((*previous(base), old))
    response = plan("reuse")
    response["documents"]["operation"]["old"] = {
        "op": "delete", "reason": "路径已删除", "evidence": ["obsolete.py"],
    }
    response["documents"]["contract"]["new-api"] = {
        "op": "create", "title": "接口", "summary": "入口", "source_paths": ["app.py"],
    }
    seen = []

    async def respond(messages, **kwargs):
        data = json.loads(messages[1].content)
        if "template" not in data["context"]:
            return reply(response)
        seen.append(data)
        if not data["history"]:
            return reply({"action": "read_file", "path": "impl.py", "start_line": 1, "end_line": 1})
        return reply({"D001": {"content": "调用说明", "source_paths": ["impl.py"]}})

    repo.model.ainvoke.side_effect = respond
    ctx = GenerationContext(
        repo.runtime.sandbox, repo.session.target_binding.checkout_subdir, repo.model,
        repo.settings, terms=("private-example",), prior=prior, project_url=repo.session.repo.web_url,
    )
    result = await build_generation_graph().ainvoke({"commit": commit}, context=ctx)
    assert len(seen) == 2 and [m["path"] for m in seen[0]["materials"]] == ["app.py"]
    assert "run(" in str(seen[1]["history"]) and "uncommitted" not in str(seen)
    assert "private-example" not in str(seen)
    docs = result["draft"].documents
    assert len(docs) == 5 and docs[-1].slug == "new-api"
    assert docs[-1].source_paths == ["impl.py"]
    assert {doc.verified_commit for doc in docs} == {commit}
    assert {doc.verified_commit for doc in prior.documents} == {base}


@pytest.mark.parametrize("bad_source", [False, True])
async def test_analysis_and_gaps_can_continue_after_excluded_file(repo, bad_source):  # noqa: F811
    path = "schema.sql"
    (repo.root / path).write_text("-- Generated by EXCLUDED_MARKER", encoding="utf-8")
    (repo.root / "impl.py").write_text("verified_impl()", encoding="utf-8")
    commit = repo.commit("main()")
    (repo.root / path).write_text("uncommitted", encoding="utf-8")
    request = {"action": "read_file", "path": path, "start_line": 1, "end_line": 3}
    response = plan()
    response["documents"]["gaps"] = {"op": "create", "source_paths": ["app.py"]}
    seen = []

    async def respond(messages, **kwargs):
        data = json.loads(messages[1].content)
        fixed, history = data["context"], data["history"]
        assert "EXCLUDED_MARKER" not in str(data) and "uncommitted" not in str(data)
        if "template" in fixed and "D001" in fixed["template"]:
            return reply({
                n: {"content": profile_content() if n == "D001" else "正文", "source_paths": ["app.py"]}
                for n in fixed["template"]
            })
        if not history:
            assert path not in str(data)
            return reply(request)
        assert history[0]["source_paths"] == []
        assert history[0]["result"]["status"] == "unavailable"
        assert history[0]["result"]["reason"] == "generated_file_excluded"
        assert "generated_file_excluded" in history[0]["summary"]
        if "template" not in fixed:
            seen.append("analysis")
            return reply(response)
        if len(history) == 1:
            return reply({**request, "path": "impl.py"})
        assert history[1]["source_paths"] == ["impl.py"]
        assert "verified_impl()" in str(history[1])
        seen.append("gaps")
        return reply({"D005": {"content": "建表信息待核实", "source_paths": [path if bad_source else "impl.py"]}})

    repo.model.ainvoke.side_effect = respond
    ctx = GenerationContext(
        repo.runtime.sandbox, repo.session.target_binding.checkout_subdir, repo.model, repo.settings,
        project_url=repo.session.repo.web_url,
    )
    result = await build_generation_graph().ainvoke({"commit": commit}, context=ctx)
    assert seen == ["analysis"] + ["gaps"] * (3 if bad_source else 1)
    if bad_source:
        assert result["draft"] is None
        assert "reason=unknown_source" in result["batches"]["D005"].error
    else:
        assert result["draft"].documents[-1].source_paths == ["impl.py"]
        assert "generated_file_excluded" not in str(result)


async def test_unavailable_reads_consume_both_budgets(repo):  # noqa: F811
    (repo.root / "schema.sql").write_text("-- @generated", encoding="utf-8")
    sha = repo.commit("main()")
    action = {"action": "read_file", "path": "schema.sql", "start_line": 1, "end_line": 3}
    repo.settings.memory_read_rounds = 1
    with pytest.raises(MemoryRuleError, match="补读轮次"):
        await run(repo, sha, action, action, plan())
    repo.settings.memory_read_tokens = 1
    with pytest.raises(MemoryRuleError, match="补读累计预算"):
        await run(repo, sha, action, plan())
