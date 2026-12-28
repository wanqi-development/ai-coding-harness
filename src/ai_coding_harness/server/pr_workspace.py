"""coding 继续已有 PR 前的 head 安全同步。"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from datetime import timedelta
from typing import Any


@dataclass(frozen=True)
class PullSyncResult:
    ok: bool
    message: str = ""
    pull: dict[str, Any] | None = None
    preserved: bool = False
    local_head_sha: str | None = None


def pull_head(pull: dict[str, Any]) -> tuple[str, str]:
    head = pull.get("head")
    if not isinstance(head, dict):
        return "", ""
    return str(head.get("ref") or "").strip(), str(head.get("sha") or "").strip()


def pull_refs(pull: dict[str, Any]) -> dict[str, str] | None:
    """取 PR 的 base / head diff 参照；分支名优先，缺失时回落到 SHA。"""
    base = pull.get("base")
    head = pull.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        return None
    base_ref = str(base.get("ref") or base.get("sha") or "").strip()
    head_ref = str(head.get("ref") or head.get("sha") or "").strip()
    return {"base": base_ref, "head": head_ref} if base_ref and head_ref else None


def sync_command(
    *, repo_url: str, repo_dir: str, head_ref: str, head_sha: str, verify_origin: bool = False,
    require_existing: bool = True,
) -> str:
    """快进落后分支，保留已包含 PR head 的本地提交。"""
    origin_check = '[ "$(git remote get-url origin)" = "$repo_url" ] || exit 41' if verify_origin else ""
    missing = 'echo "__HARNESS_WORKSPACE_MISSING__"; exit 46' if require_existing else (
        'mkdir -p "$(dirname "$repo_dir")"\n  git clone --branch "$head_ref" -- "$repo_url" "$repo_dir"'
    )
    dirty_branch_check = '&& [ "$(git symbolic-ref --quiet --short HEAD)" = "$head_ref" ]'
    return f"""set -eu
repo_url={shlex.quote(repo_url)}
repo_dir={shlex.quote(repo_dir)}
head_ref={shlex.quote(head_ref)}
head_sha={shlex.quote(head_sha)}
[ ! -L "$repo_dir" ] || exit 41
[ ! -L "$(dirname "$repo_dir")" ] || exit 41
[ ! -L "$(dirname "$(dirname "$repo_dir")")" ] || exit 41
if [ ! -e "$repo_dir" ]; then
  {missing}
elif [ ! -d "$repo_dir/.git" ] || [ -L "$repo_dir/.git" ]; then
  echo "__HARNESS_REPO_NOT_GIT__"
  exit 41
else
  [ "$(git -C "$repo_dir" symbolic-ref --quiet HEAD)" = "refs/heads/$head_ref" ] || exit 41
fi
cd "$repo_dir"
{origin_check}
git fetch origin "$head_ref"
remote_sha=$(git rev-parse FETCH_HEAD)
if [ "$remote_sha" != "$head_sha" ]; then
  echo "__HARNESS_HEAD_MOVED__"
  exit 43
fi
worktree_status=$(git status --porcelain)
current_sha=$(git rev-parse HEAD)
if [ -n "$worktree_status" ]; then
  if git merge-base --is-ancestor "$head_sha" "$current_sha" {dirty_branch_check}; then
    echo "__HARNESS_WORKTREE_PRESERVED__"
    echo "__HARNESS_SYNCED__ $current_sha"
    exit 0
  fi
  echo "__HARNESS_WORKTREE_DIRTY__"
  exit 42
fi
target_sha=$head_sha
local_ref="refs/heads/$head_ref"
if git show-ref --verify --quiet "$local_ref"; then
  local_sha=$(git rev-parse "$local_ref")
  if ! git merge-base --is-ancestor "$local_sha" "$head_sha"; then
    if ! git merge-base --is-ancestor "$head_sha" "$local_sha"; then
      echo "__HARNESS_DIVERGED__"
      exit 44
    fi
    target_sha=$local_sha
  fi
fi
if [ "$target_sha" = "$head_sha" ]; then
  git merge --ff-only --no-edit "$head_sha"
fi
current_sha=$(git rev-parse HEAD)
if [ "$current_sha" != "$target_sha" ]; then
  echo "__HARNESS_HEAD_MISMATCH__"
  exit 45
fi
echo "__HARNESS_SYNCED__ $current_sha"
"""


def _failure_message(output: str, number: int) -> str:
    if "__HARNESS_WORKSPACE_MISSING__" in output:
        return f"PR #{number} 已准备的任务工作区不存在，禁止自动重建。"
    if "__HARNESS_REPO_NOT_GIT__" in output:
        reason = "项目目录存在但不是 git 仓库"
    elif "__HARNESS_WORKTREE_DIRTY__" in output:
        reason = "工作区存在未提交的本地修改"
    elif "__HARNESS_DIVERGED__" in output:
        reason = "本地分支与 PR 远端已经分叉"
    elif "__HARNESS_HEAD_MOVED__" in output:
        reason = "同步期间 PR head 又发生了变化"
    elif "__HARNESS_HEAD_MISMATCH__" in output:
        reason = "同步后的本地 HEAD 与预期提交不一致"
    else:
        reason = "git fetch / checkout 失败"
    return (
        f"PR #{number} 的最新提交无法安全同步到工作区：{reason}。"
        "本轮未绑定代码任务，请先检查工作区或 PR 分支后重试。"
    )


async def sync_pull_workspace(
    runtime: Any,
    *,
    repo_url: str,
    repo_dir: str,
    pull: dict[str, Any],
    verify_origin: bool = False,
    require_existing: bool = True,
) -> PullSyncResult:
    number = int(str(pull.get("number") or 0))
    head_ref, head_sha = pull_head(pull)
    if number <= 0 or not head_ref or not head_sha:
        return PullSyncResult(
            False,
            "PR 快照缺少编号、head 分支或 head SHA，无法安全同步工作区。",
            pull,
        )
    command = sync_command(
        repo_url=repo_url,
        repo_dir=repo_dir,
        head_ref=head_ref,
        head_sha=head_sha,
        verify_origin=verify_origin, require_existing=require_existing,
    )
    try:
        result = await runtime.sandbox.run(
            command,
            timeout=timedelta(seconds=320),
        )
    except Exception as exc:  # noqa: BLE001
        return PullSyncResult(
            False,
            f"PR #{number} 同步工作区失败：{type(exc).__name__}。本轮未绑定代码任务。",
            pull,
        )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    synced = re.search(
        r"^__HARNESS_SYNCED__ ([0-9a-f]{40}(?:[0-9a-f]{24})?)\r?$",
        result.stdout or "", re.MULTILINE,
    )
    if result.exit_code != 0 or synced is None:
        return PullSyncResult(False, _failure_message(output, number), pull)
    if "__HARNESS_WORKTREE_PRESERVED__" in output:
        return PullSyncResult(
            True,
            f"PR #{number} 工作区已包含远端提交，保留本地提交和未提交改动。",
            pull,
            preserved=True,
            local_head_sha=synced[1],
        )
    return PullSyncResult(True, pull=pull, local_head_sha=synced[1])


@dataclass(frozen=True)
class SourceState:
    relation: str
    local: str
    remote: str

    @property
    def blocked(self):
        return self.relation in {"dirty", "diverged", "behind", "unverified"}

    def permits(self, name, command, *, coder):
        if not self.blocked:
            return True
        if name in {"ls", "read_file", "glob", "grep"}:
            return True
        if name != "execute":
            return False
        if coder and self.relation == "diverged" and command == f"git merge {self.remote}":
            return True
        return command in {
            "git status", "git status --short", "git status --short --branch", "git diff", "git diff --cached",
            f"git diff HEAD {self.remote}", f"git diff --stat HEAD {self.remote}",
            f"git log --oneline HEAD..{self.remote}", f"git log --oneline {self.remote}..HEAD",
        }

    @property
    def message(self):
        reason = {
            "unverified": "原 PR 来源已无法核验，禁止继续写入",
            "dirty": "本地落后且有未提交修改，保留现场，只允许只读核对差异",
            "diverged": "双方分叉，保留现场，须经用户批准后由 Coding 合并已核验的来源提交",
            "behind": "远端已推进，未沿用原操作，请重新核验",
            "advanced": "已安全快进，远端新增提交不计入 Coding 成果",
        }.get(self.relation, "来源版本已核验")
        hint = f" 可用 git diff HEAD {self.remote} 核对差异。" if self.blocked else ""
        return f"{reason}。本地 HEAD {self.local}，PR HEAD {self.remote}。{hint}"


class SourceMoved(ValueError):
    """The platform, fetched ref or checkout changed between observations."""


async def check_source(sandbox, guard, tip: str, previous: str, *, advance_from: str = "") -> SourceState:
    """Fetch into an isolated ref. Only a second, pinned pass may fast-forward."""
    from uuid import uuid4

    if not all(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha or "")
               for sha in (tip, previous, advance_from or tip)):
        raise ValueError("缺少可信的 PR 来源提交，无法判断远端历史。")
    command = guard.command(inspect_source=True) + f"""
tip={tip}
prior={previous}
advance={shlex.quote(advance_from)}
scratch=refs/harness/verify/{uuid4().hex}
""" + r"""
ref="refs/heads/$expected"
trap 'git update-ref -d "$scratch"' EXIT
git -c credential.helper= fetch --no-write-fetch-head --no-tags --no-recurse-submodules --refmap= \
  -- origin "+$ref:$scratch" >&2 || exit 50
[ "$(git rev-parse --verify "$scratch^{commit}")" = "$tip" ] || exit 51
git merge-base --is-ancestor "$prior" "$tip" || exit 52
git merge-base --is-ancestor "$base" "$tip" || exit 52
if [ "$head" = "$tip" ]; then
  relation=equal
elif git merge-base --is-ancestor "$tip" "$head"; then
  relation=ahead
elif git merge-base --is-ancestor "$head" "$tip"; then
  relation=behind
  if [ "$dirty" = yes ] || [ "$pending" = yes ]; then relation=dirty; fi
else
  git merge-base "$head" "$tip" >/dev/null || exit 52
  relation=diverged
  if [ "$pending" = yes ] && [ -f "$gitdir/MERGE_HEAD" ] &&
     [ "$(git rev-parse MERGE_HEAD)" = "$tip" ]; then relation=resolving; fi
fi
live=$(git -c credential.helper= ls-remote --refs origin "$ref") || exit 50
[ "$live" = "$(printf '%s\t%s' "$tip" "$ref")" ] || exit 51
[ "$(git rev-parse HEAD)" = "$head" ] && [ "$(git symbolic-ref HEAD)" = "$actual" ] || exit 51
if [ -n "$advance" ]; then
  [ "$advance" = "$head" ] && [ "$relation" = behind ] || exit 51
  status=$(git status --porcelain --untracked-files=all --ignore-submodules=none)
  [ -z "$status" ] || exit 51
  git -c core.hooksPath=/dev/null merge --no-overwrite-ignore --ff-only --no-edit "$tip" >&2 || exit 53
  head=$(git rev-parse HEAD)
  [ "$head" = "$tip" ] && [ "$(git symbolic-ref HEAD)" = "$actual" ] || exit 53
  relation=advanced
fi
printf '%s %s\n' "$relation" "$head"
"""
    result = await sandbox.run(command, timeout=timedelta(seconds=180), allow_replay=False)
    if result.exit_code == 51:
        raise SourceMoved("核验期间来源分支或工作区发生变化。")
    if result.exit_code == 52:
        raise ValueError("PR 来源分支回退、改写或历史无法确认，已阻断同步和写入。")
    if result.exit_code == 50:
        raise ValueError("PR 来源分支不存在或无法读取，不会补建分支。")
    if result.exit_code == 53:
        raise ValueError("快进或快进后核验失败，请核对本地现场。")
    guard.verify(result)
    match = re.fullmatch(r"(equal|ahead|behind|dirty|diverged|resolving|advanced) ([0-9a-f]{40}(?:[0-9a-f]{24})?)",
                         result.stdout.strip())
    if not match:
        raise ValueError("无法确认 PR 来源核验结果。")
    return SourceState(match[1], match[2], tip)
