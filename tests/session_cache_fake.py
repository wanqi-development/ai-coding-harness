"""Minimal snapshot cache for route tests with lightweight session stubs."""

from types import SimpleNamespace


class StubSessionCache:
    def __init__(self, sessions=None):
        self.sessions = sessions or {}

    async def get(self, session_id):
        session = self.sessions.get(session_id)
        return SimpleNamespace(to_session=lambda: session) if session is not None else None

    async def put_if_absent(self, snapshot):
        self.sessions.setdefault(str(snapshot.public_id), snapshot.to_session())
