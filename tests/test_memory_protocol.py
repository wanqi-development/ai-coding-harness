"""First-stage wire contract tests, independent of graph scheduling or a live model."""

import json

import pytest

from ai_coding_harness.server.memory_draft import validate_documents
from ai_coding_harness.server.memory_plan import batch_template, parse_batch, parse_plan
from ai_coding_harness.server.memory_protocol import parse_read
from tests.memory_generation import profile_content

PATHS = {"src/auth.py", "src/api.py"}
BODY = {"content": "登录", "source_paths": ["src/auth.py"]}
PROFILE = {**BODY, "content": profile_content()}


def write():
    return {"op": "create", "source_paths": ["src/auth.py"]}


@pytest.fixture
def data():
    dynamic = {**write(), "title": "用户登录", "summary": "登录功能", "modules": ["auth"]}
    return {
        "action": "submit_plan", "scope": "full",
        "repository": {
            "summary": "认证服务", "tech_stack": ["Python"],
            "entrypoints": ["src/api.py"], "source_paths": ["src/auth.py"],
        },
        "modules": {"auth": {
            "name": "用户认证", "summary": "授权", "dependencies": [],
            "source_paths": ["src/auth.py"],
        }},
        "documents": {
            "foundation": {k: write() for k in ("profile", "directory", "overview", "modules")},
            "architecture": {}, "domain": {"users": dynamic.copy()},
            "feature": {"login": {**dynamic, "domain": "users", "call_chain": ["auth.login"]}},
            "contract": {"login-api": dynamic.copy()}, "operation": {},
            "gaps": write(), "risks": None,
        },
    }


def check(data, previous=None, changes=None):
    return parse_plan(json.dumps(data), paths=PATHS, previous=previous or [],
                      changes=changes or set(), terms=("private-value",))


def submit(targets, payload):
    return parse_batch(
        payload, targets=targets, provided_paths={"src/auth.py"}, terms=("private-value",),
        project_url="https://github.com/example/demo",
    )


def generated(data):
    targets = check(data).targets
    payload = dict.fromkeys(targets, BODY)
    payload["D001"] = PROFILE
    docs = submit(targets, json.dumps(payload))
    return validate_documents(docs, PATHS, ())


def test_full_plan_assigns_identities_even_when_contract_body_has_no_slug(data):
    docs = generated(data)
    assert [(d.kind, d.slug) for d in docs] == [
        ("profile", ""), ("directory", ""), ("architecture", "overview"),
        ("architecture", "modules"), ("domain", "users"), ("contract", "login-api"),
        ("gaps", ""), ("feature", "login"),
    ]
    assert docs[-1].domain == "users"
    assert docs[5].title == "用户登录"
    batch = {"D007": check(data).targets["D007"]}
    assert batch_template(batch) == {"D007": {"content": "", "source_paths": []}}
    assert submit(batch, json.dumps({"D007": BODY})) == [docs[5]]


@pytest.mark.parametrize("slug", ["", "Bad", "bad/path", "a" * 65, "bad--slug"])
def test_invalid_contract_key(data, slug):
    group = data["documents"]["contract"]
    group[slug] = group.pop("login-api")
    with pytest.raises(ValueError):
        check(data)


@pytest.mark.parametrize("case", [
    "invalid_title", "missing", "reserved", "unknown_domain", "unknown_module", "dependency", "secret",
    "unknown_source", "extra", "too_many", "empty_title", "fixed_delete", "implicit_reuse",
])
def test_invalid_plan(data, case):
    docs = data["documents"]
    contract = docs["contract"]["login-api"]
    if case == "invalid_title":
        contract["title"] = "a`b"
    elif case == "missing":
        del docs["foundation"]["profile"]
    elif case == "reserved":
        docs["architecture"]["modules"] = contract
    elif case == "unknown_domain":
        docs["domain"] = {}
    elif case == "unknown_module":
        contract["modules"] = ["other"]
    elif case == "dependency":
        data["modules"]["auth"]["dependencies"] = ["missing"]
    elif case == "secret":
        contract["summary"] = "private-value"
    elif case == "unknown_source":
        contract["source_paths"] = ["missing.py"]
    elif case == "extra":
        contract["slug"] = "other"
    elif case == "too_many":
        docs["contract"] = {f"api-{i}": contract for i in range(40)}
    elif case == "empty_title":
        contract["title"] = " "
    elif case == "fixed_delete":
        docs["foundation"]["profile"] = {"op": "delete", "reason": "old", "evidence": ["x"]}
    else:
        docs["gaps"] = {"op": "reuse"}
    with pytest.raises(ValueError):
        check(data)


def test_reuse_delete_update_and_orphaned_reference(data):
    previous = generated(data)
    data["scope"] = "incremental"
    docs = data["documents"]
    reuse = {"op": "reuse"}
    delete = {"op": "delete", "reason": "接口移除", "evidence": ["src/auth.py"]}
    docs["foundation"] = dict.fromkeys(docs["foundation"], reuse)
    docs["domain"]["users"] = docs["gaps"] = reuse
    docs["feature"]["login"]["op"] = "update"
    docs["contract"]["login-api"] = delete
    with pytest.raises(ValueError, match="变更证据"):
        check(data, previous, {"src/api.py"})
    assert [t.key for t in check(data, previous, PATHS).targets.values()] == [("feature", "login")]
    docs["feature"]["login"] = reuse
    docs["domain"]["users"] = delete
    with pytest.raises(ValueError, match="领域"):
        check(data, previous, PATHS)
    docs["domain"] = {}
    with pytest.raises(ValueError, match="处置"):
        check(data, previous, PATHS)


@pytest.mark.parametrize("payload", [
    "[]", "{}", '{"D002":{}}', '{"D001":{}, "D001":{}}',
    '{"D001":{"content":"a","content":"b","source_paths":["src/auth.py"]}}',
    json.dumps({"D001": PROFILE, "D002": BODY}),
    json.dumps({"D001": {**PROFILE, "verified_commit": "a" * 40}}),
    json.dumps({"D001": {**PROFILE, "slug": "forged"}}),
    json.dumps({"D001": {**BODY, "content": " "}}),
    json.dumps({"D001": {**PROFILE, "source_paths": ["src/api.py"]}}),
])
def test_bad_response(data, payload):
    with pytest.raises(ValueError):
        submit({"D001": check(data).targets["D001"]}, payload)


def test_full_rebuild_rejects_reuse_and_incremental_scope(data):
    previous = generated(data)
    for group in data["documents"].values():
        if group:
            for spec in (group.values() if "op" not in group else [group]):
                spec["op"] = "update"
    data["documents"]["foundation"]["profile"] = {"op": "reuse"}
    with pytest.raises(ValueError, match="复用"):
        check(data, previous)
    data["scope"] = "incremental"
    with pytest.raises(ValueError, match="完整规划"):
        parse_plan(json.dumps(data), paths=PATHS, previous=previous, changes=set(),
                   terms=(), require_full=True)


def test_domain_reference_does_not_imply_body_dependency(data):
    assert not check(data).targets["D006"].dependencies
    data["documents"]["feature"]["login"]["requires_body"] = [
        {"kind": "domain", "slug": "users"}, {"kind": "profile"},
    ]
    assert check(data).targets["D006"].dependencies == {("domain", "users"), ("profile", "")}


@pytest.mark.parametrize("case", ["unknown", "duplicate", "self", "cycle", "deleted"])
def test_invalid_body_dependency(data, case):
    docs = data["documents"]
    domain = {"kind": "domain", "slug": "users"}
    feature = {"kind": "feature", "slug": "login"}
    if case == "deleted":
        previous = generated(data)
        for section in ("foundation", "domain", "feature"):
            for spec in docs[section].values():
                spec["op"] = "update"
        docs["gaps"] = {"op": "update", "source_paths": ["src/auth.py"]}
        docs["contract"]["login-api"] = {
            "op": "delete", "reason": "已弃用", "evidence": ["src/auth.py"],
        }
        docs["feature"]["login"]["requires_body"] = [{"kind": "contract", "slug": "login-api"}]
        with pytest.raises(ValueError, match="正文依赖"):
            check(data, previous, PATHS)
        return
    docs["feature"]["login"]["requires_body"] = {
        "unknown": [{"kind": "domain", "slug": "other"}], "duplicate": [domain, domain],
        "self": [feature], "cycle": [domain],
    }[case]
    if case == "cycle":
        docs["domain"]["users"]["requires_body"] = [feature]
    with pytest.raises(ValueError, match="依赖"):
        check(data)


def test_duplicate_planning_key(data):
    raw = json.dumps(data).replace('"contract":', '"contract": {}, "contract":')
    with pytest.raises(ValueError, match="重复键"):
        parse_plan(raw, paths=PATHS, previous=[], changes=set(), terms=())


@pytest.mark.parametrize("request_data", [
    {"action": "list_directory", "path": "."},
    {"action": "list_directory", "path": "src"},
    {"action": "read_file", "path": "src/auth.py", "start_line": 1, "end_line": 2},
    {"action": "search_code", "query": "login", "limit": 20},
    {"action": "search_paths", "query": "auth", "limit": 10},
])
def test_allowed_actions(request_data):
    assert parse_read(json.dumps(request_data), PATHS).model_dump() == request_data


@pytest.mark.parametrize("request_data", [
    {"action": "list_directory", "path": "../src"},
    {"action": "list_directory", "path": "private"},
    {"action": "read_file", "path": "other.py", "start_line": 1, "end_line": 2},
    {"action": "read_file", "path": "src/api.py", "start_line": 3, "end_line": 2},
    {"action": "read_file", "path": "src/api.py", "start_line": True, "end_line": 2},
    {"action": "search_code", "query": "login", "limit": 101},
    {"action": "search_paths", "query": "auth", "limit": 10, "commit": "other"},
    {"action": "shell", "command": "bad"},
])
def test_reject_invalid_actions(request_data):
    with pytest.raises(ValueError):
        parse_read(json.dumps(request_data), PATHS)


def test_profile_template_and_markdown_use_planned_kind(data):
    targets = check(data).targets
    batch = {"D009": targets["D001"], "D001": targets["D002"]}
    template = batch_template(batch)
    assert template["D009"] == {"content": profile_content(None), "source_paths": []}
    assert template["D001"] == {"content": "", "source_paths": []}
    for value in (None, "字" * 300):
        item = {**PROFILE, "content": dict.fromkeys(profile_content(), value)}
        profile, other = submit(batch, json.dumps({"D001": BODY, "D009": item}))
        expected = ["- **项目地址**：https://github.com/example/demo"]
        if value:
            expected.extend(f"- **{label}**：{value}" for label in ("技术栈", "启动方式", "测试 / 构建", "已知约定"))
        assert profile.content.splitlines() == expected
        assert profile.source_paths == ["src/auth.py"] and other.content == BODY["content"]


@pytest.mark.parametrize("value", [
    "字" * 301, "", "   ", False, 42, ["Python"], "private-value",
    "Python\n- **项目地址**：forged", "a\u2028b", "a\rb",
])
def test_profile_rejects_invalid_field_or_injected_markdown(data, value):
    with pytest.raises(ValueError):
        submit({"D001": check(data).targets["D001"]}, json.dumps({"D001": {
            **PROFILE, "content": profile_content(value),
        }}))


@pytest.mark.parametrize("content", [
    "legacy markdown", None, {}, {"tech_stack": "Python"},
    {**profile_content(), "project_url": "https://forged.invalid"},
])
def test_profile_requires_exact_keys(data, content):
    with pytest.raises(ValueError):
        submit({"D001": check(data).targets["D001"]}, json.dumps({"D001": {**PROFILE, "content": content}}))


def test_other_documents_cannot_use_profile_objects(data):
    with pytest.raises(ValueError):
        submit({"D001": check(data).targets["D002"]}, json.dumps({"D001": PROFILE}))
