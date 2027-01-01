"""Bounded exploration of a filtered, immutable Git tree."""

from __future__ import annotations

import base64
import json
import re
import shlex
from pathlib import PurePosixPath
from time import perf_counter
from types import MappingProxyType

from ai_coding_harness.safety.redact import redact

from .memory_diagnostics import MemoryRuleError
from .memory_progress import record
from .memory_protocol import Directory, ReadFile, parse_read
from .memory_snapshot import _MAX_BYTES, _PRIVATE, _READER, EXCLUSION_REASONS, run_git, source_tree


async def follow_up_read(context, reader, action):
    """Only line reads and code hits contribute actual source evidence."""
    context.check_read()
    summary = action.pop("summary", "已请求仓库材料")
    if (not isinstance(summary, str) or not summary.strip() or len(summary) > 480
            or redact(summary, reader.terms) != summary):
        raise MemoryRuleError("补读摘要无效。", "invalid_read_summary", "summary")
    result = await reader.execute(json.dumps(action, ensure_ascii=False))
    if result.get("status") == "unavailable":
        # Compression drops old results. Keep the negative evidence in its summary.
        summary = f"该文件不可作为证据（{result['reason']}）。{summary}"[:480]
    record("read_result", count=len(result["items"]), incomplete=result.get("incomplete", False))
    paths = sorted({hit["path"] for hit in result["items"] if isinstance(hit, dict)})
    context.append_read(action=action, result=result, summary=summary, paths=paths)
    return paths


class EvidenceReader:
    def __init__(self, sandbox, directory, commit, files, terms, *, excluded=None):
        self.sandbox = sandbox
        self.directory = directory
        self.commit = commit
        self.files = MappingProxyType(files)
        self.excluded = MappingProxyType(excluded or {})
        self.terms = terms

    @classmethod
    async def open(cls, sandbox, directory, commit, terms):
        excluded = {}
        files = await source_tree(sandbox, directory, commit, terms, excluded)
        return cls(sandbox, directory, commit, files, terms, excluded=excluded)

    async def execute(self, raw: str) -> dict:
        action = parse_read(raw, set(self.files), excluded=self.excluded)
        # Only snapshot-validated relative paths. Never log a query or a rejected model path.
        path = getattr(action, "path", "-")
        if (not re.fullmatch(r"[\w./-]{1,240}", path) or _PRIVATE.search(path)
                or redact(path, self.terms) != path):
            path = "<redacted>"
        started = perf_counter()
        record("explore", action=action.action, path=path)
        status, reason = "failed", "-"
        try:
            if isinstance(action, ReadFile) and action.path in self.excluded:
                result = self._unavailable(action, self.excluded[action.path])
            else:
                result = await self._execute(action)
            status, reason = result.get("status", "success"), result.get("reason", "-")
            return result
        finally:
            record("explore_end", action=action.action, status=status, reason=reason,
                   duration_ms=int((perf_counter() - started) * 1000))

    def _unavailable(self, action, reason):
        if reason not in EXCLUSION_REASONS:
            raise MemoryRuleError("无法核验文件排除原因。", "snapshot_read_failed")
        return {
            "action": "read_file", "path": action.path, "status": "unavailable", "reason": reason,
            "message": "该文件不可用，不能作为证据。请补读其他文件或根据已有证据出稿，可记录信息缺口。",
            **self._result([], False),
        }

    async def _execute(self, action):
        if isinstance(action, Directory):
            root = PurePosixPath(action.path)
            entries = set()
            for path in self.files:
                relative = PurePosixPath(path)
                if root in relative.parents:
                    child = root / relative.relative_to(root).parts[0]
                    entries.add(str(child) + ("/" if child != relative else ""))
            return self._paths(sorted(entries), 100)

        if isinstance(action, ReadFile):
            paths = [action.path]
        else:
            if redact(action.query, self.terms) != action.query:
                raise MemoryRuleError("检索内容包含敏感信息。", "sensitive_query", "query")
            if action.action == "search_paths":
                return self._paths(sorted(p for p in self.files if action.query in p), action.limit)
            paths = sorted(self.files)

        hits = []
        remaining = _MAX_BYTES
        limit = 500 if isinstance(action, ReadFile) else action.limit
        incomplete = False
        for offset in range(0, len(paths), 128):
            batch = paths[offset:offset + 128]
            payload = {
                "request": action.model_dump(exclude={"path"}),
                "lines": limit - len(hits), "bytes": remaining,
                "objects": [self.files[path] for path in batch],
            }
            # No model text, file names or queries are interpreted as shell syntax.
            encoded = base64.b64encode(json.dumps(payload).encode()).decode("ascii")
            output = await run_git(
                self.sandbox, self.directory,
                f"python3 -I -c {shlex.quote(_READER)} {_MAX_BYTES} lines <<'DATA'\n{encoded}\nDATA",
            )
            for path, row in zip(batch, output.splitlines(), strict=True):
                oid, data = row.split(":", 1)
                if oid != self.files[path]:
                    raise MemoryRuleError("补读对象与固定提交不符。", "object_mismatch", "path")
                result = json.loads(base64.b64decode(data, validate=True))
                if result.get("excluded") and isinstance(action, ReadFile):
                    return self._unavailable(action, result.get("reason"))
                incomplete |= result.get("incomplete", False)
                for number, text in result["lines"]:
                    text = redact(text, self.terms)
                    remaining -= len(path.encode()) + len(text.encode()) + 16
                    if remaining < 0 or len(hits) >= limit:
                        return self._result(hits, True)
                    hits.append({"path": path, "line": number, "text": text})
            if len(hits) == limit or not remaining:
                incomplete |= offset + len(batch) < len(paths)
                break
        return self._result(hits, incomplete)

    def _paths(self, paths, limit):
        result = []
        remaining = _MAX_BYTES
        for path in paths[:limit]:
            remaining -= len(path.encode()) + 1
            if remaining < 0:
                break
            result.append(path)
        return self._result(result, len(result) < len(paths))

    def _result(self, items, incomplete):
        return {"commit": self.commit, "items": items, "incomplete": incomplete}
