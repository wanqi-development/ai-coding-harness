"""Local identity checks for a bound task. Never fetch, create or repair on failure."""

import re
import shlex
from dataclasses import dataclass
from datetime import timedelta
from pathlib import PurePosixPath


class WorkspaceMismatch(ValueError):
    """Safe to return to the caller. Never include command output or remote URLs."""


@dataclass(frozen=True)
class TaskGit:
    directory: str
    task_id: int
    repository_id: int
    branch: str
    url: str
    base: str
    external: bool

    @classmethod
    def bound(cls, session, workspace):
        task = workspace.task
        binding = session.get_repository(task.session_repo_id)
        if task.session_id != session.db_id:
            raise WorkspaceMismatch("任务工作区会话已变化。")
        return cls(task.repo_dir, task.task_id, binding.repository_id, task.branch,
                   session.for_repository(binding.id).repo.web_url,
                   (workspace.details or {}).get("base_commit", ""), task.pr_number is not None)

    def identity(self) -> str:
        path = PurePosixPath(self.directory)
        if (not path.is_absolute() or ".." in path.parts or not self.branch
                or path.parts[-3:] != ("tasks", str(self.task_id), str(self.repository_id))
                or not re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", self.base)):
            raise WorkspaceMismatch("任务工作区路径或登记基线异常。")
        repo = path.parents[2] / "repos" / f"repo-{self.repository_id}"
        link = """
[ -d .git ] && [ "$gitdir" -ef .git ] && [ "$common" -ef .git ] || fail identity
""" if self.external else """
[ -f .git ] && [ ! -L "$repo" ] && [ ! -L "$repo/.git" ] &&
  [ ! -L "$(dirname "$repo")" ] && [ "$common" -ef "$repo/.git" ] || fail identity
case "$gitdir" in "$common"/worktrees/*) ;; *) fail identity ;; esac
[ "$(cat "$gitdir/gitdir")" -ef .git ] || fail identity
"""
        return f"""set -eu
export GIT_OPTIONAL_LOCKS=0 GIT_NO_REPLACE_OBJECTS=1
dir={shlex.quote(self.directory)}
repo={shlex.quote(str(repo))}
url={shlex.quote(self.url)}
expected={shlex.quote(self.branch)}
base={self.base}
actual=unknown
dirty=unknown
fail() {{
  printf 'TASK_GIT:%s:%s:%s\\n' "$1" "$dirty" "$actual"
  exit 47
}}
[ ! -L "$dir" ] && [ ! -L "$(dirname "$dir")" ] &&
  [ ! -L "$(dirname "$(dirname "$dir")")" ] && cd "$dir" || fail directory
[ ! -L .git ] && [ -e .git ] && [ "$(git rev-parse --show-toplevel)" -ef . ] || fail identity
gitdir=$(git rev-parse --absolute-git-dir)
common=$(git rev-parse --path-format=absolute --git-common-dir)
{link}
head=$(git rev-parse --verify HEAD)
actual=$(git symbolic-ref --quiet HEAD || echo detached)
state=$(git status --porcelain --untracked-files=normal)
if [ -n "$state" ]; then dirty=yes; else dirty=no; fi
[ "$(git remote get-url --all origin)" = "$url" ] &&
  [ "$(git remote get-url --push --all origin)" = "$url" ] || fail origin
for op in rebase-apply rebase-merge BISECT_START; do
  [ ! -e "$gitdir/$op" ] || fail operation
done
pending=no
for op in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD; do
  if [ -e "$gitdir/$op" ]; then
    [ "$pending" = no ] && git rev-parse --verify "$op^{{commit}}" >/dev/null || fail operation
    pending=yes
  fi
done
if [ "$pending" = no ]; then
  conflicts=$(git ls-files -u)
  [ -z "$conflicts" ] && [ ! -d "$gitdir/sequencer" ] || fail operation
fi
"""

    def command(self, actions=(), *, lease=False, inspect_source=False):
        command = self.identity() + """
[ "$actual" = "refs/heads/$expected" ] || fail branch
git merge-base --is-ancestor "$base" "$head" || fail baseline
"""
        remote = "push" in actions or "fetch" in actions
        if remote:
            command += '\n[ "$pending" = no ] || fail operation\n'
        if remote or inspect_source:
            command += """
fetch=$(git config --get-all remote.origin.fetch || :)
case "$fetch" in ''|'+refs/heads/*:refs/remotes/origin/*') ;; *) fail config ;; esac
for key in remote.origin.mirror push.followTags push.autoSetupRemote; do
  [ "$(git config --type=bool --default=false "$key")" = false ] || fail config
done
case "$(git config --get push.recurseSubmodules || :)" in ''|no|false) ;; *) fail config ;; esac
"""
        if lease:
            command += """
ref="refs/heads/$expected"
tip=$(git ls-remote --refs origin "$ref") || fail lease
tracked=$(git rev-parse --verify "refs/remotes/origin/$expected") || fail lease
[ "$tip" = "$(printf '%s\\t%s' "$tracked" "$ref")" ] &&
  git merge-base --is-ancestor "$tracked" "$head" || fail lease
"""
        return command

    def verify(self, result):
        if result.exit_code == 0 and not getattr(result, "truncated", False):
            return
        match = re.search(r"^TASK_GIT:(\w+):(\w+):([^\r\n]+)", getattr(result, "stdout", "") or "", re.MULTILINE)
        reason, dirty, branch = match.groups() if match else ("unknown", "unknown", "unknown")
        cause = {
            "directory": "目录缺失或被重定向，禁止自动重建",
            "identity": "仓库根或共享 Git 目录不匹配",
            "branch": "分支不符，可请求系统核验能否安全切回",
            "origin": "来源仓库或推送地址变化",
            "operation": "存在未完成或异常的 Git 操作",
            "config": "远端配置可能改写其他引用",
            "baseline": "当前提交不包含登记基线",
            "unsafe": "工作区不干净、操作未结束或切回存在风险",
            "current": "当前已在登记分支",
            "unique": "当前 HEAD 含有目标分支未包含的提交",
            "occupied": "目标分支已被其他工作树占用",
            "target": "登记的本地任务分支不存在",
            "changed": "确认期间分支或提交发生变化",
            "lease": "远端已变化或分叉，禁止覆盖",
        }.get(reason, "无法核验 Git 身份，禁止自动重建")
        changes = {"yes": "有本地修改", "no": "干净"}.get(dirty, "修改状态未知")
        raise WorkspaceMismatch(
            f"任务工作区已阻断，{cause}。预期 {self.branch}，实际 {branch.removeprefix('refs/heads/')}，"
            f"{changes}。已保留现场。"
        )

    async def check(self, sandbox, actions=(), *, lease=False):
        result = await sandbox.run(self.command(actions, lease=lease), timeout=timedelta(seconds=30))
        self.verify(result)
