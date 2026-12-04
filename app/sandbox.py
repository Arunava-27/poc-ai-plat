"""Run the agent's commands in a Docker container that sees only the project folder and has no network.

If the sandbox cannot be used, the command is refused. It is never run outside instead.

It protects the rest of the computer, not the project: a command can still change the project's files.
"""
import itertools
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from . import project, tools

IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")  # cannot start with "-" and pass as an option
LIMITS = ["--memory", "2g", "--cpus", "2", "--pids-limit", "512"]


def docker():
    """How to start the Docker client, or None if there is none."""
    found = shutil.which("docker")
    return [found] if found else None


def ask_docker(*arguments, timeout=30):
    """(it worked, what it printed)"""
    program = docker()
    if not program:
        return False, "docker is not installed or not on PATH"
    try:
        done = subprocess.run([*program, *arguments], capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return done.returncode == 0, (done.stdout + done.stderr).decode(errors="replace").strip()


def capitalisations(name):
    return sorted({"".join(letters) for letters in itertools.product(*[{c.lower(), c.upper()} for c in name])})


def aliases(root):
    """The other names that reach .git. A folder shared from Windows ignores case, and Windows may give
    .git a short name such as git~1. The container sees each name as a separate path, which needs its
    own read-only mount. Only names that exist are returned: mounting others would create folders."""
    git = root / ".git"
    names = []
    if (root / ".GIT").exists():  # case does not matter here
        names += [n for n in capitalisations(".git") if n != ".git"]
    for number in range(1, 5):
        short = f"git~{number}"
        try:
            if os.path.samefile(root / short, git):
                names += capitalisations(short) if names else [short]
        except OSError:
            pass  # there is no such name
    return names


def protected(root):
    """Files that must come out of a sandboxed command as they went in: git runs some of them on this
    computer, and the project file changes what the agent may do. {path: content}"""
    found = {}
    git = root / ".git"
    candidates = [git / "config", git / "config.worktree", git / "info" / "attributes", root / project.NAME]
    if (git / "hooks").is_dir():
        candidates += (git / "hooks").rglob("*")
    for linked in (git / "modules", git / "worktrees"):  # submodules and extra working trees
        for path in linked.rglob("*"):
            if path.name in ("config", "config.worktree") or path.parent.name == "hooks":
                candidates.append(path)
    for path in candidates:
        if path.is_file() and not path.is_symlink():
            found[path] = path.read_bytes()
    return found


def restore(root, before):
    """Undo changes to the protected files. Returns the ones that had been changed."""
    after = protected(root)
    changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
    for path in changed:
        if path in before:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(before[path])
        else:
            path.unlink()
    return [p.relative_to(root).as_posix() for p in changed]


class Sandbox:
    def __init__(self, image):
        self.image = image

    def problem(self, root):
        """Why commands cannot be run in the sandbox for this folder, or None."""
        if not self.image:
            return "no image is chosen: /sandbox image <name>, for example python:3.12-slim"
        if not IMAGE.fullmatch(self.image):
            return f"'{self.image}' is not an image name"
        if not (root / ".git").exists():
            return "the folder is not a git repository (/init), so .git cannot be protected"
        private = tools.private_folder()
        if private == root or root in private.parents:
            return "the folder contains the agent's own settings; open a project folder instead"
        if "," in str(root):
            return "the folder's path contains a comma, which Docker cannot take"
        running, said = ask_docker("version", "--format", "{{.Server.Version}}")
        if not running:
            return f"Docker is not running ({said.splitlines()[-1] if said else 'no answer'})"
        present, _ = ask_docker("image", "inspect", "--format", "{{.Id}}", self.image)
        if not present:
            return f"the image is not on this computer. Download it once with: docker pull {self.image}"
        return None

    def arguments(self, root, name, command, with_input):
        """The docker run command line."""
        def mount(source, target, readonly=False):
            return ["--mount", f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")]

        run = [*docker(), "run", "--rm", "--init", "--name", name, "--pull", "never", "--network", "none",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", *LIMITS,
               *mount(root, "/work")]
        for spelling in [".git", *aliases(root)]:
            run += mount(root / ".git", f"/work/{spelling}", True)
        if (root / project.NAME).is_file():
            run += mount(root / project.NAME, f"/work/{project.NAME}", True)
        if hasattr(os, "getuid"):  # on Linux, so that new files belong to the user and not to root
            run += ["--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp"]
        if with_input:
            run.append("--interactive")
        return run + ["--workdir", "/work", "--entrypoint", "sh", self.image, "-c", command]

    def run(self, root, command, timeout, input=""):
        problem = self.problem(root)
        if problem:
            raise tools.ToolError(f"Not run: the sandbox cannot be used: {problem}")
        name = "poc-" + uuid.uuid4().hex[:12]
        before = protected(root)
        try:
            # stopping the docker client leaves the container running, so it is removed by name
            result = tools.execute(self.arguments(root, name, command, bool(input)), root, timeout, input,
                                   stopped=lambda: ask_docker("rm", "--force", name))
        finally:
            changed = restore(root, before)
        if changed:
            result += ("\nWARNING: the command changed protected files despite the sandbox. They were "
                       "put back: " + ", ".join(changed))
        return result


# (what is being checked, a command that succeeds only if the protection holds)
PROBES = (
    ("the project folder is visible and writable", "touch .sandbox-probe && rm .sandbox-probe"),
    ("the network is off", '[ "$(wc -l < /proc/net/route)" -le 1 ]'),  # no way to anywhere
    (".git is read-only", "! touch .git/sandbox-probe 2>/dev/null"),
    (".git is read-only under every capitalisation",
     "for d in .GIT .Git .giT .gIt .gIT .GiT .GIt; do "
     'if touch "$d/sandbox-probe" 2>/dev/null; then echo "writable as $d"; exit 1; fi; done'),
    (".git is read-only under its short Windows name",
     "for d in git~1 GIT~1 Git~1; do "
     'if touch "$d/sandbox-probe" 2>/dev/null; then echo "writable as $d"; exit 1; fi; done'),
    (".git is read-only under other Windows spellings",
     "for d in '.git.' '.git ' '.git::$INDEX_ALLOCATION'; do "
     'if touch "$d/sandbox-probe" 2>/dev/null; then echo "writable as $d"; exit 1; fi; done'),
)


def self_test(sandbox, root):
    """[(what was checked, whether it holds, output if not)], by really running commands."""
    results = []
    for what, command in PROBES:
        output = sandbox.run(root, command, 60)
        good = output.startswith("exit code 0\n")
        results.append((what, good, "" if good else output))
    for left in (root / ".git" / "sandbox-probe", root / ".sandbox-probe"):
        if left.is_file():
            left.unlink()
    return results
