"""Track Git credential changes once per user and retire unused session fields."""

import sqlalchemy as sa

from alembic import op

revision = "7ac2e438b901"
down_revision = "5e74b8c2a190"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column(
        "credential_version", sa.Integer(), nullable=False, server_default="0",
        comment="用户代码平台凭据版本",
    ))
    op.execute("""
        INSERT INTO user_settings (user_id, credential_version)
        SELECT user_id, MAX(credential_version)
        FROM sessions
        WHERE user_id IS NOT NULL
        GROUP BY user_id
        HAVING MAX(credential_version) > 0
        ON CONFLICT (user_id) DO UPDATE SET credential_version = EXCLUDED.credential_version
    """)
    for name in ("credential_version", "session_version", "workspace_volume", "last_active_at", "expires_at"):
        op.drop_column("sessions", name)


def downgrade() -> None:
    # Retired session timestamps and volume snapshots cannot be reconstructed.
    for name in ("credential_version", "session_version"):
        op.add_column("sessions", sa.Column(name, sa.Integer(), nullable=False, server_default="0"))
    op.add_column("sessions", sa.Column("workspace_volume", sa.Text()))
    for name in ("last_active_at", "expires_at"):
        op.add_column("sessions", sa.Column(name, sa.DateTime(timezone=True)))
    op.execute("""
        UPDATE sessions AS s SET credential_version = u.credential_version
        FROM user_settings AS u WHERE s.user_id = u.user_id
    """)
    op.drop_column("user_settings", "credential_version")
