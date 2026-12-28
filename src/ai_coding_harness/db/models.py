"""业务表 ORM 模型。

- ``AgentSession``（表 ``sessions``）：一次会话。
- ``SessionRepository``：会话与仓库身份的多对多绑定，以及会话工作区中的仓库目录。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy import (
    false as sa_false,
)
from sqlalchemy import (
    true as sa_true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ai_coding_harness.db.base import Base

_AUTO_BIGINT = BigInteger()
_JSON = JSONB()


class TokenUsageSample(Base):
    __tablename__ = "token_usage_samples"
    __table_args__ = (
        CheckConstraint(
            "NOT eligible OR (estimated_tokens >= 1000 AND actual_tokens IS NOT NULL AND actual_tokens > 0)",
            name="ck_token_usage_eligible_counts",
        ),
        Index(
            "ix_token_usage_calibration_window", "calibration_key",
            text("completed_at DESC"), text("id DESC"), postgresql_where=text("eligible IS TRUE"),
        ),
    )

    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    attempt_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)
    logical_call_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    calibration_key: Mapped[str] = mapped_column(String(64))
    route_identity: Mapped[list[str]] = mapped_column(_JSON)
    requested_model: Mapped[str] = mapped_column(Text)
    resolved_model: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    legacy_raw_tokens: Mapped[int] = mapped_column(BigInteger)
    legacy_calibrated_tokens: Mapped[int] = mapped_column(BigInteger)
    estimated_tokens: Mapped[int] = mapped_column(BigInteger)
    calibrated_tokens: Mapped[int] = mapped_column(BigInteger)
    conservative_tokens: Mapped[int] = mapped_column(BigInteger)
    profile_version: Mapped[int] = mapped_column(BigInteger)
    ratio: Mapped[float] = mapped_column(Float)
    margin: Mapped[float] = mapped_column(Float)
    actual_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cached_input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    usage_source: Mapped[str | None] = mapped_column(String(32))
    eligible: Mapped[bool] = mapped_column(Boolean, server_default=sa_false())
    skip_reason: Mapped[str | None] = mapped_column(String(48))


class TokenCalibrationProfile(Base):
    __tablename__ = "token_calibration_profiles"
    __table_args__ = (
        CheckConstraint("sample_count BETWEEN 0 AND 50", name="ck_token_profile_window_size"),
    )

    calibration_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, server_default="0")
    sample_count: Mapped[int] = mapped_column(Integer, server_default="0")
    estimated_sum: Mapped[int] = mapped_column(BigInteger, server_default="0")
    actual_sum: Mapped[int] = mapped_column(BigInteger, server_default="0")
    ratio: Mapped[float] = mapped_column(Float, server_default="1")
    p95: Mapped[float] = mapped_column(Float, server_default="0")
    margin: Mapped[float] = mapped_column(Float, server_default="0.25")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlatformSkill(Base):
    __tablename__ = "platform_skills"
    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    current_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("platform_skill_versions.id", name="fk_platform_skill_current",
                               use_alter=True, ondelete="SET NULL"),
    )
    created_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"),
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlatformSkillVersion(Base):
    __tablename__ = "platform_skill_versions"
    __table_args__ = (
        UniqueConstraint("skill_id", "version", name="uq_skill_version_number"),
        CheckConstraint(
            "(status = 'draft' AND version IS NULL) OR "
            "(status = 'published' AND version IS NOT NULL)",
            name="ck_skill_version_status",
        ),
        Index(
            "uq_platform_skill_draft_name", "name", unique=True,
            postgresql_where=text("status = 'draft' AND session_id IS NOT NULL AND user_id IS NOT NULL"),
        ),
        Index("ix_skill_version_owner_status", "session_id", "user_id", "status"),
        Index("ix_skill_version_run_id", "run_id"),
    )
    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    skill_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("platform_skills.id", ondelete="CASCADE"),
    )
    name: Mapped[str] = mapped_column(String(64))
    version: Mapped[int | None] = mapped_column(Integer)
    session_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("sessions.id", ondelete="SET NULL"),
    )
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"),
    )
    status: Mapped[str] = mapped_column(String(16), server_default="published")
    run_id: Mapped[str | None] = mapped_column(String(36))
    revision: Mapped[int | None] = mapped_column(Integer)
    base_version: Mapped[int | None] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
    trial_passed: Mapped[bool | None] = mapped_column(Boolean)
    creation_run_id: Mapped[str | None] = mapped_column(String(36), unique=True)
    published_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"),
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlatformSkillRole(Base):
    __tablename__ = "platform_skill_roles"
    __table_args__ = (UniqueConstraint("skill_id", "role", name="uq_platform_skill_role"),)
    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    skill_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("platform_skills.id", ondelete="CASCADE"),
    )
    role: Mapped[str] = mapped_column(String(24))


class PlatformSkillVersionFile(Base):
    __tablename__ = "platform_skill_version_files"
    __table_args__ = (UniqueConstraint("version_id", "path", name="uq_skill_version_file_path"),)
    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    version_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("platform_skill_versions.id", ondelete="CASCADE"),
    )
    path: Mapped[str] = mapped_column(String(512))
    kind: Mapped[str] = mapped_column(String(16))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    executable: Mapped[bool] = mapped_column(Boolean)


class AgentSession(Base):
    """会话表：一次用户会话，关联多个仓库和一个沙箱。"""

    __tablename__ = "sessions"
    __table_args__ = (
        Index("sessions_active_workspace_uq", "workspace_id", unique=True,
              postgresql_where=text("status = 'active'")),
        {"comment": "会话表：一次用户会话"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="内部主键（自增）"
    )
    public_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        unique=True,
        comment="对外会话 ID（uuid，应用生成，用于 API / 卷名 / 线程名）",
    )
    user_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="所属登录用户；旧会话在认证迁移后由 owner 认领",
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="active", comment="状态：active / destroyed / expired"
    )
    parent_session_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("sessions.id", ondelete="SET NULL"), index=True,
    )
    fork_record_id: Mapped[int | None] = mapped_column(BigInteger)
    fork_checkpoint_id: Mapped[str | None] = mapped_column(Text)
    sandbox_id: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="OpenSandbox 沙箱 ID"
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), default=uuid.uuid4, nullable=False, comment="持久工作区标识"
    )
    workspace_status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="pending",
        comment="代码工作区状态：pending / provisioning / ready / failed",
    )
    workspace_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="代码工作区失败原因（原始异常文本，仅运维看）"
    )
    title: Mapped[str | None] = mapped_column(Text, nullable=True, comment="会话标题")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class User(Base):
    """平台用户主体；认证标识与角色由平台维护。"""

    __tablename__ = "users"
    __table_args__ = (
        Index("users_active_role_idx", "is_active", "role"),
        {"comment": "平台用户：登录主体、角色与启停状态"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    username: Mapped[str] = mapped_column(
        Text, nullable=False, unique=True, comment="归一化后的登录名"
    )
    display_name: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="显示名"
    )
    role: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="admin", comment="角色：admin / member"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=sa_true(), comment="是否允许登录"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class LocalCredential(Base):
    """本地密码凭据；未来切外部 IdP 时可以不参与认证。"""

    __tablename__ = "local_credentials"
    __table_args__: ClassVar[dict[str, str]] = {"comment": "本地用户名密码凭据"}

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="用户主键（1:1）",
    )
    password_hash: Mapped[str] = mapped_column(
        Text, nullable=False, comment="scrypt 密码哈希"
    )
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", comment="下次登录是否强制改密"
    )
    failed_login_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", comment="连续登录失败次数"
    )
    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="短时锁定截止时间"
    )
    password_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="密码最近修改时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class UserIdentity(Base):
    """外部身份映射；本地登录不需要写这张表。"""

    __tablename__ = "user_identities"
    __table_args__ = (
        UniqueConstraint(
            "provider_key",
            "issuer",
            "subject",
            name="user_identities_provider_subject_uq",
        ),
        Index("user_identities_user_idx", "user_id"),
        {"comment": "用户与 OIDC / SAML 等外部身份提供商的映射"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="平台用户",
    )
    provider_key: Mapped[str] = mapped_column(
        Text, nullable=False, comment="提供商标识"
    )
    issuer: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="外部 issuer"
    )
    subject: Mapped[str] = mapped_column(
        Text, nullable=False, comment="外部稳定 subject"
    )
    username: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="外部登录名"
    )
    email: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="外部邮箱"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="最近登录时间"
    )


class AuthSession(Base):
    """平台登录会话；Cookie 只保存随机 token，表中只存哈希。"""

    __tablename__ = "auth_sessions"
    __table_args__ = (
        Index("auth_sessions_user_active_idx", "user_id", "revoked_at", "expires_at"),
        {"comment": "平台登录会话（多 worker 共享）"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, comment="会话主键"
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属用户",
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, comment="登录 token 的 SHA-256"
    )
    csrf_token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="CSRF token 的 SHA-256"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="最近访问时间"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, comment="绝对过期时间"
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="撤销时间"
    )
    ip: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="登录 IP"
    )
    user_agent: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="登录 User-Agent"
    )


class Plan(Base):
    """方案表：planner 产出的分步骤方案，供 coder 取用执行。"""

    __tablename__ = "plans"
    __table_args__ = (
        Index("plans_session_status_idx", "session_id", "status"),
        {"comment": "方案表：planner 产出的实施方案"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属会话 ID（外键 → sessions.id）",
    )
    title: Mapped[str | None] = mapped_column(Text, nullable=True, comment="方案标题")
    content: Mapped[str] = mapped_column(
        Text, nullable=False, comment="方案全文（Markdown，含分步骤）"
    )
    steps: Mapped[list | None] = mapped_column(
        _JSON,
        nullable=True,
        comment="结构化步骤数组：[{index, goal, files, done_criteria}]",
    )
    format_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    parallel_execution: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_false()
    )
    summary: Mapped[str | None] = mapped_column(Text)
    max_parallelism: Mapped[int | None] = mapped_column(Integer)
    parallel_validation: Mapped[dict | None] = mapped_column(_JSON, nullable=True)
    replaces_plan_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="pending",
        comment="状态：pending（未执行）/ executing / done / failed",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="开始执行时间"
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="执行完成时间"
    )
    pull_requests: Mapped[list[PullRequest]] = relationship(
        back_populates="plan", passive_deletes=True
    )


class PlanStep(Base):
    """One step of a versioned plan, with independently stored execution evidence."""

    __tablename__ = "plan_steps"
    __table_args__ = (UniqueConstraint("plan_id", "position"),)

    plan_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("plans.id", ondelete="CASCADE"), primary_key=True
    )
    step_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    session_repo_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("session_repositories.id", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    depends_on: Mapped[list[str]] = mapped_column(_JSON, nullable=False)
    read_scope: Mapped[list[str] | None] = mapped_column(_JSON)
    execution_token: Mapped[str | None] = mapped_column(String(32))
    write_scope: Mapped[list[str]] = mapped_column(_JSON, nullable=False)
    content_md: Mapped[str | None] = mapped_column(Text, nullable=True)
    done_criteria: Mapped[list[str]] = mapped_column(_JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    evidence: Mapped[dict | None] = mapped_column(_JSON, nullable=True)


class PullRequest(Base):
    """代码平台 PR 的稳定镜像，也是“是否由 Agent 创建”的权威归属表。"""

    __tablename__ = "pull_requests"
    __table_args__ = (
        UniqueConstraint(
            "platform",
            "repo_owner",
            "repo_name",
            "number",
            name="pull_requests_repo_number_uq",
        ),
        Index("pull_requests_repo_state_idx", "platform", "repo_owner", "repo_name", "state"),
        Index("pull_requests_plan_idx", "plan_id"),
        Index("pull_requests_session_idx", "session_id"),
        CheckConstraint(
            "memory_status IS NULL OR (state = 'merged' AND memory_status IN "
            "('pending','processing','completed','failed','skipped'))",
            name="pull_requests_memory_status_ck",
        ),
        CheckConstraint(
            "(memory_status IS NOT DISTINCT FROM 'completed') = (memory_synced_at IS NOT NULL)",
            name="pull_requests_memory_synced_ck",
        ),
        {"comment": "PR 镜像：归属、状态、方案关联与工作区同步水位"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    session_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
        comment="首次登记该 PR 的会话；会话删除后保留 PR 审计",
    )
    plan_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("plans.id", ondelete="SET NULL"),
        nullable=True,
        comment="产出该 PR 的方案；一个方案允许对应多个替代 PR",
    )
    platform: Mapped[str] = mapped_column(
        Text, nullable=False, comment="代码平台：gitee / github"
    )
    repo_owner: Mapped[str] = mapped_column(Text, nullable=False, comment="仓库 owner")
    repo_name: Mapped[str] = mapped_column(Text, nullable=False, comment="仓库名")
    number: Mapped[int] = mapped_column(Integer, nullable=False, comment="平台 PR 编号")
    title: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="PR 标题"
    )
    state: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="unknown", comment="open / merged / closed / unknown"
    )
    url: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="PR 网页链接"
    )
    author: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="PR 创建者登录名"
    )
    head_ref: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="源分支"
    )
    head_sha: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="远端最新 head SHA"
    )
    synced_head_sha: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="最后一次安全同步进沙箱的 head SHA"
    )
    base_ref: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="目标分支"
    )
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="unknown",
        comment="归属：agent / legacy_agent / external / unknown",
    )
    remote_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="平台记录创建时间"
    )
    remote_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="平台记录更新时间"
    )
    merged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    merge_commit_sha: Mapped[str | None] = mapped_column(Text)
    memory_status: Mapped[str | None] = mapped_column(Text)
    memory_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="最近一次从平台刷新该行的时间",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )

    plan: Mapped[Plan | None] = relationship(back_populates="pull_requests")


class WorkTask(Base):
    """One requirement shared by all its repository checkouts."""

    __tablename__ = "work_tasks"
    __table_args__ = (
        UniqueConstraint("plan_id", name="work_tasks_plan_uq"),
        CheckConstraint("status IN ('active', 'merged', 'closed')", name="work_tasks_status_ck"),
        CheckConstraint("(status = 'active') = (finished_at IS NULL)", name="work_tasks_finished_ck"),
    )

    repositories: Mapped[list[WorkTaskRepository]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="WorkTaskRepository.session_repo_id",
    )
    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, comment="所属用户",
    )
    plan_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("plans.id", ondelete="RESTRICT"), nullable=True,
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("sessions.id", ondelete="RESTRICT"), nullable=False, index=True,
    )
    title: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="任务标题"
    )
    requirement_summary: Mapped[str] = mapped_column(
        Text, nullable=False, comment="主控创建任务时记录的原始需求摘要"
    )
    current_summary: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="",
        comment="主控合并全部 submission 后的累计摘要",
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="active",
        comment="active / merged / closed",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="结束时间"
    )


class WorkTaskRepository(Base):
    """A repository scoped view of one task. The composite key is also used by submissions."""

    __tablename__ = "work_task_repositories"
    __table_args__ = (
        UniqueConstraint("pull_request_id", name="work_task_pull_uq"),
        CheckConstraint(
            "NOT prepared OR (branch ~ '[^[:space:]]' AND base_ref ~ '[^[:space:]]' "
            "AND base_commit ~ '[^[:space:]]')", name="work_task_repositories_prepared_ck",
        ),
    )

    task_id: Mapped[int] = mapped_column(ForeignKey("work_tasks.id", ondelete="CASCADE"), primary_key=True)
    session_repo_id: Mapped[int] = mapped_column(ForeignKey("session_repositories.id"), primary_key=True)
    identity: Mapped[RepositoryIdentity] = relationship(
        secondary="session_repositories", viewonly=True, uselist=False, lazy="joined", innerjoin=True,
    )
    pull: Mapped[PullRequest | None] = relationship(lazy="selectin")
    task: Mapped[WorkTask] = relationship(back_populates="repositories", lazy="joined", innerjoin=True)
    prepared: Mapped[bool] = mapped_column(Boolean, server_default=sa_false())
    base_commit: Mapped[str] = mapped_column(Text, server_default="")
    branch: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="任务工作分支"
    )
    base_ref: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="目标分支"
    )
    latest_commit_sha: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="最新 coder 提交 SHA"
    )
    latest_head_sha: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="最新已推送 head SHA"
    )
    pull_request_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("pull_requests.id", ondelete="SET NULL"),
        nullable=True,
        comment="任务交付 PR",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class TaskSubmission(Base):
    """An immutable coder submission attached to a WorkTask."""

    __tablename__ = "task_submissions"
    __table_args__ = (
        UniqueConstraint(
            "task_id", "session_repo_id",
            "commit_sha",
            name="task_submissions_task_commit_uq",
        ),
        ForeignKeyConstraint(
            ["task_id", "session_repo_id"], ["work_task_repositories.task_id", "work_task_repositories.session_repo_id"],
            ondelete="CASCADE", onupdate="CASCADE", name="submission_repository_fk",
        ),
        Index("task_submissions_task_created_idx", "task_id", "created_at"),
        {"comment": "代码任务提交：coder 每次 commit/push 的不可变记录"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    task_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("work_tasks.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属任务",
    )
    session_repo_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    commit_sha: Mapped[str] = mapped_column(
        Text, nullable=False, comment="本地提交 SHA"
    )
    head_sha: Mapped[str] = mapped_column(
        Text, nullable=False, comment="已推送的远端 head SHA"
    )
    branch: Mapped[str] = mapped_column(Text, nullable=False, comment="提交分支")
    base_ref: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="目标分支"
    )
    summary: Mapped[str] = mapped_column(
        Text, nullable=False, comment="本次 coder 提交摘要"
    )
    changed_files: Mapped[list | None] = mapped_column(
        _JSON, nullable=True, comment="本次提交涉及文件"
    )
    verification: Mapped[list | None] = mapped_column(
        _JSON, nullable=True, comment="本次验证命令与结果"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )


class TaskSubmissionDelivery(Base):
    """Review, acceptance and creation authority for one immutable submission."""

    __tablename__ = "task_submission_deliveries"
    __table_args__ = (Index("task_delivery_code_idx", "code_digest"),)

    submission_id: Mapped[int] = mapped_column(
        ForeignKey("task_submissions.id", ondelete="CASCADE"), primary_key=True
    )
    base_sha: Mapped[str] = mapped_column(Text, nullable=False)
    code_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    change_kind: Mapped[str] = mapped_column(String(12), nullable=False)
    review_id: Mapped[int | None] = mapped_column(
        ForeignKey("reviews.id", ondelete="SET NULL"), nullable=True
    )
    review_waiver: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    accepted_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pr_authorization: Mapped[str] = mapped_column(Text, nullable=False, server_default="")


class Review(Base):
    """代码版本化审查记录；PR 只是发布渠道，不是 Review 的前置条件。"""

    __tablename__ = "reviews"
    submission_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("task_submissions.id", name="reviews_submission_fk", ondelete="SET NULL"), nullable=True,
    )
    __table_args__ = (
        Index("reviews_session_created_idx", "session_id", "created_at"),
        Index("reviews_pull_idx", "pull_request_id"),
        Index("reviews_revision_idx", "code_revision"),
        {"comment": "独立代码审查：绑定代码版本，可为本地候选或 PR 最终版本"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属会话",
    )
    plan_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("plans.id", ondelete="SET NULL"),
        nullable=True,
        comment="关联方案",
    )
    pull_request_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("pull_requests.id", ondelete="SET NULL"),
        nullable=True,
        comment="PR 阶段审查关联的 PR；本地审查为空",
    )
    stage: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="local",
        comment="审查阶段：local / pr",
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="running",
        comment="running / completed / failed / stale / cancelled",
    )
    base_ref: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="目标分支名"
    )
    base_sha: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="目标分支 SHA"
    )
    head_ref: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="源分支名；本地候选可为空"
    )
    head_sha: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="当前 HEAD SHA"
    )
    code_revision: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="",
        comment="base_sha + 工作区相对 base 的规范化变更指纹",
    )
    summary: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="审查摘要"
    )
    report_markdown: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="完整审查报告"
    )
    reviewer_agent: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="reviewer", comment="执行审查的角色"
    )
    provider: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="审查模型供应商"
    )
    model_name: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="审查模型名"
    )
    rules_version: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="v1", comment="审查规则版本"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class ReviewFinding(Base):
    """审查问题；状态独立，便于修复、接受风险与过期追踪。"""

    __tablename__ = "review_findings"
    __table_args__ = (
        Index("review_findings_review_idx", "review_id"),
        Index("review_findings_status_idx", "status"),
        {"comment": "代码审查问题：P0-P3、位置与处理状态"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    review_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("reviews.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属审查",
    )
    severity: Mapped[str] = mapped_column(
        String(8), nullable=False, comment="严重级别：P0 / P1 / P2 / P3"
    )
    file_path: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="相对仓库路径"
    )
    line_number: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="行号"
    )
    title: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="问题标题"
    )
    description: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", comment="问题描述与建议"
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="open",
        comment="open / accepted / fixed / wont_fix / stale",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class SessionArchive(Base):
    """Durable reference to the archived chat and its successor session."""

    __tablename__ = "session_archives"

    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    successor_session_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("sessions.id"), nullable=True
    )
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    record_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SessionRecord(Base):
    """会话记录（基本信息）：用于页面时间线/列表展示的轻量事件表。

    垂直分表：本表存「轻」字段（类型/摘要/时间），详情在 ``session_record_details``。
    """

    __tablename__ = "session_records"
    __table_args__ = (
        Index("session_records_session_time_idx", "session_id", "created_at"),
        UniqueConstraint("session_id", "run_id", name="session_records_session_run_uq"),
        {"comment": "会话记录（基本信息）：页面展示用的事件时间线"},
    )

    id: Mapped[int] = mapped_column(
        _AUTO_BIGINT, primary_key=True, autoincrement=True, comment="主键"
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属会话 ID（外键 → sessions.id）",
    )
    type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="记录类型：user / assistant / plan / review / pr / system",
    )
    run_id: Mapped[str | None] = mapped_column(String(64))
    summary: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="摘要（列表展示用，短）"
    )
    ref_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, comment="关联业务对象 ID（如 plans.id），按 type 解释"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )


class SessionRecordDetail(Base):
    """会话记录详情：存「重」字段（完整内容 / 结构化附加），1:1 关联 ``session_records``。"""

    __tablename__ = "session_record_details"
    __table_args__: ClassVar[dict[str, str]] = {
        "comment": "会话记录详情（垂直分表的重字段）"
    }

    record_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("session_records.id", ondelete="CASCADE"),
        primary_key=True,
        comment="记录 ID（外键 → session_records.id，1:1）",
    )
    content: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="完整内容（聊天文本 / 方案全文 / 审查报告）"
    )
    extra: Mapped[dict | list | None] = mapped_column(
        _JSON, nullable=True, comment="结构化附加（方案步骤 / findings / PR 链接等）"
    )


class ModelEndpoint(Base):
    """模型连接表：**按智能体**存一套连接（2026-10-13）。

    ``agent`` 是稳定键，与代码里的形态名对齐：

    * ``qa`` / ``analysis`` / ``plan`` / ``review`` / ``coding``：五个主控形态；
      三个子智能体（``planner`` / ``coder`` / ``reviewer``）**跟 ``coding`` 那一行**
      （它们只在 coding 形态下被派出去）；
    * ``unified``：所有智能体共用它（填了就它优先）；
    * ``fallback``：主模型重试耗尽后换它再试一次（留空＝没有兜底）；
    * ``classifier``：意图识别里「大模型」那一关用的模型；
      （意图识别走哪一关；见 ``server/intent.py``）。

    **明文存 ``api_key``**：与 ``user_settings`` 的代码平台凭据同口径。
    ``provider`` + 目录行的 ``protocol`` 共同决定运行时 Adapter；旧行 provider 为空时按
    ``base_url`` 反推一次，兼容升级前的数据。
    接口只回打码值，写回时留空＝不修改；DB 里的 key 会一并进脱敏词表（``redact.secret_terms``）。

    ``context_window`` 为 0 ＝ 用户没填：解析时按「先读到的 → 128k 保守值」兜
    （见 ``agent/llm.resolve_window``）。
    """

    __tablename__ = "model_endpoints"
    # 用元组包一层：与 ``plans`` 那张表同形，也免得 dict 默认值引出 RUF012（既有告警别新增）
    __table_args__ = (
        Index("model_endpoints_user_idx", "user_id"),
        {"comment": "模型连接表：按智能体存 base_url / 模型 / key / 窗口"},
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="所属用户",
    )
    agent: Mapped[str] = mapped_column(
        String(32), primary_key=True, comment="智能体键（形态名 / unified / fallback / …）"
    )
    base_url: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="模型接口入口（协议由 provider.protocol 决定）"
    )
    provider: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        comment="提供商键；空＝旧数据，运行时按 base_url 兼容反推",
    )
    model_name: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="模型名（留空＝用出厂默认）"
    )
    api_key: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="令牌（明文，与 git token 同口径；接口只回打码值）"
    )
    context_window: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
        comment="上下文窗口（tokens）；0 ＝ 没填，按「读到 / 128k」兜",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class UserSetting(Base):
    """用户级运行配置：代码缓存、默认分支与代码平台凭据。"""

    __tablename__ = "user_settings"
    __table_args__ = ({"comment": "用户级代码缓存、默认分支与代码平台凭据"},)

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="所属用户",
    )
    credential_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", comment="用户代码平台凭据版本",
    )
    repo_view_dir: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="代码缓存根目录；空＝~/.ai-coding-harness/users/<user_id>/repo_cache",
    )
    gitee_base_branch: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="Gitee 默认分支；空＝按远程探测"
    )
    github_base_branch: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="GitHub 默认分支；空＝按远程探测"
    )
    gitee_access_token: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="当前用户的 Gitee access token"
    )
    gitee_username: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="当前用户的 Gitee git 用户名"
    )
    github_access_token: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="当前用户的 GitHub access token"
    )
    github_username: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="当前用户的 GitHub git 用户名"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class ModelProvider(Base):
    """模型提供商目录（界面「提供商」那一栏，2026-10-13 加）。

    **配置的轴仍然是智能体**（见 ``ModelEndpoint``）：这张表管「界面上挑哪一家、选中带出
    哪个地址、运行时走哪种协议、拉模型列表时去哪拉、怎么鉴权」——具体哪个行用哪个模型仍由
    ``ModelEndpoint`` 决定。

    启动时读进 ``Settings.providers``；**表为空时**用 ``config/model_providers.toml`` 灌一次
    （之后以库为准 —— 改种子文件不会覆盖已有行，要重新灌走 ``POST /model-config/providers/reload``）。
    """

    __tablename__ = "model_providers"
    __table_args__ = (
        {"comment": "模型提供商目录：界面「提供商」那一栏 + 拉模型列表的方式"},
    )

    provider: Mapped[str] = mapped_column(
        String(32), primary_key=True, comment="稳定键（deepseek / kimi / custom …）"
    )
    display_name: Mapped[str] = mapped_column(Text, nullable=False, comment="界面显示名")
    default_base_url: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="选中它时带出的地址（可改；空＝要用户自己填）"
    )
    protocol: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default="openai_compatible",
        comment="运行时协议：openai_compatible / anthropic_messages",
    )
    ui_group: Mapped[str | None] = mapped_column(Text, nullable=True, comment="下拉里的分组名")
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", comment="组内排序（小的在前）"
    )
    status: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1", comment="1 启用 / 0 停用（界面不出现）"
    )
    is_dynamic_model_list: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=sa_true(),
        comment="true＝界面给「测试连接」按钮去拉实时列表；false＝直接用候选清单",
    )
    models_path: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="拉列表的路径（默认 /models；有的网关是 /v1/models）"
    )
    auth_header: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="鉴权头名（默认 Authorization）"
    )
    auth_prefix: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="鉴权头前缀（默认 'Bearer '）"
    )
    extra_headers: Mapped[dict | None] = mapped_column(
        _JSON, nullable=True, comment="模型列表等平台请求的额外请求头"
    )
    default_models: Mapped[list | None] = mapped_column(
        _JSON,
        nullable=True,
        comment="**已废弃**（2026-10-15）：内置候选清单不再被读写，列留着免得迁移（模型名以「刷新清单」拉到的那份为准）",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class AppSetting(Base):
    """Legacy settings table retained for existing deployments."""

    __tablename__ = "app_settings"
    __table_args__ = ({"comment": "历史运行期配置"},)

    key: Mapped[str] = mapped_column(String(64), primary_key=True, comment="配置键")
    value: Mapped[Any | None] = mapped_column(
        _JSON, nullable=True, comment="值（字符串 / 整数 / 小数；类型由键的定义决定）"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class ProviderModel(Base):
    """**供应商的模型详情**（2026-10-14 加）：这家有哪些模型、各是哪一类、上下文多长。

    为什么单开一张表而不是在供应商那行塞一串名字（原来那个 ``default_models``）：**上下文长度
    是模型的属性，不是供应商的属性**（同一家 ``glm-5.3`` 是 1M、``glm-4.6`` 是 128k），
    窗口按模型查才不会把压缩线推错地方；而且名字一旦有了属性（类型 / 窗口 / 启停），它就是个实体。

    数据从哪来：① 「刷新模型清单」按供应商去调它的清单接口（``source=probe``）；
    ② 界面手填 / 手改（``source=manual``）；③ 供应商种子文件里那串名字灌进来（``source=seed``）。
    **只有点了按钮才刷**（用户口径：不主动刷新、保存时也不刷）。
    """

    __tablename__ = "provider_models"
    __table_args__ = ({"comment": "供应商的模型详情：名字 / 类型 / 上下文长度"},)

    provider: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("model_providers.provider", ondelete="CASCADE"),
        primary_key=True,
        comment="归属供应商（稳定键，指向 model_providers.provider）",
    )
    model: Mapped[str] = mapped_column(Text, primary_key=True, comment="模型名（请求里用的那个串）")
    model_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default="chat",
        comment="类型：chat / embedding / rerank / image / video / audio / other（见 model_types.py）",
    )
    context_window: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", comment="上下文长度（tokens）；0 ＝ 还不知道"
    )
    source: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default="manual",
        comment="这个窗口/类型哪来的：probe（刷新时读到的）/ manual / seed",
    )
    status: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1", comment="1 启用 / 0 停用（界面下拉不列停用的）"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )


class Clarification(Base):
    """一条**待回答**的意图澄清（每个会话最多一条）。

    只服务“qa 先问、前端弹选项”这一条窄路径：

    - ``original_message`` 是触发歧义的那句用户原话；用户选中候选后要用它去执行，
      不能拿“第一个”去执行；
    - ``options`` 是 qa 输出的结构化候选（intent/label/description）；
    - 任何新的用户消息都会先删掉本会话这一行；结构化选择则由服务层消费。

    不存 ``consumed_at``：消费就是删除。这样不会出现“已消费但忘记过滤”的脏状态。
    """

    __tablename__ = "clarifications"
    __table_args__ = (
        {"comment": "待回答的意图澄清：每个会话最多一条，下一条用户消息即失效"},
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, comment="澄清 ID（uuid 字符串，前端回传）"
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        comment="所属会话 ID（外键 → sessions.id；一个会话最多一条）",
    )
    original_message: Mapped[str] = mapped_column(
        Text, nullable=False, comment="触发澄清的用户原话（选中后用它执行）"
    )
    question: Mapped[str] = mapped_column(Text, nullable=False, comment="qa 生成的澄清问题")
    options: Mapped[list] = mapped_column(
        _JSON, nullable=False, comment="候选：[{intent,label,description}]，顺序即展示顺序"
    )
    steps: Mapped[list] = mapped_column(
        _JSON,
        nullable=False,
        server_default="[]",
        comment="多步澄清：[{id,question,options}]；旧记录为空，读取时回退 question/options",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment="创建时间"
    )


class TurnInterrupt(Base):
    """Durable user interrupt associated with one logical turn."""

    __tablename__ = "interrupts"
    __table_args__ = (
        UniqueConstraint("session_id", "run_id", "kind", "request_hash", name="interrupts_request_uq"),
        CheckConstraint(
            "kind IN ('git_approval', 'plan_close', 'skill_publish', 'command_environment')",
            name="interrupts_kind_ck",
        ),
        CheckConstraint(
            "status IN ('pending', 'submitted', 'resuming', 'completed', 'failed', 'expired', 'cancelled')",
            name="interrupts_status_ck",
        ),
        CheckConstraint(
            "resume_execution_id IS NULL OR resume_execution_id <> execution_id",
            name="interrupts_distinct_execution_ck",
        ),
        Index("interrupts_session_status_idx", "session_id", "status", "created_at"),
        Index("interrupts_status_expiry_idx", "status", "expires_at"),
        Index("interrupts_session_execution_idx", "session_id", "execution_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(String(64))  # Shared by all executions of this turn.
    execution_id: Mapped[str] = mapped_column(String(64))  # Execution that paused.
    resume_execution_id: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    thread_id: Mapped[str] = mapped_column(String(255))
    graph_interrupt_id: Mapped[str | None] = mapped_column(String(128))
    tool_call_id: Mapped[str | None] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(_JSON)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    continuation: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExecutionRun(Base):
    __tablename__ = "execution_runs"
    __table_args__ = (
        Index("ix_execution_runs_chat", "session_id", "thread_id", "started_at", "id"),
        Index("ix_execution_runs_chat_run", "session_id", "thread_id", "run_id", "created_at", "id"),
        Index("ix_execution_runs_delivery_due", "next_attempt_at", "id",
              postgresql_where=text("status = 'queuing'")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    thread_id: Mapped[str] = mapped_column(String(255))
    project: Mapped[str | None] = mapped_column(String(255))
    intent: Mapped[str | None] = mapped_column(String(64))
    run_id: Mapped[str] = mapped_column(String(64))
    execution_type: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    task_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(24))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_detail: Mapped[dict[str, Any] | None] = mapped_column(_JSON)
    dropped_events: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[dict[str, Any] | None] = mapped_column(_JSON)
    job_payload: Mapped[dict[str, Any] | None] = mapped_column(_JSON)
    delivery_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExecutionEvent(Base):
    __tablename__ = "execution_events"
    __table_args__ = (
        Index("ix_execution_events_run_id_order", "execution_id", "id"),
        Index("ix_execution_events_run_tool_order", "execution_id", "name", "id"),
    )

    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    execution_id: Mapped[str] = mapped_column(ForeignKey("execution_runs.id", ondelete="CASCADE"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    parent_call_id: Mapped[str | None] = mapped_column(String(255))
    call_id: Mapped[str | None] = mapped_column(String(255))
    actor: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(24))
    name: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(24))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[dict[str, Any]] = mapped_column(_JSON)
    full_content: Mapped[str | None] = mapped_column(Text, deferred=True)

class RepositoryIdentity(Base):
    """Canonical repository identity; contains no user credentials."""

    __tablename__ = "repository_identities"
    __table_args__ = (UniqueConstraint("platform", "owner_key", "name_key"),)

    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    owner_key: Mapped[str] = mapped_column(Text, nullable=False)
    name_key: Mapped[str] = mapped_column(Text, nullable=False)


class RepositoryMemoryState(Base):
    """One shared publication per repository, independent of sessions and WorkTasks."""

    __tablename__ = "repository_memory_states"
    __table_args__ = (
        CheckConstraint("base_ref ~ '[^[:space:]]' AND version >= 0", name="repo_memory_base_ck"),
        CheckConstraint(
            "status IN ('pending','initializing','ready','refreshing','failed')",
            name="repo_memory_status_ck",
        ),
        CheckConstraint(
            "(commit_sha IS NULL AND initialized_at IS NULL AND refreshed_at IS NULL "
            "AND status IN ('pending','initializing','failed')) OR "
            "(commit_sha IS NOT NULL AND commit_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$' "
            "AND initialized_at IS NOT NULL AND refreshed_at IS NOT NULL "
            "AND status IN ('ready','refreshing','failed'))",
            name="repo_memory_publication_ck",
        ),
    )

    repository_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("repository_identities.id", ondelete="CASCADE"),
        primary_key=True, autoincrement=False,
    )
    config_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"),
    )
    base_ref: Mapped[str] = mapped_column(Text)
    commit_sha: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    version: Mapped[int] = mapped_column(BigInteger, server_default="0")
    initialized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pr_scanned_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


class RegisteredRepository(Base):
    """A repository available to a user for new session bindings."""

    __tablename__ = "registered_repositories"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    repository_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("repository_identities.id"), primary_key=True,
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)


class CommandEnvironmentVariable(Base):
    """Encrypted environment configuration owned by a session or a repository registrant."""

    __tablename__ = "command_environment_variables"
    __table_args__ = (
        CheckConstraint(
            "(session_id IS NULL) <> (repository_id IS NULL)",
            name="command_env_one_scope",
        ),
        ForeignKeyConstraint(
            ["user_id", "repository_id"],
            ["registered_repositories.user_id", "registered_repositories.repository_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("session_repository_id IS NULL OR session_id IS NOT NULL", name="command_env_bound_session_ck"),
        ForeignKeyConstraint(
            ["session_id", "session_repository_id"], ["session_repositories.session_id", "session_repositories.id"],
            name="command_env_session_binding_fk", ondelete="CASCADE",
        ),
        Index(
            "command_env_session_name_uq", "session_id", "name", unique=True,
            postgresql_where=text("session_repository_id IS NULL"),
        ),
        UniqueConstraint("session_repository_id", "name", name="command_env_binding_name_uq"),
        UniqueConstraint("user_id", "repository_id", "name", name="command_env_repository_name_uq"),
    )

    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    session_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("sessions.id", ondelete="CASCADE"))
    repository_id: Mapped[int | None] = mapped_column(BigInteger)
    session_repository_id: Mapped[int | None] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(String(500))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SessionRepository(Base):
    """A session-specific repository binding and workspace identity."""

    __tablename__ = "session_repositories"
    __table_args__ = (
        UniqueConstraint("session_id", "id", name="session_repository_session_binding_uq"),
        UniqueConstraint("session_id", "repository_id"),
    )

    id: Mapped[int] = mapped_column(_AUTO_BIGINT, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False,
    )
    repository_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("repository_identities.id"), nullable=False, index=True,
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)


class PlanRepository(Base):
    """A repository participating in a plan, in delivery order."""

    __tablename__ = "plan_repositories"
    __table_args__ = (UniqueConstraint("plan_id", "position"),)

    plan_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("plans.id", ondelete="CASCADE"), primary_key=True,
    )
    session_repo_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("session_repositories.id", ondelete="CASCADE"),
        primary_key=True, index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class PlanCheckout(Base):
    """Pinned Git baseline for one plan and one session repository."""

    __tablename__ = "plan_checkouts"

    plan_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("plans.id", ondelete="CASCADE"), primary_key=True,
    )
    session_repo_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("session_repositories.id", deferrable=True, initially="DEFERRED"),
        primary_key=True,
    )
    base_ref: Mapped[str] = mapped_column(Text, nullable=False)
    base_commit: Mapped[str] = mapped_column(String(64), nullable=False)
