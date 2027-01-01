"""Number-scoped corrections through the compiled graph, with deterministic provider replies."""

import json
import logging
from time import perf_counter
from types import SimpleNamespace

import pytest

from ai_coding_harness.server.memory_progress import Progress, current
from tests.test_memory_graph import plan
from tests.test_memory_scheduling import body, generate, spec  # noqa: F401


@pytest.fixture
def progress(caplog):
    caplog.set_level(logging.INFO, logger="ai_coding_harness.server.repository_memory")
    trace = SimpleNamespace(refresh_id="test", repository_id=1, target="a" * 40,
                            stage="generate", started=perf_counter())
    value = Progress(trace, None)
    token = current.set(value)
    try:
        yield value
    finally:
        current.reset(token)


async def test_selective_correction_can_shrink_twice(generate, progress, caplog):  # noqa: F811
    calls = []

    async def respond(fixed, data):
        calls.append(tuple(fixed["targets"]))
        answer = body(fixed)
        if len(calls) == 1:
            answer["D001"]["content"]["startup"] = "a" * 301
            answer["D002"]["content"] = "accepted-once"
            del answer["D003"]
        elif len(calls) == 2:
            feedback = fixed["correction"]
            assert feedback["attempt"] == 1
            assert set(feedback["documents"]) == {"D001", "D003"}
            failure = feedback["documents"]["D001"]
            assert failure["original"]["content"]["startup"] == "a" * 301
            assert "field=content.startup" in failure["error"] and "expected_max=300" in failure["error"]
            assert "missing_number" in feedback["documents"]["D003"]["error"]
            assert "accepted-once" not in str(data)
            answer["D001"]["content"]["startup"] = "python main.py"
            answer["D003"]["source_paths"] = ["not-read.py"]
        else:
            assert fixed["correction"]["attempt"] == 2
            assert "unknown_source" in fixed["correction"]["documents"]["D003"]["error"]
        return answer

    result = await generate(plan(), respond)
    assert calls == [("D001", "D002", "D003", "D004"), ("D001", "D003"), ("D003",)]
    docs = result["draft"].documents
    assert "python main.py" in docs[0].content and docs[1].content == "accepted-once"
    assert progress.counts["completed"] == 4 and progress.counts["failed"] == 0
    assert "correction_attempt=1 correction_status=failed" in caplog.text
    assert "correction_attempt=2 correction_status=success" in caplog.text
    assert "accepted-once" not in caplog.text and "not-read.py" not in caplog.text


@pytest.mark.parametrize("case", ["syntax", "top_duplicate", "nested_duplicate", "missing", "bad_type"])
async def test_decode_and_identity_failures_choose_reliable_scope(generate, case):  # noqa: F811
    calls = []

    async def respond(fixed, data):
        calls.append(tuple(fixed["template"]))
        answer = body(fixed)
        if len(calls) > 1:
            return answer
        if case == "syntax":
            return '{"D001":'
        if case == "top_duplicate":
            return '{"D002":{},' + json.dumps(answer)[1:]
        if case == "nested_duplicate":
            return json.dumps(answer).replace('"D002": {', '"D002": {"content":"bad",')
        if case == "missing":
            del answer["D002"]
        else:
            answer["D002"] = 123
        return answer

    result = await generate(plan(), respond)
    assert result["draft"] and len(calls) == 2
    assert calls[1] == (calls[0] if case == "syntax" else ("D002",))


@pytest.mark.parametrize("case", ["syntax", "overwrite", "provider"])
async def test_exhaustion_never_overwrites_or_publishes_partial_work(generate, progress, case):  # noqa: F811
    calls = []

    async def respond(fixed, data):
        calls.append(tuple(fixed["template"]))
        answer = body(fixed)
        if len(calls) == 1:
            del answer["D002"]
            return answer
        if case == "provider":
            raise RuntimeError("PRIVATE")
        if case == "overwrite":
            answer["D001"] = {"content": "PRIVATE", "source_paths": ["app.py"]}
            return answer
        return "{"

    result = await generate(plan(), respond)
    assert calls[1:] == [("D002",)] * (1 if case == "provider" else 2)
    assert result["draft"] is None and "PRIVATE" not in str(result)
    failed = result["batches"]["D001"]
    assert failed.status == "failed" and len(failed.documents) == 3
    assert progress.counts["completed"] == 3 and progress.counts["failed"] == 1


async def test_feedback_redacts_sensitive_data_and_omits_oversized_originals(generate, progress, caplog):  # noqa: F811
    calls = []
    secret = "ghp_" + "x" * 36

    async def respond(fixed, data):
        calls.append(tuple(fixed["template"]))
        assert secret not in str(data)
        answer = body(fixed)
        if len(calls) == 1:
            answer["D003"]["content"] = secret
        elif len(calls) == 2:
            assert "sensitive_document" in str(fixed["correction"])
            answer["D003"]["content"] = "字" * 50000
        else:
            assert fixed["correction"]["original_omitted"]
            assert "original" not in fixed["correction"]["documents"]["D003"]
        return answer

    result = await generate(plan(), respond)
    assert result["draft"] and calls[1:] == [("D003",), ("D003",)]
    assert secret not in str(result) + caplog.text


async def test_dynamic_number_keeps_planned_identity(generate):  # noqa: F811
    response = plan()
    response["documents"]["contract"]["login"] = spec()

    async def respond(fixed, data):
        answer = body(fixed)
        if "D005" in answer and "correction" not in fixed:
            answer["D005"]["slug"] = "forged"
        return answer

    result = await generate(response, respond)
    assert result["draft"].documents[-1].slug == "login"
