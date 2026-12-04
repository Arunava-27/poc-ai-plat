"""What the agent may do in a project without asking, and what it may never do.

Rules that allow are yours alone, kept outside the project. Rules that deny may also be shared in
the project file, because they can only make the agent do less. A deny rule always wins.
These rules guard the agent's tools. They are not a sandbox: a command you approve can do anything.
"""
import fnmatch
import re
import urllib.parse

KINDS = {"allow": ("run", "edit", "web"), "deny": ("run", "edit", "read", "web")}
# anything that lets one command start another, redirect or expand, in sh, bash or cmd.exe
SHELL_SYNTAX = re.compile(r"[;&|<>`$()%^!\r\n]")

# too easy to do damage with to offer "all of these" at the click of a key
NO_FAMILY = {"rm", "rmdir", "del", "erase", "rd", "format", "mkfs", "dd", "mv", "move", "sudo", "su", "doas",
             "chmod", "chown", "kill", "taskkill", "shutdown", "reboot", "powershell", "pwsh", "cmd", "bash",
             "sh", "zsh", "eval", "exec", "env", "xargs", "find", "curl", "wget", "ssh", "scp"}
# programs whose first argument says what they do, so that is part of the family
SUBCOMMANDS = {"git", "npm", "pnpm", "yarn", "pip", "pip3", "docker", "kubectl", "cargo", "go", "dotnet", "gh"}
RUNS_CODE = re.compile(r"(python[\d.]*|py|node|java|ruby|perl|php)$")


def program(token):
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def steps(command):
    """The commands joined by &&, or None if the shell would do anything else with the text."""
    if "\n" in command or "\r" in command:
        return None
    parts = [" ".join(p.split()) for p in command.split("&&")]
    return parts if all(p and not SHELL_SYNTAX.search(p) for p in parts) else None


def family(command):
    """The rule that covers commands like this single one, such as "javac *". None if too broad."""
    tokens = command.split()
    name = program(tokens[0])
    if "=" in tokens[0] or name in NO_FAMILY:
        return None
    head = tokens[:1]
    if name in SUBCOMMANDS:
        if len(tokens) < 2 or tokens[1].startswith("-"):
            return None
        head = tokens[:2]
    elif re.fullmatch(r"python[\d.]*|py", name) and tokens[1:2] == ["-m"] and len(tokens) > 2:
        head = tokens[:3]
    if any(c in part for part in head for c in "*?[]\"'"):
        return None
    return " ".join(head) + " *"


def families(command, typed):
    """The rules that together would cover this command, or [] if only the exact text can be allowed."""
    parts = None if typed else steps(command)
    found = [family(p) for p in parts or []]
    return list(dict.fromkeys(found)) if found and all(found) else []


def runs_any_code(patterns):
    return any(RUNS_CODE.match(program(p.split()[0])) and len(p.split()) == 2 for p in patterns)


def pieces(command):
    """The command and each part of it that a shell would run on its own."""
    parts = re.split(r"[;&|\r\n()`]+", command)
    return [" ".join(p.split()) for p in [command] + parts if p.strip()]


def covers(pattern, command):
    """An allow rule against one command. "javac *" covers plain "javac" as well."""
    pattern = " ".join(pattern.split())
    return fnmatch.fnmatchcase(command, pattern) or (pattern.endswith(" *") and command == pattern[:-2])


def command_matches(pattern, command):
    """A rule without * also covers the same command followed by arguments."""
    pattern = " ".join(pattern.split())
    return fnmatch.fnmatchcase(command, pattern) or ("*" not in pattern and command.startswith(pattern + " "))


def path_matches(pattern, path, ignore_case):
    pattern = pattern.replace("\\", "/")
    if pattern.endswith("/"):
        pattern += "*"
    if ignore_case:
        pattern, path = pattern.lower(), path.lower()
    names = [path] if "/" in pattern else [path, path.rsplit("/", 1)[-1]]
    return any(fnmatch.fnmatchcase(name, pattern) for name in names)


def host_matches(pattern, host):
    pattern, host = pattern.lower().rstrip("."), host.lower().rstrip(".")
    return host == pattern or (pattern.startswith("*.") and host.endswith(pattern[1:]))


def no_grants():
    """What has been allowed until the program ends or a new conversation starts. Never saved."""
    return {"exact": [], "run": [], "edit": [], "web": []}


class Permissions:
    def __init__(self, settings, project, granted=None):
        self.settings, self.project = settings, project
        self.granted = no_grants() if granted is None else granted

    def _own(self, effect, kind):
        return self.settings.rules[effect].get(kind, [])

    def _denials(self, kind):
        shared = self.project.values.get("deny", {})
        return self._own("deny", kind) + shared.get(kind, [])

    def denies_command(self, command):
        """The rule that forbids this command, or None."""
        parts = pieces(command)
        return next((r for r in self._denials("run") if any(command_matches(r, p) for p in parts)), None)

    def denies_path(self, kind, path):
        """kind is "edit" or "read". Anything that may not be read may not be edited either."""
        rules = self._denials(kind) + (self._denials("read") if kind == "edit" else [])
        return next((r for r in rules if path_matches(r, path, True)), None)

    def denies_url(self, url):
        host = urllib.parse.urlsplit(url).hostname or ""
        return next((r for r in self._denials("web") if host_matches(r, host)), None)

    def _allowing(self, kind):
        return self._own("allow", kind) + self.granted[kind]

    def allows_command(self, command, typed):
        if self.settings.is_allowed(command, typed) or [command, typed] in self.granted["exact"]:
            return True
        # a pattern never covers keyboard input, or anything beyond commands joined by &&
        parts = None if typed else steps(command)
        return bool(parts) and all(
            self.settings.is_allowed(part, "") or any(covers(r, part) for r in self._allowing("run"))
            for part in parts)

    def allows_edit(self, path):
        return any(path_matches(r, path, False) for r in self._allowing("edit"))

    def allows_url(self, url):
        parts = urllib.parse.urlsplit(url)
        # a query string could carry your data out, so it is always shown to you
        return not parts.query and any(host_matches(r, parts.hostname or "") for r in self._allowing("web"))

    def entries(self):
        """Every rule as (effect, kind, pattern, where it is kept), in the order shown to the user."""
        found = [("allow", "run", command + (f"   (typed: {typed!r})" if typed else ""), "exact")
                 for command, typed in self.settings.allowed]
        for effect, kinds in KINDS.items():
            found += [(effect, kind, rule, "yours") for kind in kinds for rule in self._own(effect, kind)]
        shared = self.project.values.get("deny", {})
        found += [("deny", kind, rule, "shared") for kind in KINDS["deny"] for rule in shared.get(kind, [])]
        found += [("allow", "run", command + (f"   (typed: {typed!r})" if typed else ""), "session-exact")
                  for command, typed in self.granted["exact"]]
        found += [("allow", kind, rule, "session") for kind in KINDS["allow"] for rule in self.granted[kind]]
        return found

    @staticmethod
    def check(effect, kind, pattern):
        """The pattern as it will be stored. Raises ValueError if it makes no sense."""
        pattern = pattern.strip()
        if kind not in KINDS[effect]:
            raise ValueError(f"{effect} works for: {', '.join(KINDS[effect])}")
        if not pattern:
            raise ValueError("Give a pattern.")
        if effect == "allow" and not pattern.strip("*./ "):
            raise ValueError("That would allow everything. Name what you want to allow.")
        if effect == "allow" and kind == "run" and (pattern.startswith("*") or SHELL_SYNTAX.search(pattern)):
            raise ValueError("A pattern must start with the program, without ; & | or other shell syntax.")
        if kind == "web":
            if "://" in pattern:
                pattern = urllib.parse.urlsplit(pattern).hostname or ""
            if not re.fullmatch(r"(\*\.)?[A-Za-z0-9.-]+", pattern):
                raise ValueError("Give a site such as docs.python.org or *.python.org")
        return pattern

    def add(self, effect, kind, pattern):
        pattern = self.check(effect, kind, pattern)
        rules = self.settings.rules[effect].setdefault(kind, [])
        if pattern not in rules:
            rules.append(pattern)
            self.settings.save()
        return pattern

    def share(self, kind, pattern):
        """Add a deny rule to the project file."""
        pattern = self.check("deny", kind, pattern)
        self.project.load()
        deny = {k: list(v) for k, v in self.project.values.get("deny", {}).items()}
        if "deny" in self.project.data and "deny" not in self.project.values:
            raise ValueError("The deny list in the project file is not valid. Fix it first.")
        if pattern not in deny.setdefault(kind, []):
            deny[kind].append(pattern)
            self.project.write({"deny": deny})
        return pattern

    def remove(self, number):
        """Remove the rule with this number from entries()."""
        entries = self.entries()
        if not 1 <= number <= len(entries):
            raise ValueError("No rule has that number.")
        effect, kind, pattern, where = entries[number - 1]
        if where == "session":
            self.granted[kind].remove(pattern)
            return entries[number - 1]
        if where == "session-exact":
            before = sum(e[3] != "session-exact" for e in entries[:number - 1])
            del self.granted["exact"][number - 1 - before]
            return entries[number - 1]
        if where == "exact":
            del self.settings.allowed[number - 1]
        elif where == "yours":
            self.settings.rules[effect][kind].remove(pattern)
        else:
            deny = {k: [r for r in v if not (k == kind and r == pattern)]
                    for k, v in self.project.values["deny"].items()}
            self.project.write({"deny": {k: v for k, v in deny.items() if v} or None})
            return entries[number - 1]
        self.settings.save()
        return entries[number - 1]

    def clear(self):
        """Remove your own rules. Shared ones stay."""
        self.settings.allowed = []
        self.settings.rules = {"allow": {}, "deny": {}}
        for granted in self.granted.values():
            granted.clear()
        self.settings.save()
