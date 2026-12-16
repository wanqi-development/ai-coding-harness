"""Provide platform authoring conventions to the skill-creator agent."""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage

_CORE_GUIDE = """## Skill 的目录结构和正文规范

每一个草稿是一个完整目录。根目录必须有 `SKILL.md`。按需组织 `scripts/`（可执行脚本）、`references/`（按需查阅的资料）、`assets/`（模板、图片、数据），也可以保留 `LICENSE` 等根目录文件和其他子目录。

`SKILL.md` 使用 YAML frontmatter，必填 `name` 和 `description`。名称与目录一致，使用小写字母、数字及分隔用的单连字符，最多 64 个字符。描述最多 1024 个字符，并写清它做什么以及何时使用。允许的补充字段为 `license`、`compatibility`、`metadata` 和实验性的 `allowed-tools`。平台角色权限决定可用工具。

正文写出实际需要的输入、关键步骤、判断条件和完成标准。用来自 Skill 根目录的相对路径引用包内资料，说明何时读资料、使用资源或执行脚本。脚本应自包含或写清所需依赖和输入输出。

格式依据 https://agentskills.io/specification。平台保留文件字节、相对路径及可执行标记。
"""


class SkillCreatorMiddleware(AgentMiddleware):
    async def awrap_model_call(self, request, handler):
        system = request.system_message
        prefix = system.text if system else ""
        return await handler(
            request.override(system_message=SystemMessage(content=f"{prefix}\n\n{_CORE_GUIDE}"))
        )
