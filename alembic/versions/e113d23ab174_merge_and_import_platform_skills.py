"""Merge the plan and skill branches and import the previously bundled skills."""

from pathlib import Path

from sqlalchemy import delete, select

from ai_coding_harness.core.skill_spec import DEFAULT_BUILTINS
from ai_coding_harness.db.models import PlatformSkill, PlatformSkillVersion
from ai_coding_harness.db.skill_bootstrap import builtin_run_id, seed_builtin_skills
from alembic import op

revision = "e113d23ab174"
down_revision = ("a3485d21ebfc", "c4c21d088ed1")
branch_labels = None
depends_on = None


def upgrade() -> None:
    source = Path(__file__).resolve().parents[2] / "sandbox" / "skills"
    seed_builtin_skills(op.get_bind(), source, include_files=False)


def downgrade() -> None:
    # Keep skills that have been revised after the initial import.
    op.execute(
        delete(PlatformSkill).where(
            PlatformSkill.current_version == 1,
            PlatformSkill.name.in_(
                select(PlatformSkillVersion.skill_name).where(
                    PlatformSkillVersion.creation_run_id.in_(
                        [builtin_run_id(name) for name in DEFAULT_BUILTINS]
                    )
                )
            ),
        )
    )
