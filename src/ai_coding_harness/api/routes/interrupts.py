"""Session-scoped human interrupts. Clarifications remain ordinary chat input."""

from fastapi import APIRouter, HTTPException, Request, Response

from ai_coding_harness.api.routes.command_environment import CredentialInputRoute
from ai_coding_harness.api.schemas import InterruptInfo, ResumeResult
from ai_coding_harness.api.session_guard import session_mutation
from ai_coding_harness.api.session_lookup import current_user_id, resolve_session
from ai_coding_harness.core.interrupts import (
    CredentialStorageUnavailable,
    InterruptConflict,
    InterruptExpired,
    InterruptNotFound,
)
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.server import job_delivery
from ai_coding_harness.server.interrupts import delivery, service
from ai_coding_harness.server.interrupts.handlers import HANDLERS
from ai_coding_harness.server.interrupts.schema import InterruptSubmission, SubmissionContext

router = APIRouter(
    prefix="/sessions/{session_id}/interrupts",
    tags=["interrupts"],
    route_class=CredentialInputRoute,
)


@router.get("/pending")
async def pending_interrupt(request: Request, session_id: str) -> InterruptInfo | None:
    session = await resolve_session(request, session_id)
    data = await request.app.state.service.pending_interrupt(session)
    return InterruptInfo.from_pending(data) if data else None


@router.post("/{interrupt_id}/resume")
async def resume_interrupt(
    request: Request,
    response: Response,
    session_id: str,
    interrupt_id: str,
    body: InterruptSubmission,
) -> ResumeResult:
    state = request.app.state
    session = await resolve_session(request, session_id)
    try:
        async with session_mutation(request, session_id, active_id=session.db_id) as db:
            row = await service.get_request(
                db,
                session_id=session.db_id,
                interrupt_id=interrupt_id,
            )
            if row is None:
                raise HTTPException(404, "中断不存在")
            run_id = row.run_id
            redis = getattr(state, "redis", None)
            context = SubmissionContext(
                db=db,
                user_id=current_user_id(request),
                credentials=TemporaryCredentials(redis, state.settings)
                if redis is not None
                else None,
            )
            handler = HANDLERS[row.kind]
            decision = await handler.prepare(row, body, context)
            execution_id = await delivery.submit(db, row, decision)
    except InterruptNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except CredentialStorageUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except InterruptExpired:
        raise HTTPException(410, "中断已过期，正在同步本轮状态。") from None
    except InterruptConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

    # Never publish before the decision and outbox transaction have committed.
    if not await job_delivery.deliver(state.database, state.runs, execution_id):
        response.status_code = 202
    return ResumeResult(interrupt_id=interrupt_id, run_id=run_id, execution_id=execution_id)
