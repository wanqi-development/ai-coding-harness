"""Chat tools for browsing and managing platform skills."""

from __future__ import annotations

import json
import logging
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from langchain_core.tools import BaseTool, tool
from langgraph.store.base import BaseStore
from langgraph.types import interrupt
from pydantic import ValidationError

from ai_coding_harness.constants.paths import (
    SANDBOX_SKILLS_DIR,
    SKILL_CREATOR_GUIDES_DIR,
    draft_root,
    import_root,
)
from ai_coding_harness.core.interrupts import InterruptKind, InterruptStatus
from ai_coding_harness.core.skill_spec import (
    SkillCase,
    SkillPackage,
    SkillRole,
    SkillSpecError,
    valid_package_path,
)
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import skill_drafts as drafts
from ai_coding_harness.db.dao import skills as library
from ai_coding_harness.observability.execution_audit import current_recorder
from ai_coding_harness.sandbox.skill_dependencies import build_skill_dependency_preparer
from ai_coding_harness.sandbox.skill_packages import (
    read_draft,
    write_package,
)
from ai_coding_harness.sandbox.skill_scripts import ScriptRunner
from ai_coding_harness.sandbox.skill_sync import SkillManifest, SkillSynchronizer
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.interrupts.handlers import skill_roles
from ai_coding_harness.server.skill_trials import ModelFor, run_trials
from ai_coding_harness.session.skill_drafts import (
    draft_ready_path,
    draft_ready_value,
)
from ai_coding_harness.tools.context import get_thread_id
from ai_coding_harness.tools.github_import import build_github_download_tool
from ai_coding_harness.tools.skill_args import (
    AssignSkillRolesArgs,
    AuthoringGuideArgs,
    CheckoutSkillDraftArgs,
    CopyDraftFileArgs,
    DraftFileArgs,
    DraftKind,
    GetSkillArgs,
    GuideSection,
    ImportSkillDraftArgs,
    PrepareSkillDependencyArgs,
    PublishedSkillVersionArgs,
    PublishSkillArgs,
    RoleAction,
    RunAssignedSkillScriptArgs,
    RunSkillTrialArgs,
    SaveSkillDraftArgs,
    SkillNameArgs,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SkillToolContext:
    sandbox: Any
    model_for: ModelFor
    session_id: str
    session_db_id: int
    request_actor_id: int | None
    script_runner: ScriptRunner
    published_root: str = SANDBOX_SKILLS_DIR


def build_skill_creator_tools(
    database: Database,
    store: BaseStore,
    context: SkillToolContext,
    user_id: int | None,
    github_token: str,
) -> list[BaseTool]:
    return [
        build_skill_dependency_tool(context.sandbox, context.session_id),
        build_github_download_tool(context.sandbox, context.session_id, github_token),
        *build_skill_queries(database),
        *build_skill_management(
            database,
            store,
            context.sandbox,
            context.model_for,
            context.session_id,
            user_id,
            script_runner=context.script_runner,
            session_db_id=context.session_db_id,
            request_actor_id=context.request_actor_id,
            published_root=context.published_root,
        ),
        build_authoring_guide_tool(context.sandbox),
    ]


def build_skill_queries(database: Database) -> list[BaseTool]:
    @tool(args_schema=GetSkillArgs)
    async def get_skill(name: str | None = None, version: int | None = None) -> dict:
        """List published skills, or read one named skill and optionally a historical version."""
        entries = await library.catalog(database, name)
        if not name:
            return {
                "skills": [
                    {
                        "name": item.name,
                        "description": item.version.description,
                        "version": item.version.version,
                        "roles": item.roles,
                    }
                    for item in entries
                ]
            }
        if not entries:
            return {"error": "找不到已发布的 Skill"}
        current = entries[0]
        item = current.version
        if version is not None and version != item.version:
            item = await library.get_version(database, name, version)
            if item is None:
                return {"error": "找不到指定的 Skill 版本"}
        draft = await library.load_package(database, item.id)
        return {
            "name": name,
            "version": item.version,
            "current_version": current.version.version,
            "roles": current.roles,
            "document": draft.document,
            "references": draft.references,
            "files": [
                {"path": path, "size": len(file.content), "executable": file.executable}
                for path, file in sorted(draft.files.items())
            ],
            "trial_passed": item.trial_passed,
        }

    @tool(args_schema=SkillNameArgs)
    async def list_skill_versions(name: str) -> list[dict]:
        """List historical versions of a published skill."""
        return [
            {
                "version": item.version,
                "description": item.description,
                "trial_passed": item.trial_passed,
                "published_at": item.published_at.isoformat(),
            }
            for item in await library.versions(database, name)
        ]

    return [get_skill, list_skill_versions]


def build_skill_management(
    database: Database,
    store: BaseStore,
    sandbox: Any,
    model_for: ModelFor,
    session_id: str,
    user_id: int | None,
    *,
    script_runner: ScriptRunner | None = None,
    session_db_id: int | None = None,
    request_actor_id: int | None = None,
    published_root: str = SANDBOX_SKILLS_DIR,
) -> list[BaseTool]:
    namespace = ("skill_trials", session_id, str(user_id))
    root = draft_root(session_id)

    async def is_admin() -> bool:
        if user_id is None:
            return False
        async with database.session() as db:
            actor = await dao.get_user(db, user_id)
            return actor is not None and actor.is_active and actor.role == "admin"

    async def stage_draft(name: str, draft: SkillPackage) -> dict:
        target = f"{root}/{name}"
        result = await sandbox.run(
            f"mkdir -p -- {shlex.quote(root)} && mkdir -- {shlex.quote(target)}",
            timeout=timedelta(seconds=10),
        )
        if not result.ok:
            return {"error": "草稿目录已存在或无法创建，请核对现有草稿"}
        await write_package(sandbox, target, draft)
        return {"path": target, "files": ["SKILL.md", *sorted(draft.files)]}

    @tool(args_schema=CheckoutSkillDraftArgs)
    async def checkout_skill_draft(name: str, version: int | None = None) -> dict:
        """Copy a published skill version, including all resources, into a new session draft."""
        if version is None:
            entries = await library.catalog(database, name)
            item = entries[0].version if entries else None
        else:
            item = await library.get_version(database, name, version)
        if item is None:
            return {"error": "找不到已发布的 Skill 版本"}
        draft = await library.load_package(database, item.id)
        return {"version": item.version, **await stage_draft(name, draft)}

    @tool(args_schema=ImportSkillDraftArgs)
    async def import_skill_draft(source: str) -> dict:
        """Copy a complete Skill directory from this session's GitHub imports to a new draft."""
        prefix = f"{import_root(session_id)}/"
        if not source.startswith(prefix) or not valid_package_path(source.removeprefix(prefix)):
            return {"error": "只能从当前会话的 GitHub 下载目录导入"}
        parent, name = source.rsplit("/", 1)
        try:
            draft = await read_draft(sandbox, parent, name)
        except (SkillSpecError, ValidationError, json.JSONDecodeError) as exc:
            return {"error": str(exc)}
        return await stage_draft(name, draft)

    @tool(args_schema=SkillNameArgs)
    async def get_skill_draft(name: str) -> dict:
        """Read this user's saved draft revision and manifest."""
        if request_actor_id is None or request_actor_id != user_id:
            return {"error": "仅草稿所属用户可以读取"}
        found = await drafts.load_draft(database, session_db_id, user_id, name)
        if found is None:
            return {"error": "没有已保存的草稿"}
        row, bundle = found
        return {
            "name": name,
            "revision": row.revision,
            "base_version": row.base_version,
            "files": ["SKILL.md", *sorted(bundle.files)],
        }

    @tool(args_schema=SaveSkillDraftArgs)
    async def save_skill_draft(
        name: str,
        kind: DraftKind = "package",
        path: str | None = None,
        expected_revision: int | None = None,
        base_version: int | None = None,
    ) -> dict:
        """Persist a complete sandbox draft or update one file by kind, using its sandbox bytes."""
        if request_actor_id is None or request_actor_id != user_id:
            return {"error": "仅会话所属用户可以保存草稿"}
        try:
            snapshot = await read_draft(sandbox, root, name)
            bundle = snapshot
            if kind != "package":
                path = path or "SKILL.md"
                current = await drafts.load_draft(database, session_db_id, user_id, name)
                if current is None:
                    return {"error": "请先保存整个草稿包"}
                _, existing = current
                files = dict(existing.files)
                if path != "SKILL.md":
                    if path in snapshot.files:
                        files[path] = snapshot.files[path]
                    else:
                        files.pop(path, None)
                bundle = SkillPackage(
                    document=snapshot.document if path == "SKILL.md" else existing.document,
                    files=files,
                )
            audit = current_recorder()
            row = await drafts.persist(
                database,
                session_db_id,
                user_id,
                name,
                bundle,
                expected_revision=expected_revision,
                base_version=base_version,
                run_id=getattr(audit, "run_id", None),
            )
            await sandbox.write_file(draft_ready_path(session_id, name), draft_ready_value(row))
            return {"revision": row.revision, "digest": bundle.digest, "name": name}
        except (
            SkillSpecError,
            ValidationError,
            library.SkillConflict,
            json.JSONDecodeError,
        ) as exc:
            return {"error": str(exc)}

    @tool(args_schema=RunSkillTrialArgs)
    async def run_skill_trial(
        name: str,
        cases: list[SkillCase],
    ) -> dict:
        """Trial the saved Skill package without assigning roles."""
        if not await is_admin() or request_actor_id != user_id:
            return {"error": "仅会话所属管理员可试跑平台 Skill"}
        try:
            stored = await drafts.load_draft(database, session_db_id, user_id, name)
            if stored is None:
                return {"error": "请先保存草稿"}
            row, bundle = stored
            receipt = {
                "draft_id": row.id,
                "revision": row.revision,
                "digest": bundle.digest,
                "passed": False,
            }
            await store.aput(namespace, name, receipt)
            report = await run_trials(model_for, user_id, bundle, ["qa"], cases, script_runner)
            await store.aput(namespace, name, {**receipt, "passed": report["passed"]})
            return {"digest": bundle.digest, "revision": row.revision, **report}
        except (
            SkillSpecError,
            ValidationError,
            library.SkillConflict,
            json.JSONDecodeError,
        ) as exc:
            return {"error": str(exc)}

    @tool(args_schema=PublishSkillArgs)
    async def bind_and_publish_skill(
        name: str,
        revision: int,
        tool_call_id: str,
    ) -> dict:
        """Pause to let the user select roles, then publish the tested saved revision."""
        if not await is_admin() or request_actor_id not in {None, user_id}:
            return {"error": "仅管理员可管理平台 Skill"}
        receipt = await store.aget(namespace, name)
        if receipt is None or receipt.value.get("revision") != revision:
            return {"error": "当前草稿尚未通过试跑"}
        draft_id = receipt.value.get("draft_id")
        request_id = str(
            uuid5(NAMESPACE_URL, json.dumps([namespace, draft_id, revision, tool_call_id]))
        )
        thread_id = get_thread_id() or session_id
        stored = await drafts.load_draft(database, session_db_id, user_id, name)
        if stored is None or stored[0].id != draft_id:
            async with database.session() as db:
                prior = await interrupts.find_request(
                    db, session_id=session_db_id, request_hash=request_id,
                    kind=InterruptKind.SKILL_PUBLISH, thread_id=thread_id,
                )
            if (
                prior is not None
                and prior.status in (InterruptStatus.RESUMING, InterruptStatus.COMPLETED)
                and request_actor_id == user_id
            ):
                item = await library.published_by_run(database, prior.id)
                roles = skill_roles(interrupts.decision_for(prior))
                if item is not None and roles is not None:
                    return await refresh_published_skill(item, roles)
            return {"error": "当前草稿尚未通过试跑"}
        row, bundle = stored
        if row.revision != revision or receipt.value != {
            "draft_id": row.id,
            "revision": revision,
            "digest": bundle.digest,
            "passed": True,
        }:
            return {"error": "当前草稿尚未通过试跑"}
        async with database.session() as db:
            approval = await interrupts.create_request(
                db, kind=InterruptKind.SKILL_PUBLISH, thread_id=thread_id,
                session_id=session_db_id,
                request_hash=request_id,
                tool_call_id=tool_call_id,
                command=name,
                action=InterruptKind.SKILL_PUBLISH,
                risk="normal",
                options=[{"id": "allow", "label": "绑定并发布"}, {"id": "deny", "label": "取消"}],
                details={
                    "skill_name": name,
                    "revision": revision,
                    "roles": ["qa", "planner", "coder", "reviewer", "orchestrate"],
                    "description": bundle.metadata()[1],
                },
                expires_at=datetime.now(UTC) + timedelta(minutes=30),
            )
        decision = interrupt(interrupts.graph_payload(approval))
        if not isinstance(decision, dict) or decision.get("approval_id") != approval.id:
            return {"error": "发布确认无效"}
        choice = decision.get("choice")
        if choice == "deny":
            return {"cancelled": True}
        if (
            request_actor_id != user_id
            or interrupts.decision_for(approval) != choice
            or choice == "expired"
            or approval.status != InterruptStatus.RESUMING
        ):
            return {"error": "发布确认无效或已过期"}
        roles = skill_roles(choice)
        if roles is None:
            return {"error": "请选择目标角色"}
        try:
            item = await library.publish(
                database,
                bundle,
                run_id=approval.id,
                actor_id=user_id,
                roles=roles,
                expected_version=row.base_version,
                trial_passed=True,
                draft_id=row.id,
                draft_revision=revision,
                session_id=session_db_id,
            )
            return await refresh_published_skill(item, roles, bundle)
        except library.SkillConflict as exc:
            return {"error": str(exc)}

    async def refresh_published_skill(item, roles, bundle=None) -> dict:
        result = {"name": item.name, "version": item.version, "roles": roles}
        try:
            # Replay returns the original receipt. Only refresh the live platform version.
            current = await library.published_manifests(database, name=item.name)
            if current and current[0].version.id == item.id:
                manifest = SkillManifest.published(
                    published_root, version_id=item.id, name=item.name,
                    digest=item.digest, paths=current[0].paths,
                )
                draft = SkillManifest.draft(
                    session_id, version_id=item.id, name=item.name,
                    revision=item.revision, digest=item.digest, paths=(),
                )
                await SkillSynchronizer(database, sandbox, published_root).sync(
                    [manifest], packages={item.id: bundle} if bundle is not None else None,
                    published_drafts=[draft],
                )
        except Exception:
            logger.exception("Skill 已发布，沙箱刷新待重试：name=%s version=%s", item.name, item.version)
            result["sync_pending"] = True
        return result

    @tool(args_schema=AssignSkillRolesArgs)
    async def assign_skill_roles(
        name: str,
        roles: list[SkillRole],
        expected_version: int,
        action: RoleAction = "replace",
    ) -> dict:
        """Add, remove or replace role bindings of an already published skill."""
        if not await is_admin():
            return {"error": "仅管理员可管理平台 Skill"}
        bindings = await library.change_roles(database, name, roles, expected_version, action)
        if bindings is None:
            return {"error": "目标 Skill 不存在或版本已变化"}
        return {"name": name, "roles": bindings}

    @tool(args_schema=PublishedSkillVersionArgs)
    async def delete_skill(name: str, expected_version: int) -> dict:
        """Delete the specified published skill and its bindings after the user requests deletion."""
        if not await is_admin():
            return {"error": "仅管理员可管理平台 Skill"}
        if not await library.remove(database, name, expected_version):
            return {"error": "目标 Skill 不存在或版本已变化"}
        return {"name": name, "deleted": True}

    @tool(args_schema=DraftFileArgs)
    async def delete_draft_file(name: str, path: str) -> dict:
        """Remove a file from a draft in the current session."""
        target = shlex.quote(f"{root}/{name}/{path}")
        result = await sandbox.run(
            f'test "$(realpath -- {target})" = {target} && rm -f -- {target}',
            timeout=timedelta(seconds=10),
        )
        return {"removed": path} if result.ok else {"error": "无法删除草稿文件"}

    @tool(args_schema=CopyDraftFileArgs)
    async def copy_draft_file(name: str, source: str, path: str) -> dict:
        """Copy a file from this session's GitHub imports into a draft, preserving its bytes and executable flag."""
        source_root = import_root(session_id)
        if not source.startswith(f"{source_root}/"):
            return {"error": "只能从当前会话导入目录复制到当前 Skill 草稿"}
        source_arg = shlex.quote(source)
        destination = f"{root}/{name}/{path}"
        target = shlex.quote(destination)
        parent = shlex.quote(destination.rsplit("/", 1)[0])
        result = await sandbox.run(
            f'test "$(realpath -- {source_arg})" = {source_arg} && test -f {source_arg} '
            f'&& test "$(realpath -m -- {target})" = {target} && test ! -d {target} '
            f"&& mkdir -p -- {parent} && cp --preserve=mode -- {source_arg} {target}",
            timeout=timedelta(seconds=10),
        )
        return {"path": destination} if result.ok else {"error": "无法复制导入文件"}

    return [
        checkout_skill_draft,
        import_skill_draft,
        get_skill_draft,
        save_skill_draft,
        run_skill_trial,
        bind_and_publish_skill,
        assign_skill_roles,
        delete_skill,
        delete_draft_file,
        copy_draft_file,
    ]


def build_authoring_guide_tool(sandbox: Any) -> BaseTool:
    @tool(args_schema=AuthoringGuideArgs)
    async def load_skill_creator_guide(section: GuideSection) -> str:
        """Load a local Skill guide for description, references, test-cases, or specification."""
        return await sandbox.read_file(f"{SKILL_CREATOR_GUIDES_DIR}/{section}.md")

    return load_skill_creator_guide


def build_assigned_script_tool(
    lookup: Callable[[str], Awaitable[SkillPackage | None]], runner: ScriptRunner
) -> BaseTool:
    @tool(args_schema=RunAssignedSkillScriptArgs)
    async def run_assigned_skill_script(
        name: str,
        path: str,
        arguments: list[str] | None = None,
        inputs: dict[str, str] | None = None,
        outputs: list[str] | None = None,
    ) -> dict:
        """Run a script from an assigned skill. Optional text inputs and output paths are relative to the package root."""
        draft = await lookup(name)
        if draft is None:
            return {"error": "当前角色没有分配该 Skill"}
        try:
            return await runner(draft, path, arguments or [], inputs or {}, outputs or [])
        except (SkillSpecError, json.JSONDecodeError) as exc:
            return {"error": str(exc)}

    return run_assigned_skill_script


def build_skill_dependency_tool(sandbox: Any, session_id: str) -> BaseTool:
    return tool(args_schema=PrepareSkillDependencyArgs)(build_skill_dependency_preparer(sandbox, session_id))
