"""Build the sanitized payload for a durable chat submission."""

from typing import TYPE_CHECKING, Any

from ai_coding_harness.safety.credential_pii import (
    credential_detector,
    credential_terms,
    redact_credentials,
)

if TYPE_CHECKING:
    from ai_coding_harness.api.schemas import ChatRequest
    from ai_coding_harness.config import Settings
    from ai_coding_harness.session.context import Session


def build_chat_payload(req: "ChatRequest", session: "Session", settings: "Settings") -> dict[str, Any]:
    detector = credential_detector(credential_terms(settings, session.repo))
    answers = []
    for answer in req.answers or []:
        if answer.other is None:
            answers.append({"step_id": answer.step_id, "choice": answer.choice})
        else:
            answers.append({
                "step_id": answer.step_id,
                "other": redact_credentials(answer.other, detector),
            })
    return {
        "message": redact_credentials(req.message, detector),
        "actor_id": session.request_actor_id,
        "clarification_id": req.clarification_id,
        "choice": req.choice,
        "answers": answers or None,
    }
