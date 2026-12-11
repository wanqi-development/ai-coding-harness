"""Store Skill drafts and published packages in the same tables."""

from ai_coding_harness.db.skill_version_schema import upgrade_unified_skill_schema
from alembic import op

revision = "4e2a97c5b681"
down_revision = "e51d6fb0b932"
branch_labels = None
depends_on = None


def upgrade() -> None:
    upgrade_unified_skill_schema(op.get_bind())


def downgrade() -> None:
    raise RuntimeError("Restore the pre-upgrade backup to recover the previous Skill schema.")
