"""Run inside the sandbox via python3 -I. Only the primary checkout may be aligned."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MARKER = Path(".git/harness-analysis.json")


def require(condition):
    if not condition:
        raise ValueError


def git(*args, network=False):
    proc = subprocess.run(
        ["git", "--literal-pathspecs", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True, check=False, env={**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"},
    )
    if proc.returncode:
        if network and proc.stderr.startswith(b"fatal: unable to access ") and any(text in proc.stderr for text in (
            b"Could not resolve host:", b"Failed to connect to ", b"Connection timed out",
            b"returned error: 502", b"returned error: 503", b"returned error: 504",
        )):
            raise ConnectionError
        raise ValueError
    return proc.stdout.decode().rstrip("\n")


def target(configured):
    branch = configured
    if not branch:
        head = git("ls-remote", "--symref", "origin", "HEAD", network=True)
        ref, name = head.splitlines()[0].split("\t")
        require(name == "HEAD" and ref.startswith("ref: refs/heads/"))
        branch = ref[len("ref: refs/heads/"):]
    require(git("check-ref-format", "--branch", branch) == branch)
    ref = f"refs/remotes/origin/{branch}"
    git("fetch", "--no-write-fetch-head", "--no-tags", "--", "origin",
        f"+refs/heads/{branch}:{ref}", network=True)
    return branch, git("rev-parse", "--verify", ref + "^{commit}")


def inspect_files(head, version, previous):
    require(not any((Path(".git") / name).exists() for name in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge",
        "sequencer", "index.lock", "BISECT_LOG",
    )))
    require(all(item.startswith("H ") for item in git("ls-files", "-v", "-z").split("\0") if item))
    status = git("status", "--porcelain=v1", "--no-renames", "--ignore-submodules=none", "-z", "--untracked-files=all")
    if not status:
        return {}, ""
    digest = hashlib.sha256(json.dumps([
        head, git("rev-parse", "--abbrev-ref", "HEAD"), version, previous, status,
        git("ls-files", "--stage", "-z"),
    ], sort_keys=True).encode())
    changes = {}
    for entry in status.split("\0"):
        if not entry:
            continue
        code, name = entry[:2], entry[3:]
        path = Path(name)
        require(name and not name.endswith("/") and name not in changes)
        require(not path.is_absolute() and ".." not in path.parts and path.resolve() == Path.cwd() / path)
        require(not any((parent / ".git").exists() for parent in path.parents if parent != Path(".")))
        if path.exists():
            require(code[0] != "D" and path.is_file() and not path.is_symlink())
            stat = path.stat()
            digest.update(str((stat.st_ino, stat.st_mtime_ns, stat.st_size, stat.st_mode)).encode())
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(65536), b""):
                    digest.update(chunk)
        else:
            require(not path.is_symlink() and "D" in code)
        changes[name] = code
    return changes, digest.hexdigest()


def verify(version):
    require(git("rev-parse", "--abbrev-ref", "HEAD") == "HEAD")
    require(git("rev-parse", "HEAD") == version["sha"])
    require(git("rev-parse", "--verify", "refs/remotes/origin/" + version["branch"]) == version["sha"])
    require(not inspect_files(version["sha"], version, version)[0])


def align(url, configured, action, expected):
    root = Path.cwd()
    require(not (root / ".git").is_symlink() and (root / ".git").is_dir())
    require(Path(git("rev-parse", "--show-toplevel")).samefile(root))
    require(Path(git("rev-parse", "--git-common-dir")).samefile(root / ".git"))
    require(git("remote", "get-url", "--all", "origin") == url)
    require(not MARKER.is_symlink())
    previous = json.loads(MARKER.read_text()) if MARKER.exists() else {}
    identity = {"origin": hashlib.sha256(url.encode()).hexdigest(), "configured": configured}
    if action == "verify":
        require(previous == {**identity, **json.loads(expected)})
        verify(previous)
        return {}
    try:
        branch, sha = target(configured)
    except ConnectionError:
        require(action == "prepare" and previous and all(previous.get(k) == v for k, v in identity.items()))
        verify(previous)
        return {**previous, "offline": True}

    version = {**identity, "branch": branch, "sha": sha}
    head = git("rev-parse", "HEAD")
    require(git("for-each-ref", "--contains", head, "--format=%(refname)", "refs/remotes/origin/"))
    changes, fingerprint = inspect_files(head, version, previous)
    if action == "prepare" and changes:
        return {**version, "changes": changes, "fingerprint": fingerprint}
    if action == "apply":
        require(changes and expected == fingerprint)
        require(git("rev-parse", "--verify", "refs/remotes/origin/" + branch) == sha)
        tracked = [path for path, code in changes.items() if code != "??"]
        if tracked:
            git("restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked)
        for path, code in changes.items():
            if code == "??":
                Path(path).unlink()
    require(not git("status", "--porcelain", "--untracked-files=all"))
    if head != sha or git("rev-parse", "--abbrev-ref", "HEAD") != "HEAD":
        git("checkout", "--no-overwrite-ignore", "--detach", sha)
    verify(version)
    if not changes and all(previous.get(k) == v for k, v in version.items()) and previous.get("revision"):
        return previous
    version["revision"] = os.urandom(16).hex()
    with tempfile.NamedTemporaryFile("w", dir=".git", delete=False) as temp:
        json.dump(version, temp)
    os.replace(temp.name, MARKER)
    return version


def main(directory, url, configured, action, expected):
    root = Path(directory)
    require(root.resolve() == root.absolute())
    os.chdir(root)
    if os.name == "posix":
        import fcntl

        # Cooperating readers and rebuilds share this lock. Never hold it over notification.
        fcntl.flock(os.open(".", os.O_RDONLY), fcntl.LOCK_EX)
    return align(url, configured, action, expected)


if __name__ == "__main__":
    try:
        print(json.dumps(main(*sys.argv[1:])))
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        sys.exit(1)
