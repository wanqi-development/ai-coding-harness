"""Exercise the same prepare/submit boundary as the interrupt route."""

from ai_coding_harness.server.interrupts import delivery
from ai_coding_harness.server.interrupts.handlers import HANDLERS
from ai_coding_harness.server.interrupts.schema import InterruptChoice, SubmissionContext


async def submit_choice(db, row, choice):
    decision = await HANDLERS[row.kind].prepare(row, InterruptChoice(choice=choice), SubmissionContext(db, None))
    return await delivery.submit(db, row, decision)
