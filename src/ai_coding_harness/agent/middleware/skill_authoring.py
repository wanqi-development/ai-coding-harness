"""Provide platform authoring conventions to the skill-creator agent."""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage

from ai_coding_harness.constants.paths import SKILL_CREATOR_CORE_GUIDE


class SkillCreatorMiddleware(AgentMiddleware):
    def __init__(self, sandbox, prepare=None):
        self._sandbox = sandbox
        self._prepare = prepare
        self._core: str | None = None

    async def abefore_agent(self, state, runtime, config):
        if self._prepare is not None:
            await self._prepare()

    async def awrap_model_call(self, request, handler):
        if self._core is None:
            self._core = await self._sandbox.read_file(SKILL_CREATOR_CORE_GUIDE)
        system = request.system_message
        prefix = system.text if system else ""
        return await handler(
            request.override(system_message=SystemMessage(content=f"{prefix}\n\n{self._core}"))
        )
