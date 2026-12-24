"""Atomic writes and profile hydration for shadow calibration."""

from dataclasses import asdict

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ai_coding_harness.agent.tokens.calibration import (
    WINDOW_SIZE,
    CalibrationProfile,
    CalibrationSample,
    build_profile,
)
from ai_coding_harness.db.engine import Database
from ai_coding_harness.db.models import TokenCalibrationProfile, TokenUsageSample


def _profile(row: TokenCalibrationProfile) -> CalibrationProfile:
    return CalibrationProfile(
        row.calibration_key,
        row.version,
        row.sample_count,
        row.estimated_sum,
        row.actual_sum,
        row.ratio,
        row.p95,
        row.margin,
    )


class TokenCalibrationDAO:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def load(self, key: str) -> CalibrationProfile | None:
        async with self.database.session() as session:
            row = await session.get(TokenCalibrationProfile, key)
            return _profile(row) if row is not None else None

    async def record(self, sample: CalibrationSample) -> CalibrationProfile | None:
        """Return a profile only after its transaction has committed."""
        key = sample.calibration_key
        async with self.database.session() as session:
            row = None
            if sample.eligible:
                await session.execute(
                    insert(TokenCalibrationProfile)
                    .values(calibration_key=key)
                    .on_conflict_do_nothing(
                        index_elements=[TokenCalibrationProfile.calibration_key]
                    )
                )
                row = (
                    await session.scalars(
                        select(TokenCalibrationProfile)
                        .where(TokenCalibrationProfile.calibration_key == key)
                        .with_for_update()
                    )
                ).one()
            sample_id = await session.scalar(
                insert(TokenUsageSample)
                .values(**asdict(sample))
                .on_conflict_do_nothing(index_elements=[TokenUsageSample.attempt_id])
                .returning(TokenUsageSample.id)
            )
            if row is None:
                return None
            if sample_id is None:
                if row.version:
                    return _profile(row)
                await session.delete(row)
                return None

            recent = (
                await session.execute(
                    select(
                        TokenUsageSample.id,
                        TokenUsageSample.estimated_tokens,
                        TokenUsageSample.actual_tokens,
                    )
                    .where(
                        TokenUsageSample.calibration_key == key, TokenUsageSample.eligible.is_(True)
                    )
                    .order_by(TokenUsageSample.completed_at.desc(), TokenUsageSample.id.desc())
                    .limit(WINDOW_SIZE)
                )
            ).all()
            if not any(item.id == sample_id for item in recent):
                # An old completion may be stored after this window was learned.
                return _profile(row)
            profile = build_profile(
                key,
                [(item.estimated_tokens, item.actual_tokens) for item in recent],
                version=row.version + 1,
            )
            row.version = profile.version
            row.sample_count = profile.sample_count
            row.estimated_sum = profile.estimated_sum
            row.actual_sum = profile.actual_sum
            row.ratio = profile.ratio
            row.p95 = profile.p95
            row.margin = profile.margin
            row.updated_at = func.now()
            return profile
