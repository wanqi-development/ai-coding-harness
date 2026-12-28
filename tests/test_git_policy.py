"""Git command policy: allow, interrupt approval, and hard denial."""

from __future__ import annotations

import pytest

from ai_coding_harness.safety.git_policy import evaluate_git_command

ROOT = "/ai_coding/project/repo"


def level(command: str) -> str:
    return evaluate_git_command(command, repo_root=ROOT, task_branch="feature/x").level


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git log --oneline -5",
        "git fetch origin",
        "git add src/app.py",
        "git commit -m change",
        "git push origin feature/x",
        "git clean -n",
    ],
)
def test_normal_development_commands_are_allowed(command: str) -> None:
    assert level(command) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard",
        "git reset --keep HEAD~1",
        "git reset --ha HEAD",
        "git clean --fo",
        "git clean -fd",
        "git clean -fdx",
        "git checkout -- src/app.py",
        "git checkout .",
        "git restore src/app.py",
        "git stash clear",
        "git commit --amend",
        "git push --force-with-lease origin feature/x",
    ],
)
def test_destructive_but_legitimate_commands_require_approval(
    command: str,
) -> None:
    assert level(command) == "approval"


@pytest.mark.parametrize(
    "command",
    [
        "git push --force origin feature/x",
        "git push -f origin feature/x",
        "git branch -d merged",
        "git checkout feature/x",
        "git checkout -f feature/x",
        "git branch -D old",
        "git tag -d v1",
        "git rebase -i HEAD~3",
        "git push origin --delete feature/x",
        "git push --mirror",
        "git push --force origin main",
        "git push origin --delete main",
        "git filter-branch --all",
        "git filter-repo --force",
        "git update-ref -d refs/heads/x",
        "git reflog expire --expire=now --all",
        "git gc --prune=now",
        "git commit --no-verify -m x",
        "git -C /tmp/other status",
    ],
)
def test_unrecoverable_or_external_commands_are_denied(command: str) -> None:
    assert level(command) == "deny"


def test_global_git_options_do_not_bypass_force_push_policy() -> None:
    decision = evaluate_git_command(
        "git -C repo -c core.quotePath=false push --force origin feature/x",
        repo_root=ROOT,
    )

    assert decision.level == "deny"
    assert decision.risk == "force_push"


def test_nested_shell_payload_is_checked() -> None:
    decision = evaluate_git_command(
        'bash -c "git reset --hard"',
        repo_root=ROOT,
    )

    assert decision.level == "approval"
    assert decision.action == "reset"


def test_cd_outside_repository_blocks_following_git_command() -> None:
    decision = evaluate_git_command(
        "cd /tmp/other && git reset --hard",
        repo_root=ROOT,
    )

    assert decision.level == "deny"
    assert decision.risk == "external_repository"


@pytest.mark.parametrize("command", [
    "cd - && git add .", "cd && git add .", "pushd /tmp && git add .",
    "env -C/tmp git commit -m test", "HOME=/tmp git push origin feature/x",
    "git commit --no-ver -m msg", "git switch 'bad", "echo x > .g'it'/HEAD",
    "git branch x", "git branch -m other", "git branch -u origin/x", "git branch -c copy",
    "git switch --detach", "git checkout HEAD", "git checkout --orphan new", "git checkout x --",
    "git remote set-url origin other", "git remote add upstream url", "git config remote.origin.url x",
    "git worktree prune", "git worktree add x", "git symbolic-ref HEAD refs/heads/x",
    "git pull", "git rebase --continue", "git fetch origin +main:refs/heads/feature/x",
    "git fetch --update-head-ok origin", "git push", "git push origin HEAD", "git push origin HEAD:other",
    "git push other feature/x", "git push origin :feature/x", "git push origin +HEAD:feature/x",
    "git push origin feature/x other", "git push -uf origin feature/x", "git push -u origin feature/x",
    "git push --tags origin feature/x", "git push --force-with-lease origin other",
    "git push origin other:feature/x", "git push origin HEAD:refs/tags/feature/x",
    "env GIT_DIR=/tmp git status", "export GIT_WORK_TREE=/tmp; git add .",
    "git -C ../other add .", "git -c alias.x=switch x y", "git -Csub commit",
    "git --config-env=remote.origin.url=URL push origin feature/x", "echo bad > .git/HEAD",
    "git reset --hard && git push --force-with-lease origin feature/x",
    "git reset --hard && git switch x", "sh -c 'git log; git branch -D old'",
    "git status && bash -lc 'git checkout main'", "git add $(git switch x)",
])
def test_system_owns_branches(command):
    assert level(command) == "deny"


@pytest.mark.parametrize("command", [
    "git branch --contains HEAD", "git branch --list", "git branch --show-current", "git worktree list", "git remote -v",
    "git config --get remote.origin.url", "git symbolic-ref HEAD", "git fetch origin main",
    "git merge topic", "git revert HEAD", "git cherry-pick --continue",
    "git push origin HEAD:refs/heads/feature/x", "git push origin HEAD:feature/x",
])
def test_task_operations(command):
    assert level(command) == "allow"


def test_push_requires_bound_branch():
    assert evaluate_git_command("git push origin feature/x", repo_root=ROOT).level == "deny"
