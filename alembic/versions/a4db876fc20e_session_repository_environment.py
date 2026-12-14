"""Scope session environment variables to optional repository bindings."""

import sqlalchemy as sa
from alembic import op

revision = "a4db876fc20e"
down_revision = "6197c8de27f0"
branch_labels = None
depends_on = None

TABLE = "command_environment_variables"


def upgrade() -> None:
    op.create_unique_constraint("session_repository_session_binding_uq", "session_repositories", ["session_id", "id"])
    op.add_column(TABLE, sa.Column("session_repository_id", sa.BigInteger()))
    op.drop_constraint("command_env_session_name_uq", TABLE, type_="unique")
    op.create_index("command_env_session_name_uq", TABLE, ["session_id", "name"], unique=True,
                    postgresql_where=sa.text("session_repository_id IS NULL"))
    op.create_unique_constraint("command_env_binding_name_uq", TABLE, ["session_repository_id", "name"])
    op.create_check_constraint("command_env_bound_session_ck", TABLE,
                               "session_repository_id IS NULL OR session_id IS NOT NULL")
    op.create_foreign_key("command_env_session_binding_fk", TABLE, "session_repositories",
                          ["session_id", "session_repository_id"], ["session_id", "id"], ondelete="CASCADE")


def downgrade() -> None:
    op.execute(sa.text(f"DELETE FROM {TABLE} WHERE session_repository_id IS NOT NULL"))
    op.drop_constraint("command_env_session_binding_fk", TABLE, type_="foreignkey")
    op.drop_constraint("command_env_bound_session_ck", TABLE, type_="check")
    op.drop_constraint("command_env_binding_name_uq", TABLE, type_="unique")
    op.drop_index("command_env_session_name_uq", table_name=TABLE)
    op.create_unique_constraint("command_env_session_name_uq", TABLE, ["session_id", "name"])
    op.drop_column(TABLE, "session_repository_id")
    op.drop_constraint("session_repository_session_binding_uq", "session_repositories", type_="unique")
