"""Retire the single-repository session schema."""

import sqlalchemy as sa

from alembic import op

revision = "5e74b8c2a190"
down_revision = "4f7b2d9a1c63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Historical backfill already copied these repositories to session_repositories.
    # Abort the transaction if any legacy repository is still missing its binding.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM repositories AS legacy
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM session_repositories AS binding
                    JOIN repository_identities AS identity ON identity.id = binding.repository_id
                    WHERE binding.session_id = legacy.session_id
                      AND identity.platform = lower(legacy.platform)
                      AND identity.owner_key = lower(legacy.owner)
                      AND identity.name_key = lower(legacy.name)
                )
            ) THEN
                RAISE EXCEPTION 'Legacy repositories are missing session repository bindings';
            END IF;
        END;
        $$
    """)
    op.drop_table("repositories")
    op.drop_column("sessions", "gitee_token")
    op.drop_column("sessions", "gitee_username")
    op.drop_column("sessions", "git_platform")


def downgrade() -> None:
    # Recreate the legacy shape using the earliest binding per session.
    # Old session-level copies of credentials cannot be recovered.
    op.add_column("sessions", sa.Column("gitee_token", sa.Text(), comment="会话 Gitee 令牌"))
    op.add_column("sessions", sa.Column("gitee_username", sa.Text(), comment="git 认证用户名"))
    op.add_column("sessions", sa.Column(
        "git_platform", sa.Text(), nullable=False, server_default="gitee",
        comment="代码平台：gitee / github（见 codeplatform.Platform）",
    ))
    op.create_table(
        "repositories",
        sa.Column("id", sa.BigInteger(), primary_key=True, comment="主键"),
        sa.Column("session_id", sa.BigInteger(), nullable=False, unique=True,
                  comment="所属会话 ID（外键 → sessions.id）"),
        sa.Column("owner", sa.Text(), nullable=False, comment="仓库所属者"),
        sa.Column("name", sa.Text(), nullable=False, comment="仓库名"),
        sa.Column("url", sa.Text(), nullable=False, comment="仓库地址"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now(), comment="创建时间"),
        sa.Column("platform", sa.Text(), nullable=False, server_default="gitee"),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        comment="会话关联的仓库表（1:1）",
    )
    op.execute("""
        INSERT INTO repositories (session_id, owner, name, url, platform)
        SELECT DISTINCT ON (binding.session_id)
               binding.session_id, identity.owner_key, identity.name_key, binding.url, identity.platform
        FROM session_repositories AS binding
        JOIN repository_identities AS identity ON identity.id = binding.repository_id
        ORDER BY binding.session_id, binding.id
    """)
    op.execute("""
        UPDATE sessions AS s
        SET git_platform = repository.platform
        FROM repositories AS repository
        WHERE repository.session_id = s.id
    """)
