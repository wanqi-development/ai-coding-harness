"""Per-document provenance is assigned by the publisher, never by model input."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from ai_coding_harness.server.memory_draft import Document, VerifiedDraft
from ai_coding_harness.server.memory_publication import read_publication

SHA = "a" * 40


def documents():
    return [
        Document(kind=kind, slug=slug, content="content", source_paths=["app.py"])
        for kind, slug in (
            ("profile", ""), ("directory", ""), ("architecture", "overview"),
            ("architecture", "modules"), ("contract", "login"),
        )
    ]


@pytest.mark.parametrize("commit", [SHA, "b" * 64])
def test_verified_draft_does_not_leak_fields_to_model(commit):
    docs = documents()
    stamped = VerifiedDraft.at_commit(docs, commit)
    assert stamped.as_documents() == docs
    assert {doc.verified_commit for doc in stamped.documents} == {commit}
    with pytest.raises(ValidationError):
        Document.model_validate(stamped.documents[0].model_dump())


@pytest.mark.parametrize("invalid", ["abc", "x" * 40, "", "a" * 41])
def test_invalid_commit(invalid):
    with pytest.raises(ValidationError):
        VerifiedDraft.at_commit(documents(), invalid)


@pytest.mark.parametrize("issue", ["legacy", "missing", "mismatch"])
async def test_legacy_snapshot_and_corrupt_provenance(issue):
    draft = VerifiedDraft.at_commit(documents(), SHA).model_dump()
    if issue == "legacy":
        for doc in draft["documents"]:
            del doc["verified_commit"]
    elif issue == "missing":
        del draft["documents"][0]["verified_commit"]
    else:
        draft["documents"][0]["verified_commit"] = "c" * 40
    value = {
        "repository_id": 1, "version": 1, "base_ref": "main", "previous": None,
        "commit": SHA, "draft": draft, "digests": {"index.md": "digest"},
    }
    store = SimpleNamespace(aget=AsyncMock(return_value=SimpleNamespace(value=value)))
    if issue == "legacy":
        receipt = await read_publication(store, "index.md", 1)
        assert receipt.draft.documents[0].verified_commit == SHA
        assert "verified_commit" not in draft["documents"][0]
    else:
        with pytest.raises(ValidationError):
            await read_publication(store, "index.md", 1)
