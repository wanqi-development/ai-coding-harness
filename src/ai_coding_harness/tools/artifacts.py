"""Publish a finished sandbox output file as a durable chat resource."""

from __future__ import annotations

import logging

from langchain_core.tools import tool

from ai_coding_harness.config import Settings
from ai_coding_harness.server.resources import ResourceError
from ai_coding_harness.server.resources import publish_artifact as store_artifact

logger = logging.getLogger(__name__)


def build_artifact_tool(settings: Settings, sandbox, session_id: str):
    @tool
    async def publish_artifact(path: str) -> str:
        """发布输出目录中的正式交付文件，返回聊天中可预览和下载的稳定链接。

        path 可以是输出目录内的相对路径，或输出目录、临时目录内的绝对路径。
        先完成写入再发布。把工具返回的 Markdown 链接原样放在给用户的回复中。
        """
        try:
            artifact_id, item = await store_artifact(settings, sandbox, session_id, path)
        except ResourceError as exc:
            return f"交付物发布失败：{exc}"
        except Exception:
            logger.exception("交付物发布失败")
            return "交付物暂时无法保存，请稍后重试。"
        url = f"/sessions/{session_id}/resources/artifact/{artifact_id}"
        return f"已发布 {item.filename}（{item.size} 字节）。\n\n[打开交付物]({url})"

    return publish_artifact
