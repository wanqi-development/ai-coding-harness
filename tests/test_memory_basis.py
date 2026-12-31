"""Scope checks are per-document even when several verification commits coexist."""

import pytest

from ai_coding_harness.server.memory_basis import PlanningBasis, PriorMemory, affected_modules
from ai_coding_harness.server.memory_draft import VerifiedDocument
from ai_coding_harness.server.memory_increment import CommitChanges
from ai_coding_harness.server.memory_plan import Delete, Module, Reuse, Write

A, B = "a" * 40, "b" * 40


def module(path, *dependencies):
    return Module(name="模块", summary="模块说明", dependencies=list(dependencies), source_paths=[path])


def doc(slug, base):
    return VerifiedDocument(kind="contract", slug=slug, source_paths=["api.py"],
                            content="旧接口", verified_commit=base)


def test_indirect_impact_includes_transitive_and_cyclic_dependencies():
    modules = {
        "api": module("api.py", "service"), "service": module("service.py", "db", "api"),
        "db": module("db.py"), "other": module("other.py"),
    }
    assert affected_modules(modules, {"db.py"}) == {"api", "db", "service"}
    key = ("contract", "api")
    prior = PriorMemory((doc("api", A),), modules, {key: ["api"]})
    delta = CommitChanges(A, B, True, {"db.py": {"action": "modify"}}, True)
    basis = PlanningBasis.build(prior, {A: delta}, {"api.py", "db.py"}, force=False)
    assert basis.catalog()[0]["affected_modules"] == ["api"]
    assert "content" not in basis.catalog()[0]
    with pytest.raises(ValueError, match="说明依据"):
        basis.validate_actions({key: Reuse(op="reuse")})
    basis.validate_actions({key: Reuse(op="reuse", reason="只修改数据库注释，接口不变")})


def test_mixed_commits_cannot_borrow_deletion_evidence():
    prior = PriorMemory((doc("old", A), doc("recent", B)))
    deltas = {
        A: CommitChanges(A, B, True, {"api.py": {"action": "modify"}}, True),
        B: CommitChanges(B, B, True, {}, True),
    }
    basis = PlanningBasis.build(prior, deltas, {"api.py"}, force=False)
    delete = Delete(op="delete", reason="接口取消", evidence=["api.py"])
    actions = {("contract", "old"): delete, ("contract", "recent"): Reuse(op="reuse")}
    basis.validate_actions(actions)
    actions["contract", "recent"] = delete
    with pytest.raises(ValueError, match="文档验证提交"):
        basis.validate_actions(actions)


@pytest.mark.parametrize("mode", ["failed", "incomplete", "unrelated"])
def test_invalid_reuse_cannot_be_overridden_with_a_reason(mode):
    key = ("contract", "api")
    prior = PriorMemory((doc("api", A),), failed=frozenset({key} if mode == "failed" else ()))
    delta = CommitChanges(A, B, mode != "unrelated", {}, mode != "incomplete")
    basis = PlanningBasis.build(prior, {A: delta}, {"api.py"}, force=False)
    with pytest.raises(ValueError, match="不能复用"):
        basis.validate_actions({key: Reuse(op="reuse", reason="无需变更")})


def test_failed_unpublished_target_cannot_disappear_unless_forced():
    prior = PriorMemory((doc("api", A),), failed=frozenset({("feature", "pending")}))
    delta = CommitChanges(A, B, True, {}, True)
    actions = {("contract", "api"): Delete(op="delete", reason="已删除", evidence=["api.py"])}
    basis = PlanningBasis.build(prior, {A: delta}, set(), force=False)
    with pytest.raises(ValueError, match="遗漏"):
        basis.validate_actions(actions)
    forced = PlanningBasis.build(prior, {A: delta}, set(), force=True)
    forced.validate_actions({("contract", "api"): Write(op="update", source_paths=["api.py"])})


def test_inherited_body_cannot_outlive_rewritten_upstream():
    source, consumer = ("contract", "source"), ("contract", "consumer")
    prior = PriorMemory((doc("source", A), doc("consumer", A)), body_dependencies={consumer: [source]})
    delta = CommitChanges(A, B, True, {}, True)
    basis = PlanningBasis.build(prior, {A: delta}, {"api.py"}, force=False)
    assert basis.catalog()[1]["requires_body"] == [{"kind": "contract", "slug": "source"}]
    basis.validate_actions({source: Reuse(op="reuse"), consumer: Reuse(op="reuse")})
    with pytest.raises(ValueError, match="上游正文"):
        basis.validate_actions({
            source: Write(op="update", source_paths=["api.py"]), consumer: Reuse(op="reuse"),
        })
