"""Build a Git worktree command for one plan/repository pair in a session sandbox."""

import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


@dataclass(frozen=True)
class PlanWorktree:
    project_root: PurePosixPath
    plan_id: int
    repository_id: int

    def __post_init__(self) -> None:
        if not self.project_root.is_absolute() or ".." in self.project_root.parts:
            raise ValueError("project_root must be an absolute, normalized sandbox path")
        if any(type(value) is not int or value <= 0 for value in (self.plan_id, self.repository_id)):
            raise ValueError("plan and repository IDs must be positive integers")

    @property
    def checkout(self) -> PurePosixPath:
        return self.project_root / "plans" / f"plan-{self.plan_id}" / f"repo-{self.repository_id}"

    @property
    def repository(self) -> PurePosixPath:
        return self.project_root / "repos" / f"repo-{self.repository_id}"

    @property
    def branch(self) -> str:
        return f"harness/plan-{self.plan_id}-repo-{self.repository_id}"

    def ensure_command(self, base_commit: str, *, require_existing: bool = False) -> str:
        """Create once, or verify the existing checkout without changing its HEAD."""
        if not _SHA.fullmatch(base_commit):
            raise ValueError("base_commit must be a full Git object ID")
        required = '[ -f "$checkout/.git" ]' if require_existing else ""
        return f"""set -eu
repo={shlex.quote(self.repository.as_posix())}
checkout={shlex.quote(self.checkout.as_posix())}
branch={shlex.quote(self.branch)}
base={shlex.quote(base_commit)}
{required}
common=$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)
if [ -e "$checkout" ] || [ -L "$checkout" ]; then
  [ ! -L "$checkout" ] && [ -f "$checkout/.git" ]
  [ "$(git -C "$checkout" rev-parse --path-format=absolute --git-common-dir)" = "$common" ]
  [ "$(git -C "$checkout" symbolic-ref --quiet HEAD)" = "refs/heads/$branch" ]
  git -C "$checkout" merge-base --is-ancestor "$base" HEAD
else
  git -C "$repo" cat-file -e "$base^{{commit}}"
  mkdir -p "$(dirname "$checkout")"
  git -C "$repo" worktree add -b "$branch" "$checkout" "$base"
fi
"""


def repository_command(worktree: PlanWorktree, url: str, *, primary_branch: str = "") -> str:
    """Initialize the base clone, verify origin, and report the current target head."""
    return repository_checkout_command(worktree.repository, url, primary_branch=primary_branch)


def repository_checkout_command(repository: PurePosixPath, url: str, *, primary_branch: str = "") -> str:
    return f"""set -eu
repo={shlex.quote(repository.as_posix())}
url={shlex.quote(url)}
base={shlex.quote(primary_branch)}
if [ ! -e "$repo" ]; then
  mkdir -p "$(dirname "$repo")"
  git -c credential.helper= clone -- "$url" "$repo" >&2
fi
[ ! -L "$repo" ] && [ -d "$repo/.git" ]
[ "$(git -C "$repo" remote get-url origin)" = "$url" ]
if [ -z "$base" ]; then
  base=$(git -C "$repo" symbolic-ref refs/remotes/origin/HEAD)
  base=${{base#refs/remotes/origin/}}
fi
git check-ref-format --branch "$base" >/dev/null
git -C "$repo" -c credential.helper= fetch -- origin "refs/heads/$base" >&2
printf '%s\n' "$base"
git -C "$repo" rev-parse FETCH_HEAD
"""
