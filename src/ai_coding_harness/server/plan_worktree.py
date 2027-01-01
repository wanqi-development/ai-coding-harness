"""Build a Git worktree command for one task/repository pair in a session sandbox."""

import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


@dataclass(frozen=True)
class PlanWorktree:
    project_root: PurePosixPath
    task_id: int
    repository_id: int

    def __post_init__(self) -> None:
        if not self.project_root.is_absolute() or ".." in self.project_root.parts:
            raise ValueError("project_root must be an absolute, normalized sandbox path")
        if any(type(value) is not int or value <= 0 for value in (self.task_id, self.repository_id)):
            raise ValueError("task and repository IDs must be positive integers")

    @property
    def checkout(self) -> PurePosixPath:
        return self.project_root / "tasks" / str(self.task_id) / str(self.repository_id)

    @property
    def repository(self) -> PurePosixPath:
        return self.project_root / "repos" / f"repo-{self.repository_id}"

    @property
    def branch(self) -> str:
        return f"harness/task-{self.task_id}-repo-{self.repository_id}"

    def unclaimed_command(self) -> str:
        """Before recording a first baseline, reject files or refs without provenance."""
        return f"""set -eu
repo={shlex.quote(self.repository.as_posix())}
checkout={shlex.quote(self.checkout.as_posix())}
[ ! -e "$checkout" ]
[ ! -L "$checkout" ]
if [ -d "$repo/.git" ]; then
  if git -C "$repo" show-ref --verify --quiet refs/heads/{self.branch}; then exit 1; else [ "$?" = 1 ]; fi
fi
"""

    def ensure_command(self, base_commit: str, *, require_existing: bool = False) -> str:
        """Create once, or verify the existing checkout without changing its HEAD."""
        if not _SHA.fullmatch(base_commit):
            raise ValueError("base_commit must be a full Git object ID")
        create = "" if require_existing else r"""
if [ ! -e "$checkout" ]; then
  git -C "$repo" cat-file -e "$base^{commit}"
  registered=$(git -C "$repo" -c core.quotePath=false worktree list --porcelain)
  top=$(git -C "$repo" rev-parse --show-toplevel)
  path="${top%/repos/*}/tasks/${checkout##*/tasks/}"
  if printf '%s\n' "$registered" | grep -Fx -e "branch refs/heads/$branch" -e "worktree $path" >/dev/null; then
    exit 1
  fi
  if git -C "$repo" show-ref --verify --quiet "refs/heads/$branch"; then
    [ "$(git -C "$repo" rev-parse --verify "refs/heads/$branch")" = "$base" ]
    mkdir -p "$(dirname "$checkout")"
    git -C "$repo" worktree add "$checkout" "$branch"
  else
    [ "$?" = 1 ]
    mkdir -p "$(dirname "$checkout")"
    git -C "$repo" worktree add -b "$branch" "$checkout" "$base"
  fi
fi"""
        return f"""set -eu
repo={shlex.quote(self.repository.as_posix())}
checkout={shlex.quote(self.checkout.as_posix())}
branch={shlex.quote(self.branch)}
base={shlex.quote(base_commit)}
[ ! -L "$repo" ]
[ ! -L "$repo/.git" ]
[ -d "$repo/.git" ]
[ ! -L "$(dirname "$repo")" ]
[ ! -L "$checkout" ]
[ ! -L "$(dirname "$checkout")" ]
[ ! -L "$(dirname "$(dirname "$checkout")")" ]
common=$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)
{create}
[ -f "$checkout/.git" ]
[ ! -L "$checkout/.git" ]
[ "$(git -C "$checkout" rev-parse --path-format=absolute --git-common-dir)" = "$common" ]
gitdir=$(git -C "$checkout" rev-parse --absolute-git-dir)
case "$gitdir" in "$common"/worktrees/*) ;; *) exit 1 ;; esac
[ "$(cat "$gitdir/gitdir")" -ef "$checkout/.git" ]
[ "$(git -C "$checkout" rev-parse --show-toplevel)" -ef "$checkout" ]
[ "$(git -C "$checkout" symbolic-ref --quiet HEAD)" = "refs/heads/$branch" ]
git -C "$checkout" merge-base --is-ancestor "$base" HEAD
"""


def repository_base(stdout: str, configured: str) -> tuple[str, str]:
    lines = stdout.splitlines()
    if (len(lines) != 2 or not lines[0] or not _SHA.fullmatch(lines[1])
            or (configured and lines[0] != configured)):
        raise ValueError("仓库返回的基准分支或提交与请求不符。")
    return lines[0], lines[1]


def repository_clone_command(
    repository: PurePosixPath, url: str, *, require_existing: bool = False,
) -> str:
    clone = "" if require_existing else """
if [ ! -e "$repo" ]; then
  mkdir -p "$(dirname "$repo")"
  git -c credential.helper= clone -- "$url" "$repo" >&2
fi"""
    return f"""set -eu
repo={shlex.quote(repository.as_posix())}
url={shlex.quote(url)}
[ ! -L "$repo" ]
[ ! -L "$(dirname "$repo")" ]
{clone}
[ ! -L "$repo/.git" ]
[ -d "$repo/.git" ]
[ "$(git -C "$repo" remote get-url origin)" = "$url" ]
"""


def repository_checkout_command(
    repository: PurePosixPath, url: str, *, primary_branch: str = "", require_existing: bool = False,
) -> str:
    prefix = repository_clone_command(repository, url, require_existing=require_existing)
    return prefix + f"""base={shlex.quote(primary_branch)}
if [ -z "$base" ]; then
  remote=$(git -C "$repo" -c credential.helper= ls-remote --symref origin HEAD)
  base=$(printf '%s\\n' "$remote" | awk '$1 == "ref:" && $3 == "HEAD" && index($2, "refs/heads/") == 1 {{print substr($2, 12)}}')
  [ -n "$base" ]
fi
git check-ref-format --branch "$base" >/dev/null
# A simultaneous PR checkout can update FETCH_HEAD in the same clone.
target="refs/remotes/origin/$base"
git -C "$repo" -c credential.helper= fetch --no-write-fetch-head -- origin "+refs/heads/$base:$target" >&2
printf '%s\n' "$base"
git -C "$repo" rev-parse --verify "$target^{{commit}}"
"""
