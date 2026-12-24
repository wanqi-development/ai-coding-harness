"""Read durable assistant output without inventing a live replay cursor."""

from typing import Any

from ai_coding_harness.db import Database, dao


async def assistant_record(database: Database, session_id: int, run_id: str) -> dict[str, Any] | None:
    async with database.session() as db:
        rows, _, _ = await dao.list_records_page(db, session_id=session_id, run_id=run_id, limit=1)
        if not rows:
            return None
        record, detail = rows[-1]
        extra = detail.extra if detail and isinstance(detail.extra, dict) else {}
        return {
            "id": record.id, "run_id": run_id, "type": "assistant",
            "summary": record.summary, "content": detail.content if detail else None,
            "extra": extra, "usage": extra.get("usage"), "created_at": record.created_at.isoformat(),
        }
