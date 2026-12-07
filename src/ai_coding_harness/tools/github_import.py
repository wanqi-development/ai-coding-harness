"""Download a pinned GitHub file or subtree into a skill authoring session."""

from __future__ import annotations

import posixpath
import re
import shlex
from datetime import timedelta
from urllib.parse import quote
from uuid import uuid4

import httpx
from langchain_core.tools import BaseTool, tool

from ai_coding_harness.constants.paths import import_root
from ai_coding_harness.sandbox.proxy import OpenSandboxProxy
from ai_coding_harness.server.resources import relative_path
from ai_coding_harness.tools.skill_args import (
    DownloadGithubPathArgs,
)

_SHA = re.compile(r"[0-9a-f]{40}")
_REGULAR_MODES = {"100644", "100755"}
_MAX_FILES = 50
_MAX_BYTES = 8 * 1024 * 1024


def _sha(value: str) -> str:
    if not _SHA.fullmatch(value):
        raise ValueError("GitHub 返回了无效的对象标识")
    return value


async def _select_files(client: httpx.AsyncClient, base: str, root: str, path: str):
    """Resolve the requested path before expanding any directory."""
    entry = {"type": "tree", "sha": root}
    for part in path.split("/") if path else ():
        if entry["type"] != "tree":
            raise ValueError("GitHub 路径不存在")
        response = await client.get(f"{base}/git/trees/{_sha(entry['sha'])}")
        tree = response.raise_for_status().json()
        if tree["truncated"]:
            raise ValueError("目录索引已截断，请指定更小的目录或文件")
        entry = next((item for item in tree["tree"] if item["path"] == part), None)
        if entry is None:
            raise ValueError("GitHub 路径不存在")
    if entry["type"] == "blob" and entry["mode"] in _REGULAR_MODES:
        return [(path, entry["size"], entry["mode"] == "100755")], []
    if entry["type"] != "tree":
        raise ValueError("只支持 GitHub 普通文件和目录")
    response = await client.get(f"{base}/git/trees/{_sha(entry['sha'])}", params={"recursive": "1"})
    tree = response.raise_for_status().json()
    if tree["truncated"]:
        raise ValueError("目录索引已截断，请指定更小的目录或文件")
    files, skipped = [], []
    for item in tree["tree"]:
        if item["type"] == "tree":
            continue
        filename = relative_path(posixpath.join(path, item["path"]))
        if item["type"] == "blob" and item["mode"] in _REGULAR_MODES:
            files.append((filename, item["size"], item["mode"] == "100755"))
        else:
            skipped.append(filename)
    return files, skipped


async def _download_bytes(client: httpx.AsyncClient, url: str, commit: str, expected: int) -> bytes:
    data = bytearray()
    async with client.stream(
        "GET",
        url,
        params={"ref": commit},
        headers={"Accept": "application/vnd.github.raw+json"},
    ) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > expected:
                raise ValueError("GitHub 返回的文件大小与所选提交的索引不一致")
            data.extend(chunk)
    if len(data) != expected:
        raise ValueError("GitHub 返回的文件不完整")
    return bytes(data)


def build_github_download_tool(
    sandbox: OpenSandboxProxy,
    session_id: str,
    token: str = "",
) -> BaseTool:
    @tool(args_schema=DownloadGithubPathArgs)
    async def download_github_path(repository: str, path: str, ref: str | None = None) -> dict:
        """Download a GitHub file or subtree. Use owner/repo, a repo-relative path and an optional branch, tag or commit."""
        try:
            base = f"/repos/{repository}"
            headers = {"Accept": "application/vnd.github+json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            async with httpx.AsyncClient(
                base_url="https://api.github.com",
                headers=headers,
                timeout=20,
            ) as client:
                if ref is None:
                    response = await client.get(base)
                    ref = response.raise_for_status().json()["default_branch"]
                response = await client.get(f"{base}/commits/{quote(ref, safe='')}")
                revision = response.raise_for_status().json()
                commit = _sha(revision["sha"])
                files, skipped = await _select_files(
                    client, base, revision["commit"]["tree"]["sha"], path
                )
                if not files:
                    raise ValueError("所选目录里没有可下载的普通文件")
                if len(files) > _MAX_FILES or sum(size for _, size, _ in files) > _MAX_BYTES:
                    raise ValueError("所选内容超过 50 个文件或 8 MiB，请指定更小的目录")
                downloaded = {
                    name: (
                        await _download_bytes(
                            client,
                            f"{base}/contents/{quote(name, safe='/')}",
                            commit,
                            size,
                        ),
                        executable,
                    )
                    for name, size, executable in files
                }
        except httpx.HTTPStatusError as exc:
            return {"error": f"GitHub 请求失败（HTTP {exc.response.status_code}）"}
        except httpx.RequestError:
            return {"error": "无法连接 GitHub 或读取请求超时"}
        except (KeyError, TypeError):
            return {"error": "GitHub 返回了无法识别的仓库数据"}
        except ValueError as exc:
            return {"error": str(exc)}

        destination = f"{import_root(session_id)}/{uuid4().hex}"
        directories = sorted({posixpath.dirname(f"{destination}/{name}") for name in downloaded})
        result = await sandbox.run(
            shlex.join(["mkdir", "-p", "--", *directories]),
            timeout=timedelta(seconds=10),
        )
        if not result.ok:
            return {"error": "无法创建本会话的 GitHub 下载目录"}
        for name, (content, executable) in downloaded.items():
            await sandbox.write_file(
                f"{destination}/{name}", content, mode=0o755 if executable else 0o644
            )
        return {
            "repository": repository,
            "commit": commit,
            "path": f"{destination}/{path}" if path else destination,
            "files": sorted(downloaded),
            "skipped": sorted(skipped),
        }

    return download_github_path
