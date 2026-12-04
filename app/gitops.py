"""Thin wrappers around the git CLI, scoped to the opened folder."""
import subprocess

from .tools import clip


class GitError(Exception):
    pass


def git(root, *args, ok=(0,)):
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.quotepath=false", *args],
        cwd=root, capture_output=True, timeout=60,
    )
    if proc.returncode not in ok:
        raise GitError((proc.stderr or proc.stdout).decode(errors="replace").strip())
    return proc.stdout.decode(errors="replace")


def is_repo(root):
    try:
        return git(root, "rev-parse", "--is-inside-work-tree").strip() == "true"
    except GitError:
        return False


def init(root):
    git(root, "init")


def changes(root):
    """Changed and untracked files under root, as [{status, path}] with root-relative paths."""
    prefix = git(root, "rev-parse", "--show-prefix").strip()
    raw = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--", ".")
    result = []
    for entry in filter(None, raw.split("\0")):
        result.append({"status": entry[:2].strip(), "path": entry[3:].removeprefix(prefix)})
    return result


def diff(root, path, status):
    flags = ["--no-ext-diff", "--no-textconv", "--no-color"]
    if status == "??":
        out = git(root, "diff", "--no-index", *flags, "--", "/dev/null", path, ok=(0, 1))
    elif git(root, "rev-parse", "--verify", "-q", "HEAD", ok=(0, 1)).strip():
        out = git(root, "diff", *flags, "HEAD", "--", path)
    else:
        out = git(root, "diff", *flags, "--cached", "--", path)
    return clip(out, 60_000)


def commit(root, message, paths):
    if not message.strip():
        raise GitError("Commit message is empty.")
    if not paths:
        raise GitError("Select at least one file.")
    literal = [":(literal)" + p for p in paths]
    git(root, "add", "-A", "--", *literal)
    git(root, "commit", "-m", message, "--", *literal)


def current_branch(root):
    return git(root, "branch", "--show-current").strip()


def branches(root):
    return git(root, "branch", "--format=%(refname:short)").split()


def switch(root, name):
    """Switch to a branch, creating it if needed. Returns True if it was created."""
    if name.startswith("-"):
        raise GitError("Not a valid branch name.")
    git(root, "check-ref-format", "--branch", name)
    new = name not in branches(root)
    git(root, "switch", *(["-c"] if new else []), name)
    return new


def merge(root, name):
    """Merge a local branch into the current one. A conflicting merge is undone."""
    if name not in branches(root):
        raise GitError(f"No such branch: {name}")
    try:
        git(root, "merge", "--no-edit", name)
    except GitError as e:
        git(root, "merge", "--abort", ok=(0, 128))
        raise GitError(f"The merge failed and was undone: {e}") from e


def log(root, limit=20):
    out = git(root, "log", f"-{limit}", "--pretty=format:%h%x1f%s%x1f%cr", "--", ".", ok=(0, 128))
    return [dict(zip(("hash", "subject", "when"), line.split("\x1f"))) for line in out.splitlines() if line]
