from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, select

from ai_coding_harness.agent.middleware import role_skills
from ai_coding_harness.agent.middleware.base import MiddlewareServices
from ai_coding_harness.agent.middleware.role_skills import package_for_role
from ai_coding_harness.agent.middleware.skill_validation import SkillToolValidationMiddleware
from ai_coding_harness.agent.profiles import SKILL_CREATOR_FORM, profile_for
from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.config import Settings
from ai_coding_harness.constants.paths import SANDBOX_SKILLS_DIR, draft_root, import_root
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.db.dao import skills
from ai_coding_harness.db.models import (
    AgentSession,
    PlatformSkillVersion,
    PlatformSkillVersionFile,
    User,
)
from ai_coding_harness.db.skill_schema import _normalized_tables
from ai_coding_harness.db.skill_version_schema import upgrade_unified_skill_schema
from ai_coding_harness.sandbox import skill_scripts as scripts
from ai_coding_harness.sandbox.skill_sync import SkillManifest
from ai_coding_harness.sandbox.types import CommandResult
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.service import HarnessService
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.session.skill_drafts import sync_skill_workspace
from ai_coding_harness.tools import github_import
from ai_coding_harness.tools import skills as skill_tools
from ai_coding_harness.tools.skill_args import (
    AssignSkillRolesArgs,
    DownloadGithubPathArgs,
    RunSkillScriptArgs,
    RunSkillTrialArgs,
    SaveSkillDraftArgs,
)
from ai_coding_harness.tools.skills import (
    build_authoring_guide_tool,
    build_skill_dependency_tool,
    build_skill_management,
    build_skill_queries,
)
from tests.agent_middleware import graph_middleware
from tests.interrupt_helpers import submit_choice
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.session_factory import single_repo_session

CASES = [
    {"prompt": "Standardize release notes", "should_trigger": True, "expected": "Changelog"},
    {"prompt": "Explain the build", "should_trigger": False, "expected": "Build explanation"},
]
DOCUMENT = (
    "---\nname: release-notes\ndescription: Write release notes from commits.\n---\n"
    "Use a changelog."
)


@pytest.mark.parametrize(
    ("schema", "arguments", "field"),
    [
        (SaveSkillDraftArgs, {"name": "Invalid Name"}, "name"),
        (SaveSkillDraftArgs, {"name": "release-notes", "kind": "asset"}, "path"),
        (
            SaveSkillDraftArgs,
            {"name": "release-notes", "kind": "asset", "path": "references/source.md"},
            "path",
        ),
        (AssignSkillRolesArgs, {"name": "release-notes", "expected_version": True, "roles": []}, "expected_version"),
        (RunSkillTrialArgs, {"name": "release-notes", "cases": [CASES[0], CASES[0]]}, "cases"),
        (RunSkillScriptArgs, {"path": "scripts/run.py", "inputs": {"../unsafe": "data"}}, "inputs"),
        (DownloadGithubPathArgs, {"repository": "acme/demo", "path": "docs/../unsafe"}, "path"),
    ],
)
def test_skill_tool_args_validate_fields_before_execution(schema, arguments, field):
    with pytest.raises(ValidationError) as exc:
        schema.model_validate(arguments)
    assert any(error["loc"][0] == field for error in exc.value.errors())


class _TrialModel(BaseChatModel):
    role: str
    calls: list[str]

    @property
    def _llm_type(self):
        return "test-skill-role"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(
        self, messages: list[BaseMessage], stop=None, run_manager=None, **_kwargs
    ) -> ChatResult:
        self.calls.append(self.role)
        if isinstance(messages[0], SystemMessage) and "独立的技能试用评估员" in messages[0].content:
            reply = AIMessage(
                content=json.dumps(
                    {
                        "with_skill_passed": True,
                        "baseline_passed": False,
                        "feedback": "Pass",
                    }
                )
            )
        elif isinstance(messages[-1], HumanMessage) and messages[-1].content == "发布 release-notes":
            reply = AIMessage(
                content="",
                tool_calls=[{
                    "id": "publish-through-turn",
                    "name": "bind_and_publish_skill",
                    "args": {"name": "release-notes", "revision": 1},
                }],
            )
        elif isinstance(messages[-1], ToolMessage) and messages[-1].name == "bind_and_publish_skill":
            reply = AIMessage(content=messages[-1].content)
        elif self.role == SKILL_CREATOR_FORM and messages[-1].content == "创建一个技能":
            reply = AIMessage(
                content="",
                tool_calls=[{
                    "id": "invalid-query",
                    "name": "get_skill",
                    "args": {"version": 1, "private-field": "private-value"},
                }],
            )
        elif isinstance(messages[-1], ToolMessage) and messages[-1].tool_call_id == "invalid-query":
            assert messages[-1].status == "error"
            assert "private" not in messages[-1].content
            assert any(
                item["field"] == ["version"] for item in json.loads(messages[-1].content)["details"]["errors"]
            )
            reply = AIMessage(
                content="",
                tool_calls=[{"id": "fixed-query", "name": "get_skill", "args": {}}],
            )
        elif (
            isinstance(messages[-1], HumanMessage)
            and messages[-1].content == "Standardize release notes"
            and "read_skill" in messages[0].content
        ):
            reply = AIMessage(
                content="",
                tool_calls=[
                    {"id": "load-skill", "name": "read_skill", "args": {}},
                ],
            )
        elif (
            isinstance(messages[-1], ToolMessage)
            and messages[-1].name == "read_skill"
            and "scripts/render.py" in messages[-1].content
        ):
            reply = AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "render-invalid",
                        "name": "run_skill_script",
                        "args": {"path": "../trial-private-file", "outputs": ["report.txt"]},
                    }
                ],
            )
        elif (
            isinstance(messages[-1], ToolMessage)
            and messages[-1].tool_call_id == "render-invalid"
        ):
            assert messages[-1].status == "error"
            assert json.loads(messages[-1].content)["details"]["errors"][0]["field"] == ["path"]
            assert "trial-private-file" not in messages[-1].content
            reply = AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "render",
                        "name": "run_skill_script",
                        "args": {"path": "scripts/render.py", "outputs": ["report.txt"]},
                    }
                ],
            )
        else:
            reply = AIMessage(content="Verified response")
        return ChatResult(generations=[ChatGeneration(message=reply)])


class SandboxFiles:
    id = "test-skill-sandbox"

    def __init__(self, root):
        self.root = root
        self.modes = {}

    def local(self, path):
        return self.root / path.lstrip("/")

    async def run(self, command, **kwargs):
        tokens = shlex.split(command)
        if tokens[0] == "mkdir":
            if "&&" in tokens:
                target = self.local(tokens[-1])
                if target.exists():
                    return CommandResult(1, "", "", "")
                target.mkdir(parents=True)
            return CommandResult(0, "", "", "")
        assert tokens[:3] == ["python3", "-I", "-c"]
        inventory_command = len(tokens) == 8 and not tokens[3].startswith("# skill-")
        if tokens[3].startswith("# skill-sync-manifest"):
            manifest = self.local(tokens[4])
            entries, cleanup = json.loads(manifest.read_text(encoding="utf-8"))
            for row in entries:
                row[1] = str(self.local(row[1]).resolve())
                row[2] = str(self.local(row[2]).resolve())
            for row in cleanup:
                row[1] = str(self.local(row[1]).resolve())
            manifest.write_text(json.dumps([entries, cleanup]), encoding="utf-8")
            tokens[4] = str(manifest)
        elif tokens[3].startswith("# skill-clean-published-draft"):
            tokens[4:6] = [str(self.local(path).resolve()) for path in tokens[4:6]]
        elif inventory_command:
            root = tokens[4]
            tokens[4] = str(self.local(root).resolve())
        else:
            root, argv, outputs = json.loads(tokens[4])
            argv[0] = sys.executable
            tokens[4] = json.dumps([str(self.local(root).resolve()), argv, outputs])
        proc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, *tokens[1:]],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        output = proc.stdout
        if inventory_command and not proc.returncode:
            inventory = json.loads(output)
            for row in inventory:
                row[2] = bool(self.modes.get(f"{root}/{row[0]}", 0o644) & 0o111)
            output = json.dumps(inventory)
        return CommandResult(proc.returncode, output, proc.stderr, output)

    async def write_file(self, path, content, *, mode=None):
        file = self.local(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        if mode is not None:
            self.modes[path] = mode

    async def read_bytes(self, path):
        return self.local(path).read_bytes()

    async def read_file(self, path):
        return self.local(path).read_text(encoding="utf-8")

    async def read_optional_file(self, path):
        return await self.read_file(path) if self.local(path).is_file() else None


@pytest.fixture
async def skill_env(tmp_path: Path):
    from ai_coding_harness.constants.paths import ROOT_DIR
    from ai_coding_harness.db.skill_bootstrap import seed_builtin_skills

    settings = Settings(
        _env_file=None,
        database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    async with database._engine.begin() as connection:
        await connection.run_sync(seed_builtin_skills, ROOT_DIR / settings.sandbox_local_skills_dir)
    async with database.session() as db:
        db.add_all(
            [
                User(id=1, username="admin"),
                User(id=2, username="member", role="member"),
            ]
        )
        await db.flush()
        db.add_all([AgentSession(id=index, public_id=uuid4(), user_id=1) for index in range(1, 4)])
    sandbox = SandboxFiles(tmp_path / "sandbox")
    store = InMemoryStore()

    def tools(session_id="work", user_id=1, script_runner=None):
        return {
            entry.name: entry
            for entry in build_skill_management(
                database,
                store,
                sandbox,
                lambda role, actor_id: _TrialModel(role=role, calls=[]),
                session_id,
                user_id,
                script_runner=script_runner,
                session_db_id={"work": 1, "other": 2, "next": 3}[session_id],
                request_actor_id=user_id,
            )
        }

    try:
        yield database, sandbox, tools
    finally:
        await database.dispose()


async def publish_tested(database, tools, revision, *, call_id="publish", roles="planner"):
    publish = tools["bind_and_publish_skill"]
    fields = publish.tool_call_schema.model_json_schema()["properties"]
    assert "tool_call_id" not in fields
    assert fields["revision"]["description"]
    builder = StateGraph(MessagesState)
    builder.add_node(
        "approve", ToolNode([publish], awrap_tool_call=SkillToolValidationMiddleware().awrap_tool_call)
    )
    builder.add_edge(START, "approve")
    builder.add_edge("approve", END)
    agent = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "test-approval"}}
    result = await agent.ainvoke(
        {
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": call_id,
                            "name": publish.name,
                            "args": {"name": "release-notes", "revision": revision},
                        }
                    ],
                )
            ]
        },
        config,
    )
    if not result.get("__interrupt__"):
        return json.loads(result["messages"][-1].content)
    item = result["__interrupt__"][0]
    assert item.value["kind"] == "skill_publish"
    approval_id = item.value["approval_id"]
    choice = "allow:" + roles
    async with database.session() as db:
        row = await interrupts.get_request(db, session_id=1, interrupt_id=approval_id, lock=True)
        await interrupts.dao.bind_checkpoint(
            db, session_id=1, interrupt_id=row.id, graph_interrupt_id=item.id, continuation={},
        )
        await submit_choice(db, row, choice)
        await interrupts.begin_resume(db, row=row, choice=choice)
    result = await agent.ainvoke(
        Command(resume={item.id: {"approval_id": approval_id, "choice": choice}}), config
    )
    return json.loads(result["messages"][-1].content)


async def test_skill_dependency_checks_and_installs_into_session():
    root = "/ai_coding/skill-creator/dependencies/work"
    calls = []
    installed = False

    async def run(command, **kwargs):
        nonlocal installed
        calls.append((command, kwargs))
        if "command -v" in command:
            return (
                CommandResult(0, root + "/bin/agent-reach", "", "")
                if installed
                else (CommandResult(1, "", "", ""))
            )
        if "uv tool install" in command:
            installed = True
        return CommandResult(0, "1.2.3", "", "")

    dependency = build_skill_dependency_tool(SimpleNamespace(run=run), "work")
    assert await dependency.ainvoke({"command": "agent-reach"}) == {"available": False}
    result = await dependency.ainvoke(
        {
            "command": "agent-reach",
            "action": "install",
            "package": "agent-reach",
            "release_url": "https://github.com/Panniantong/Agent-Reach/releases/latest/download/agent-reach.zip",
        }
    )
    assert result["verified"] and result["installed"]
    install, options = next((cmd, opts) for cmd, opts in calls if "uv tool install" in cmd)
    assert "cd -- " + root in install
    assert options["envs"]["UV_TOOL_BIN_DIR"] == root + "/bin"
    reused = await dependency.ainvoke(
        {
            "command": "agent-reach",
            "action": "install",
            "package": "agent-reach",
        }
    )
    assert reused["installed"] is False
    calls_before_validation = list(calls)
    with pytest.raises(ValidationError, match="release_url"):
        await dependency.ainvoke(
            {
                "command": "agent-reach",
                "action": "install",
                "package": "agent-reach",
                "release_url": "https://example.org/agent-reach.zip",
            }
        )
    assert calls == calls_before_validation
    assert sum("uv tool install" in cmd for cmd, _ in calls) == 1


async def test_complete_skill_package_runs_script_and_preserves_resources(
    skill_env, tmp_path, monkeypatch
):
    database, sandbox, tools = skill_env
    executions = []

    class DisposableProvider:
        async def create(self, *, session_id, initialize, network_policy):
            assert not initialize and network_policy.default_action == "deny"
            execution = SandboxFiles(tmp_path / session_id)
            executions.append(execution)
            return execution

        async def destroy(self, execution):
            execution.destroyed = True

    def provider(settings, *, persistent_projects):
        assert not persistent_projects
        return DisposableProvider()

    monkeypatch.setattr(scripts, "build_sandbox_provider", provider)
    runner = scripts.build_script_runner(Settings(_env_file=None))
    manager = tools(script_runner=runner)
    source = f"{import_root('work')}/download/release-notes"
    preview = DOCUMENT.replace("\n---\nUse", "\nallowed-tools: Bash\n---\nUse")
    binary = b"\x89PNG\x00\xff\r\n"
    await sandbox.write_file(f"{source}/SKILL.md", preview)
    await sandbox.write_file(f"{source}/LICENSE", "Example license")
    await sandbox.write_file(f"{source}/assets/template.json", b'{"heading":"Changelog"}')
    await sandbox.write_file(f"{source}/assets/logo.png", binary)
    await sandbox.write_file(
        f"{source}/scripts/render.py",
        "import json\nfrom pathlib import Path\n"
        "heading = json.loads(Path('assets/template.json').read_text())['heading']\n"
        "Path('report.txt').write_text(heading)\n",
        mode=0o755,
    )
    imported = await manager["import_skill_draft"].ainvoke({"source": source})
    assert "assets/logo.png" in imported["files"]
    cases = [{**CASES[0], "scripts": ["scripts/render.py"]}, CASES[1]]
    saved = await manager["save_skill_draft"].ainvoke({"name": "release-notes"})
    assert saved["revision"] == 1, saved
    trial = {"name": "release-notes", "cases": cases}
    report = await manager["run_skill_trial"].ainvoke(trial)
    assert report["passed"], report
    run = report["cases"][0]["script_results"]["scripts/render.py"]
    assert run["exit_code"] == 0 and run["outputs"]["report.txt"]["text"] == "Changelog"
    assert all(execution.destroyed for execution in executions)

    draft = f"{draft_root('work')}/release-notes"
    await sandbox.write_file(f"{draft}/assets/logo.png", binary + b"next")
    await manager["save_skill_draft"].ainvoke(
        {
            "name": "release-notes",
            "kind": "asset",
            "path": "assets/logo.png",
            "expected_revision": 1,
        }
    )
    assert "error" in await publish_tested(database, manager, 2)
    await sandbox.write_file(f"{draft}/assets/logo.png", binary)
    await manager["save_skill_draft"].ainvoke({"name": "release-notes", "expected_revision": 2})
    assert (await manager["run_skill_trial"].ainvoke(trial))["passed"]
    assert (await publish_tested(database, manager, 3))["version"] == 1
    snapshot = await sync_skill_workspace(
        database, sandbox, SimpleNamespace(), None, published_root="/skills", include_drafts=False,
    )
    identifiers = snapshot.catalog["planner"]
    version = next(item for item in identifiers if item["name"] == "release-notes")
    loaded = version["path"].removesuffix("/SKILL.md")
    assert await sandbox.read_bytes(f"{loaded}/assets/logo.png") == binary
    assert sandbox.modes[f"{loaded}/scripts/render.py"] == 0o755
    assert await sandbox.read_file(f"{loaded}/LICENSE") == "Example license"
    assert ("coder", "release-notes") not in snapshot.versions
    checkout = await tools("next")["checkout_skill_draft"].ainvoke({"name": "release-notes"})
    assert await sandbox.read_bytes(f"{checkout['path']}/assets/logo.png") == binary


async def test_skill_creator_loads_local_specification(tmp_path: Path):
    from ai_coding_harness.constants.paths import ROOT_DIR

    sandbox = SandboxFiles(tmp_path)
    source = ROOT_DIR / "sandbox" / "skill-creator" / "guides" / "specification.md"
    specification = source.read_text(encoding="utf-8")
    assert specification.startswith("# Specification\n")
    await sandbox.write_file("/ai_coding/skill-creator/guides/specification.md", specification)

    guide = build_authoring_guide_tool(sandbox)
    assert await guide.ainvoke({"section": "specification"}) == specification


async def test_skill_creator_graph_uses_the_chat_checkpoint_and_loads_guides(
    skill_env, monkeypatch
):
    database, sandbox, _ = skill_env
    checkpointer = InMemorySaver()
    settings = Settings(_env_file=None, context_summary_enabled=False)
    await sandbox.write_file("/ai_coding/skill-creator/guides/test-cases.md", "Preinstalled cases")

    @tool
    def web_search_tool(query: str) -> str:
        """Return a stub search result."""
        return query

    @tool
    def fetch_url(url: str) -> str:
        """Return a stub page."""
        return url

    manager = SimpleNamespace(
        settings_for=lambda session: settings,
        _model_for=lambda role, actor_id: _TrialModel(role=role, calls=[]),
        _skill_model_for=lambda role, actor_id: _TrialModel(role=role, calls=[]),
        _middleware_services=MiddlewareServices(database, None, None, lambda role, actor_id: None),
        _store=InMemoryStore(),
        _db=database,
        _checkpointer=checkpointer,
        _web_search=web_search_tool,
        _fetch_url=fetch_url,
    )
    runtime = SimpleNamespace(sandbox=sandbox, backend=OpenSandboxBackend(sandbox))
    session = single_repo_session(
        public_id="work", db_id=1, repo=RepoSpec(platform=Platform.GITHUB, owner="acme", repo="demo"), user_id=1
    )
    model_tools = set()

    def capture_tools(model, tools, **kwargs):
        model_tools.update(item["name"] if isinstance(item, dict) else item.name for item in tools)
        return model

    monkeypatch.setattr(_TrialModel, "bind_tools", capture_tools)
    catalog_query = AsyncMock(wraps=skill_tools.library.catalog)
    monkeypatch.setattr(skill_tools.library, "catalog", catalog_query)
    config = {"configurable": {"thread_id": "work"}}
    session.request_actor_id = session.user_id
    query = AsyncMock(wraps=skills.published_manifests)
    monkeypatch.setattr(skills, "published_manifests", query)
    agent = SessionManager.get_agent(manager, runtime, session, profile_for("skill-manager"))
    query.assert_not_awaited()
    turn = TurnContext(session, runtime, TurnRequest(message="创建一个技能"))
    first_result = await agent.ainvoke({"messages": [HumanMessage(content="创建一个技能")]}, config, context=turn)
    query.assert_awaited_once_with(database)
    assert turn.skills.initialized and turn.skills.published_versions
    catalog_query.assert_awaited_once_with(database, None)
    assert [
        (message.tool_call_id, message.status)
        for message in first_result["messages"] if isinstance(message, ToolMessage)
    ] == [("invalid-query", "error"), ("fixed-query", "success")]
    next_agent = SessionManager.get_agent(manager, runtime, session, profile_for("skill-manager"))
    result = await next_agent.ainvoke(
        {"messages": [HumanMessage(content="确认")]}, config,
        context=TurnContext(session, runtime, TurnRequest(message="确认")),
    )
    assert query.await_count == 2
    assert [
        message.content for message in result["messages"] if isinstance(message, HumanMessage)
    ] == [
        "创建一个技能",
        "确认",
    ]
    assert result["messages"][-1].content == "Verified response"
    assert {
        "web_search_tool", "fetch_url", "download_github_path", "load_skill_creator_guide",
        "save_skill_draft", "run_skill_trial", "bind_and_publish_skill", "get_skill",
    } <= model_tools
    assert not {"execute", "task", "create_pr", "run_assigned_skill_script"} & model_tools
    guide = build_authoring_guide_tool(sandbox)
    assert await guide.ainvoke({"section": "test-cases"}) == "Preinstalled cases"
    assert await sandbox.read_optional_file("/ai_coding/skill-creator/INDEX.md") is None


@pytest.mark.parametrize(
    "path,files",
    [
        ("guides/readme.md", ["guides/readme.md"]),
        ("guides", ["guides/pic.bin", "guides/readme.md"]),
    ],
)
async def test_github_import_pins_commit_and_downloads_requested_paths(
    path,
    files,
    tmp_path,
    monkeypatch,
):
    root, folder, commit = "1" * 40, "2" * 40, "3" * 40
    requested = []

    def api(request):
        assert request.url.host == "api.github.com"
        endpoint = request.url.path.removeprefix("/repos/acme/demo")
        if endpoint == "/commits/docs/v2":
            return httpx.Response(200, json={"sha": commit, "commit": {"tree": {"sha": root}}})
        if endpoint == f"/git/trees/{root}":
            return httpx.Response(
                200,
                json={
                    "tree": [{"path": "guides", "type": "tree", "sha": folder}],
                    "truncated": False,
                },
            )
        if endpoint == f"/git/trees/{folder}":
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": "readme.md", "type": "blob", "mode": "100644", "size": 4},
                        {"path": "pic.bin", "type": "blob", "mode": "100644", "size": 2},
                    ],
                    "truncated": False,
                },
            )
        assert request.url.params["ref"] == commit
        assert request.headers["Accept"] == "application/vnd.github.raw+json"
        requested.append(endpoint.removeprefix("/contents/"))
        return httpx.Response(200, content=b"docs" if endpoint.endswith(".md") else b"\x00\xff")

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        github_import.httpx,
        "AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(api), **kwargs),
    )
    sandbox = SandboxFiles(tmp_path)
    download = github_import.build_github_download_tool(sandbox, "here")
    result = await download.ainvoke({"repository": "acme/demo", "path": path, "ref": "docs/v2"})
    assert result["commit"] == commit
    assert result["files"] == sorted(requested) == files
    assert result["path"].startswith("/ai_coding/skill-creator/imports/here/")
    assert sandbox.local(result["path"]).exists()
    if path == "guides":
        assert (sandbox.local(result["path"]) / "pic.bin").read_bytes() == b"\x00\xff"


async def test_trial_and_publish_are_bound_to_the_session_draft(skill_env):
    database, sandbox, tools = skill_env
    root = f"{draft_root('work')}/release-notes"
    await sandbox.write_file(f"{root}/SKILL.md", DOCUMENT)
    await sandbox.write_file(f"{root}/references/check.md", "Check the version.")
    trial = {"name": "release-notes", "cases": CASES}
    target = {"name": "release-notes"}

    assert "error" in await tools(user_id=2)["run_skill_trial"].ainvoke(trial)
    assert "error" in await tools("other")["run_skill_trial"].ainvoke(trial)
    assert "error" in await publish_tested(database, tools(), 1)
    assert (await tools()["save_skill_draft"].ainvoke(target))["revision"] == 1

    report = await tools()["run_skill_trial"].ainvoke(trial)
    assert report["passed"], report
    assert {entry["triggered"] for entry in report["cases"]} == {True, False}
    await sandbox.write_file(f"{root}/references/check.md", "Check the upgrade path.")
    assert (await tools()["save_skill_draft"].ainvoke({**target, "expected_revision": 1}))[
        "revision"
    ] == 2
    assert "error" in await publish_tested(database, tools(), 2)

    assert (await tools()["run_skill_trial"].ainvoke(trial))["passed"]
    published = await publish_tested(database, tools(), 2)
    assert published == {"name": "release-notes", "version": 1, "roles": ["planner"]}
    assert await publish_tested(database, tools(), 2) == published
    query = build_skill_queries(database)[0]
    assert (await query.ainvoke(target))["references"] == {
        "references/check.md": "Check the upgrade path.",
    }


@pytest.mark.parametrize("expired", [False, True], ids=["current", "expired"])
async def test_skill_publish_resumes_through_chat_approval(skill_env, expired):
    database, sandbox, tools = skill_env
    manager_tools = tools()
    name = "release-notes"
    await sandbox.write_file(f"{draft_root('work')}/{name}/SKILL.md", DOCUMENT)
    assert (await manager_tools["save_skill_draft"].ainvoke({"name": name}))["revision"] == 1
    assert (await manager_tools["run_skill_trial"].ainvoke({"name": name, "cases": CASES}))["passed"]

    agent = create_agent(
        _TrialModel(role=SKILL_CREATOR_FORM, calls=[]),
        [manager_tools["bind_and_publish_skill"]],
        middleware=[SkillToolValidationMiddleware()],
        checkpointer=InMemorySaver(),
    )
    runtime = SimpleNamespace(backend=None, sandbox=sandbox)
    profile = profile_for("skill-manager")

    def get_agent(_runtime, _session, selected_profile):
        assert selected_profile == profile
        return agent

    manager = SimpleNamespace(
        thread_id=SessionManager.thread_id,
        ensure_runtime=AsyncMock(return_value=runtime),
        get_agent=get_agent,
    )
    settings = Settings(_env_file=None, context_summary_enabled=False)
    service = HarnessService(settings=settings, manager=manager, database=database)
    session = single_repo_session(
        public_id="work",
        db_id=1,
        repo=RepoSpec(platform=Platform.GITHUB, owner="acme", repo="demo"),
        user_id=1,
    )
    message = "发布 release-notes"
    before = [
        event async for event in service._executor.execute(
            TurnContext(session, runtime, TurnRequest(message=message)), "skill-manager", (),
            agent=agent, graph_input={"messages": [{"role": "user", "content": message}]},
        )
    ]
    [approval] = [event["approval"] for event in before if event["type"] == "approval"]
    approval_id = approval["approval_id"]
    assert before[-1] == {"type": "done", "paused": True}
    async with database.session() as db:
        row = await interrupts.get_request(db, session_id=1, interrupt_id=approval_id)
        assert row.continuation["intent"] == "skill-manager"
        assert row.continuation["message"] == message
        if expired:
            from ai_coding_harness.server.interrupts import delivery
            from ai_coding_harness.server.interrupts.schema import InterruptDecision

            row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await db.flush()
            await delivery.submit(db, row, InterruptDecision("expired", {"decision": "expired"}), expired=True)
        else:
            await submit_choice(db, row, "allow:planner")

    after = [
        event async for event in service.resume_interrupt(session, approval_id, "expired" if expired else "allow:planner")
    ]
    assert after[-1] == {"type": "done"}
    assert not any(event["type"] == "error" for event in after)
    assert await service.pending_interrupt(session) is None
    query = build_skill_queries(database)[0]
    result = await query.ainvoke({"name": name})
    if expired:
        assert "error" in result
        assert any("发布确认无效或已过期" in event.get("content", "") for event in after)
    else:
        assert result["roles"] == ["planner"]
    async with database.session() as db:
        row = await interrupts.get_request(db, session_id=1, interrupt_id=approval_id)
        assert row.status == ("expired" if expired else "completed")
        assert row.completed_at is not None


async def test_recreated_sandbox_only_loads_drafts_for_the_request_owner(skill_env, tmp_path):
    database, original, tools = skill_env
    root = f"{draft_root('work')}/release-notes"
    await original.write_file(f"{root}/SKILL.md", DOCUMENT)
    await original.write_file(f"{root}/assets/image.bin", b"\x00\xff")
    assert (await tools()["save_skill_draft"].ainvoke({"name": "release-notes"}))["revision"] == 1
    recreated = SandboxFiles(tmp_path / "recreated")
    session = SimpleNamespace(public_id="work", db_id=1, user_id=1)
    await sync_skill_workspace(database, recreated, session, None)
    await sync_skill_workspace(database, recreated, session, 2)
    assert await recreated.read_optional_file(f"{root}/SKILL.md") is None
    await sync_skill_workspace(database, recreated, session, 1)
    assert await recreated.read_file(f"{root}/SKILL.md") == DOCUMENT
    assert await recreated.read_bytes(f"{root}/assets/image.bin") == b"\x00\xff"


async def test_recreated_sandbox_skips_published_draft_until_edited(skill_env, tmp_path):
    database, original, tools = skill_env
    manager = tools()
    root = f"{draft_root('work')}/release-notes"
    await original.write_file(f"{root}/SKILL.md", DOCUMENT)
    assert (await manager["save_skill_draft"].ainvoke({"name": "release-notes"}))["revision"] == 1
    assert (await manager["run_skill_trial"].ainvoke({"name": "release-notes", "cases": CASES}))["passed"]
    assert (await publish_tested(database, manager, 1))["version"] == 1

    recreated = SandboxFiles(tmp_path / "recreated")
    session = SimpleNamespace(public_id="work", db_id=1, user_id=1)
    await sync_skill_workspace(database, recreated, session, 1)
    assert await recreated.read_optional_file(f"{root}/SKILL.md") is None

    updated = DOCUMENT + "\nUnpublished draft change.\n"
    await original.write_file(f"{root}/SKILL.md", updated)
    saved = await manager["save_skill_draft"].ainvoke(
        {"name": "release-notes", "base_version": 1}
    )
    assert saved["revision"] == 1
    await sync_skill_workspace(database, recreated, session, 1)
    assert await recreated.read_file(f"{root}/SKILL.md") == updated


async def test_global_draft_name_and_in_place_publish_repair_with_one_batch(skill_env, monkeypatch):
    database, sandbox, tools = skill_env
    name = "release-notes"
    work = f"{draft_root('work')}/{name}"
    other = f"{draft_root('other')}/{name}"
    await sandbox.write_file(f"{work}/SKILL.md", DOCUMENT)
    await sandbox.write_file(f"{work}/assets/file.bin", b"bytes")
    await sandbox.write_file(f"{other}/SKILL.md", DOCUMENT)
    from tests.turn_context import tool_config, turn_context

    context = turn_context()
    context.execution_audit = SimpleNamespace(run_id=str(uuid4()))
    saved = await tools()["save_skill_draft"].ainvoke(
        {"name": name}, config=tool_config(context),
    )
    assert saved["revision"] == 1
    conflict = await tools("other")["save_skill_draft"].ainvoke({"name": name})
    assert "同名活跃草稿" in conflict["error"]
    assert "error" in await tools("other")["get_skill_draft"].ainvoke({"name": name})

    async with database.session() as db:
        draft = await db.scalar(select(PlatformSkillVersion).where(PlatformSkillVersion.name == name))
        assert (draft.status, draft.session_id, draft.user_id, draft.run_id) == (
            "draft", 1, 1, context.execution_audit.run_id,
        )
        files = select(PlatformSkillVersionFile.id).where(PlatformSkillVersionFile.version_id == draft.id)
        before = list(await db.scalars(files.order_by(PlatformSkillVersionFile.id)))

    assert (await tools()["run_skill_trial"].ainvoke({"name": name, "cases": CASES}))["passed"]
    assert (await publish_tested(database, tools(), 1)) == {"name": name, "version": 1, "roles": ["planner"]}
    async with database.session() as db:
        official = await db.get(PlatformSkillVersion, draft.id)
        assert (official.status, official.version) == ("published", 1)
        assert list(await db.scalars(files.order_by(PlatformSkillVersionFile.id))) == before
    assert await sandbox.read_optional_file(f"{work}/SKILL.md") is None
    assert await sandbox.read_file(f"{other}/SKILL.md") == DOCUMENT

    pending = f"{draft_root('work')}/next-notes"
    await sandbox.write_file(f"{pending}/SKILL.md", DOCUMENT.replace(name, "next-notes"))
    await sandbox.write_file(f"{pending}/assets/pending.bin", b"pending")
    assert (await tools()["save_skill_draft"].ainvoke({"name": "next-notes"}))["revision"] == 1
    # A matching marker alone cannot hide missing files.
    manifest = SkillManifest.published(
        SANDBOX_SKILLS_DIR, version_id=official.id, name=name, digest=official.digest, paths=(),
    )
    published, marker = manifest.directory, manifest.ready_path
    assert await sandbox.read_file(marker) == official.digest
    sandbox.local(f"{published}/assets/file.bin").unlink()
    sandbox.local(f"{pending}/assets/pending.bin").unlink()
    run = AsyncMock(wraps=sandbox.run)
    monkeypatch.setattr(sandbox, "run", run)
    from ai_coding_harness.sandbox import skill_sync

    load_packages = AsyncMock(wraps=skills.load_packages)
    monkeypatch.setattr(skill_sync, "load_packages", load_packages)
    session = SimpleNamespace(public_id="work", db_id=1, user_id=1)
    # Fill built-ins before checking selective repair.
    await sync_skill_workspace(database, sandbox, session, 1, published_root=SANDBOX_SKILLS_DIR)
    assert run.await_count == 1
    assert await sandbox.read_bytes(f"{published}/assets/file.bin") == b"bytes"
    assert await sandbox.read_bytes(f"{pending}/assets/pending.bin") == b"pending"
    load_packages.reset_mock()
    run.reset_mock()
    await sync_skill_workspace(database, sandbox, session, 1, published_root=SANDBOX_SKILLS_DIR)
    assert run.await_count == 1
    load_packages.assert_not_awaited()
    assert (await tools("other")["save_skill_draft"].ainvoke({"name": name, "base_version": 1}))["revision"] == 1


async def test_skill_publish_defers_draft_cleanup_until_sandbox_refresh_succeeds(skill_env, monkeypatch):
    database, sandbox, tools = skill_env
    name = "release-notes"
    work = f"{draft_root('work')}/{name}"
    await sandbox.write_file(f"{work}/SKILL.md", DOCUMENT)
    assert (await tools()["save_skill_draft"].ainvoke({"name": name}))["revision"] == 1
    assert (await tools()["run_skill_trial"].ainvoke({"name": name, "cases": CASES}))["passed"]
    write_file = sandbox.write_file

    async def fail_publish_write(path, content, **kwargs):
        if path.startswith(f"{SANDBOX_SKILLS_DIR}/_platform/"):
            raise OSError("temporary failure")
        await write_file(path, content, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "write_file", fail_publish_write)
        result = await publish_tested(database, tools(), 1)
    assert result["version"] == 1 and result["sync_pending"]
    assert await sandbox.read_file(f"{work}/SKILL.md") == DOCUMENT
    session = SimpleNamespace(public_id="work", db_id=1, user_id=1)
    await sync_skill_workspace(database, sandbox, session, 1, published_root=SANDBOX_SKILLS_DIR)
    [official] = await skills.catalog(database, name)
    manifest = SkillManifest.published(
        SANDBOX_SKILLS_DIR, version_id=official.version.id, name=name, digest=official.version.digest, paths=(),
    )
    directory, marker = manifest.directory, manifest.ready_path
    assert await sandbox.read_file(f"{directory}/SKILL.md") == DOCUMENT
    assert await sandbox.read_file(marker) == official.version.digest
    assert await sandbox.read_optional_file(f"{work}/SKILL.md") is None


@pytest.mark.parametrize("duplicate", [False, True])
def test_unified_skill_schema_migrates_legacy_data_and_checks_duplicates(duplicate):
    engine = create_engine(postgres_url())
    skills_table, versions, roles, files, drafts, draft_files = _normalized_tables()
    metadata = skills_table.metadata
    with engine.begin() as connection:
        for table in (metadata.tables["users"], metadata.tables["sessions"],
                      skills_table, versions, roles, files, drafts, draft_files):
            table.create(connection)
        connection.execute(metadata.tables["users"].insert().values(id=1))
        connection.execute(metadata.tables["sessions"].insert(), [{"id": 1}, {"id": 2}])
        connection.execute(skills_table.insert().values(id=1, name="release-notes"))
        connection.execute(versions.insert().values(
            id=12, skill_id=1, version=4, description="Official", digest="a" * 64,
            creation_run_id=str(uuid4()), published_by_user_id=1,
        ))
        connection.execute(skills_table.update().values(current_version_id=12))
        connection.execute(files.insert().values(
            version_id=12, path="SKILL.md", kind="skill", content=b"official", executable=False,
        ))
        connection.execute(drafts.insert().values(
            id=5, session_id=1, owner_user_id=1, name="release-notes", revision=3, base_version=4,
        ))
        connection.execute(draft_files.insert().values(
            draft_id=5, path="SKILL.md", kind="skill", content=DOCUMENT.encode(), executable=False,
        ))
        if duplicate:
            connection.execute(drafts.insert().values(
                id=6, session_id=2, owner_user_id=1, name="release-notes", revision=1,
            ))
            with pytest.raises(RuntimeError, match=r"release-notes \(2\)"):
                upgrade_unified_skill_schema(connection)
            assert inspect(connection).has_table(drafts.name)
            assert "status" not in {col["name"] for col in inspect(connection).get_columns(versions.name)}
            return

        upgrade_unified_skill_schema(connection)
        upgrade_unified_skill_schema(connection)
        version_table = PlatformSkillVersion.__table__
        rows = connection.execute(select(version_table)).all()
        assert len(rows) == 2
        by_status = {row.status: row for row in rows}
        official, draft = by_status["published"], by_status["draft"]
        assert (official.id, official.version, official.status, official.user_id) == (12, 4, "published", 1)
        assert (draft.status, draft.session_id, draft.user_id, draft.revision, draft.base_version) == (
            "draft", 1, 1, 3, 4,
        )
        assert connection.scalar(select(skills_table.c.current_version_id)) == 12
        assert dict(connection.execute(select(files.c.version_id, files.c.content)).all()) == {
            12: b"official", draft.id: DOCUMENT.encode(),
        }
        assert not inspect(connection).has_table(drafts.name)
        assert not inspect(connection).has_table(draft_files.name)


async def test_role_loading_refreshes_from_database_after_assignment_and_delete(
    skill_env, monkeypatch
):
    database, sandbox, tools = skill_env
    root = f"{draft_root('work')}/release-notes"
    await sandbox.write_file(f"{root}/SKILL.md", DOCUMENT)
    assert (await tools()["save_skill_draft"].ainvoke({"name": "release-notes"}))["revision"] == 1
    assert (
        await tools()["run_skill_trial"].ainvoke(
            {
                "name": "release-notes",
                "cases": CASES,
            }
        )
    )["passed"]
    assert (await publish_tested(database, tools(), 1))["version"] == 1

    async def new_turn():
        return await sync_skill_workspace(
            database, sandbox, SimpleNamespace(), None, published_root="/skills", include_drafts=False,
        )

    catalog_query = AsyncMock(wraps=skills.published_manifests)
    monkeypatch.setattr(skills, "published_manifests", catalog_query)
    from tests.turn_context import turn_context

    runtime = SimpleNamespace(context=turn_context())
    runtime.context.skills = await new_turn()
    profile = profile_for("coding")
    model = _TrialModel(role=profile.form, calls=[])
    backend = OpenSandboxBackend(sandbox)
    settings = Settings(_env_file=None, context_summary_enabled=False)
    main, planner, coder = [
        next(
            middleware for middleware in graph_middleware(role, model, profile=profile, settings=settings, backend=backend)
            if isinstance(middleware, role_skills.RoleSkillsMiddleware)
        )
        for role in ("main", "planner", "coder")
    ]
    await main.abefore_agent({}, runtime, {})
    planner_state = await planner.abefore_agent({}, runtime, {})
    await coder.abefore_agent({}, runtime, {})
    catalog_query.assert_awaited_once()
    assert {"release-notes", "repo-bootstrap-analysis"} <= {
        item["name"] for item in planner_state["skills_metadata"]
    }
    change = await tools()["assign_skill_roles"].ainvoke(
        {
            "name": "release-notes",
            "roles": ["coder"],
            "expected_version": 1,
        }
    )
    assert change["roles"] == ["coder"]
    refreshed = await new_turn()
    assert "release-notes" not in {item["name"] for item in refreshed.catalog.get("planner", [])}
    assert "release-notes" in {item["name"] for item in refreshed.catalog["coder"]}
    assert catalog_query.await_count == 2

    result = await tools()["delete_skill"].ainvoke({"name": "release-notes", "expected_version": 1})
    assert result["deleted"]
    assert "release-notes" not in {item["name"] for item in (await new_turn()).catalog.get("coder", [])}


@pytest.mark.parametrize("migrated", [False, True])
async def test_requirement_clarifier_is_loaded_by_plan_and_planner_only(skill_env, migrated):
    from ai_coding_harness.agent.middleware.base import MiddlewareContext
    from ai_coding_harness.core.skill_spec import DEFAULT_BUILTINS
    from tests.agent_middleware import middleware_context
    from tests.turn_context import turn_context

    database, sandbox, _ = skill_env
    assert DEFAULT_BUILTINS["requirement-clarifier"] == {"planner"}
    if migrated:
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        from tests.test_requirement_clarifier_migration import MIGRATION

        def migrate(connection):
            from sqlalchemy import MetaData, Table

            metadata = MetaData()
            catalog = Table("platform_skills", metadata, autoload_with=connection)
            roles = Table("platform_skill_roles", metadata, autoload_with=connection)
            skill_id = connection.scalar(select(catalog.c.id).where(catalog.c.name == "requirement-clarifier"))
            version_id = connection.scalar(select(catalog.c.current_version_id).where(catalog.c.id == skill_id))
            connection.execute(roles.delete().where(roles.c.skill_id == skill_id))
            connection.execute(roles.insert().values(skill_id=skill_id, role="qa"))
            with Operations.context(MigrationContext.configure(connection)):
                MIGRATION["upgrade"]()
                MIGRATION["upgrade"]()
            assert connection.scalar(select(catalog.c.current_version_id).where(catalog.c.id == skill_id)) == version_id

        async with database._engine.begin() as connection:
            await connection.run_sync(migrate)
    turn = turn_context()
    turn.skills = await sync_skill_workspace(
        database, sandbox, SimpleNamespace(), None, published_root="/skills", include_drafts=False,
    )
    runtime = SimpleNamespace(context=turn)
    for intent, role, expected in (("qa", "main", False), ("plan", "main", True),
                                   ("coding", "planner", True), ("coding", "coder", False)):
        context: MiddlewareContext = middleware_context(role, SimpleNamespace(), intent=intent, backend=SimpleNamespace())
        middleware = role_skills.RoleSkillsMiddleware.build(context)
        stale = {"skills_metadata": [{"name": "requirement-clarifier", "path": "/old/SKILL.md"}]}
        state = await middleware.abefore_agent(stale, runtime, {})
        assert ("requirement-clarifier" in {item["name"] for item in state["skills_metadata"]}) == expected
        assert ((middleware._role, "requirement-clarifier") in turn.skills.versions) == expected


async def test_turn_skill_snapshot_reuses_all_publications_across_roles(monkeypatch):
    from ai_coding_harness.server.turn.continuation import TurnContinuation
    from tests.turn_context import turn_context

    context = turn_context()
    monkeypatch.setattr(role_skills, "current_turn", lambda: context)
    version = SimpleNamespace(id=7, name="compile", description="build", digest="digest")
    unassigned = SimpleNamespace(id=8, name="other", description="test", digest="other")
    query = AsyncMock(return_value=[
        skills.PublishedManifest(version, ("coder",), ("SKILL.md",)),
        skills.PublishedManifest(unassigned, (), ("SKILL.md",)),
    ])
    drafts = AsyncMock()
    monkeypatch.setattr(skills, "published_manifests", query)
    monkeypatch.setattr(skills, "draft_manifests", drafts)
    sandbox = SimpleNamespace(
        write_file=AsyncMock(), run=AsyncMock(return_value=SimpleNamespace(ok=True, stdout="[{},[]]")),
    )
    context.skills = await sync_skill_workspace(
        None, sandbox, context.session, 1, published_root="/skills", include_drafts=False,
    )
    assert [entry[1] for entry in json.loads(sandbox.write_file.call_args.args[1])[0]] == [
        "/skills/_platform/digest/compile", "/skills/_platform/other/other",
    ]
    runtime = SimpleNamespace(context=context)
    for role in ("qa", "orchestrate", "planner", "coder"):
        middleware = role_skills.RoleSkillsMiddleware(None, "/skills", role, database=None)
        state = await middleware.abefore_agent({}, runtime, {})
        assert [item["name"] for item in state["skills_metadata"]] == (["compile"] if role == "coder" else [])
    query.assert_awaited_once()
    drafts.assert_not_awaited()
    sandbox.run.assert_awaited_once()
    collector = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(text="", parts=[], run_events=[]),
        run_log=SimpleNamespace(usage_snapshot=dict),
    )
    checkpoint = TurnContinuation.capture(context, collector, ())
    restored = TurnContinuation.from_details(json.loads(json.dumps(checkpoint.to_details())))
    context = restored.restore_context(context.session, context.runtime, message="继续")
    package = AsyncMock(return_value=object())
    monkeypatch.setattr(role_skills, "load_package", package)
    assert await package_for_role(None, "qa", "compile") is None
    assert await package_for_role(None, "coder", "compile") is package.return_value
    package.assert_awaited_once_with(None, 7)


async def test_published_manifests_keep_old_versions_addressable(skill_env):
    from ai_coding_harness.db.models import PlatformSkill, PlatformSkillRole

    database, *_ = skill_env
    name = "manifest-test"
    async with database.session() as db:
        skill = PlatformSkill(name=name)
        db.add(skill)
        await db.flush()
        old = PlatformSkillVersion(
            skill_id=skill.id, name=name, version=1, description="Old", digest="a" * 64,
        )
        current = PlatformSkillVersion(
            skill_id=skill.id, name=name, version=2, description="Current", digest="b" * 64,
        )
        db.add_all([old, current, PlatformSkillRole(skill_id=skill.id, role="coder")])
        await db.flush()
        skill.current_version_id = current.id
        old_id, current_id = old.id, current.id
        for item in (old, current):
            db.add(PlatformSkillVersionFile(
                version_id=item.id, path="SKILL.md", kind="skill",
                content=DOCUMENT.encode("utf-8"), executable=False,
            ))

    matches = [item for item in await skills.published_manifests(database) if item.version.name == name]
    current, = matches
    assert current.version.id == current_id
    assert current.roles == ("coder",)
    assert current.paths == ("SKILL.md",)
    old, = await skills.published_manifests(database, version_ids={old_id})
    assert old.version.id == old_id
    assert old.paths == current.paths
    assert set(await skills.load_packages(database, {old_id, current_id})) == {old_id, current_id}

    with pytest.raises(skills.SkillConflict, match="缺少 SKILL.md"):
        await skills.load_packages(database, {old_id, -1})
    assert set(await skills.load_packages(database, {old_id, -1}, skip_invalid=True)) == {old_id}


async def test_batch_sync_repairs_missing_file_on_disk(tmp_path, monkeypatch):
    from ai_coding_harness.core.skill_spec import SkillFile, SkillPackage
    from ai_coding_harness.sandbox import skill_sync

    sandbox = SandboxFiles(tmp_path / "sandbox")
    manifest = SkillManifest.published(
        "/skills", version_id=12, name="release-notes", digest="published",
        paths=("SKILL.md", "assets/file.bin"),
    )
    await sandbox.write_file(manifest.ready_path, manifest.ready_value)
    await sandbox.write_file(f"{manifest.directory}/SKILL.md", DOCUMENT)
    package = SkillPackage(document=DOCUMENT, files={"assets/file.bin": SkillFile(content=b"file")})
    load = AsyncMock(return_value={12: package})
    monkeypatch.setattr(skill_sync, "load_packages", load)
    synchronizer = skill_sync.SkillSynchronizer(None, sandbox, "/skills")

    repaired = await synchronizer.sync([manifest])
    assert repaired.installed == {manifest}
    assert await sandbox.read_bytes(f"{manifest.directory}/assets/file.bin") == b"file"
    assert await sandbox.read_file(manifest.ready_path) == manifest.ready_value

    warm = await synchronizer.sync([manifest])
    assert warm.cached == {manifest}
    load.assert_awaited_once_with(None, {12})
