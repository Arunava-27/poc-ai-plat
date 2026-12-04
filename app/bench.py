"""Compare the models on the server on a few small coding tasks.

    poc-bench                      every model that can use tools
    poc-bench qwen3.5:9b other:7b  only these
    poc-bench --only java          only the tasks with this in their name
    poc-bench --repeat 3           run every task several times; single runs vary a lot

Each task runs in a temporary folder. Edits are accepted automatically and the model's commands are
refused, but the checks RUN THE PYTHON AND JAVA CODE THE MODEL WROTE, with your user's permissions.
The Java tasks need javac and are skipped without it.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import tasklog
from .agent import Session
from .llm import LLMClient, LLMError
from .monitor import get, gpu_share
from .ui import SYM, clean, paint

TASKS = [
    {"name": "fix a bug",
     "files": {"calc.py": "def average(numbers):\n    return sum(numbers) / len(numbers)\n"},
     "prompt": "average() in calc.py crashes on an empty list. Make it return 0 in that case.",
     "check": "from calc import average\nassert average([]) == 0 and average([2, 4]) == 3"},
    {"name": "write code",
     "files": {},
     "prompt": "Create roman.py with a function to_roman(n) that converts an integer from 1 to 3999 "
               "into a Roman numeral string.",
     "check": "from roman import to_roman\n"
              "assert [to_roman(n) for n in (1, 4, 1994, 3999)] == ['I', 'IV', 'MCMXCIV', 'MMMCMXCIX']"},
    {"name": "rename",
     "files": {"shop.py": "def calc(price, count):\n    return price * count\n",
               "main.py": "from shop import calc\n\nTOTAL = calc(3, 4)\n"},
     "prompt": "Rename the function calc to total_price everywhere in this project.",
     "check": "import shop, main\nassert main.TOTAL == 12 and shop.total_price(2, 5) == 10\n"
              "assert not hasattr(shop, 'calc')"},
    {"name": "find a fact",
     "files": {"config/server.ini": "[server]\nhost = 0.0.0.0\nport = 8471\n",
               "README.md": "A small service.\n"},
     "prompt": "Which port does this service listen on? Answer with the number.",
     "reply": "8471"},
    {"name": "java: fix a bug", "needs": "javac",
     "files": {"Stats.java": "public class Stats {\n"
                             "    public static int max(int[] values) {\n"
                             "        int best = 0;\n"
                             "        for (int value : values) {\n"
                             "            if (value > best) {\n"
                             "                best = value;\n"
                             "            }\n"
                             "        }\n"
                             "        return best;\n"
                             "    }\n"
                             "}\n"},
     "prompt": "Stats.max returns the wrong result when all the numbers are negative. Fix it.",
     "java": "assert Stats.max(new int[] {-7, -3, -9}) == -3;\n"
             "assert Stats.max(new int[] {2, 11, 4}) == 11;"},
    {"name": "java: write code", "needs": "javac",
     "files": {},
     "prompt": "Create Palindrome.java with a public class Palindrome and a method "
               "public static boolean isPalindrome(String text) that ignores case, spaces and punctuation.",
     "java": "assert Palindrome.isPalindrome(\"A man, a plan, a canal: Panama\");\n"
             "assert Palindrome.isPalindrome(\"\");\n"
             "assert !Palindrome.isPalindrome(\"hello\");"},
    {"name": "java: rename", "needs": "javac",
     "files": {"Shop.java": "public class Shop {\n"
                            "    public static int calc(int price, int count) {\n"
                            "        return price * count;\n"
                            "    }\n"
                            "}\n",
               "Cart.java": "public class Cart {\n"
                            "    public static int total() {\n"
                            "        return Shop.calc(3, 4);\n"
                            "    }\n"
                            "}\n"},
     "prompt": "Rename the method calc to totalPrice everywhere in this project.",
     "java": "assert Cart.total() == 12 && Shop.totalPrice(2, 5) == 10;\n"
             "for (var method : Shop.class.getDeclaredMethods()) assert !method.getName().equals(\"calc\");"},
    {"name": "java: add a method", "needs": "javac",
     "files": {"src/bank/Account.java": "package bank;\n\n"
                                        "public class Account {\n"
                                        "    private long balance;\n\n"
                                        "    public void deposit(long amount) {\n"
                                        "        balance += amount;\n"
                                        "    }\n\n"
                                        "    public long balance() {\n"
                                        "        return balance;\n"
                                        "    }\n"
                                        "}\n"},
     "prompt": "Add a method public void withdraw(long amount) to the Account class. It must throw "
               "IllegalArgumentException if the amount is more than the balance.",
     "java": "var account = new bank.Account();\n"
             "account.deposit(10);\n"
             "account.withdraw(4);\n"
             "assert account.balance() == 6;\n"
             "try { account.withdraw(7); assert false; } catch (IllegalArgumentException expected) { }\n"
             "assert account.balance() == 6;"},
]


class QuietUI:
    """Accepts edits, refuses commands, and remembers what the model said."""

    def __init__(self):
        self.replies = []

    def approve(self, request):
        return request["type"] == "edit"

    def review_plan(self, steps):
        return True

    def show(self, event):
        if event["kind"] == "assistant":
            self.replies.append(event["text"])

    def thinking(self, label="thinking"):
        pass

    def idle(self):
        pass

    def delta(self, kind, text):
        pass

    def stream_end(self):
        return False


def runs(command, root, timeout):
    try:
        done = subprocess.run(command, cwd=root, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def java_passes(body, root):
    """Compile the project's Java files with a class that holds the checks, outside the project, and run it."""
    with tempfile.TemporaryDirectory() as folder:
        check = Path(folder) / "BenchCheck.java"
        check.write_text("public class BenchCheck {\n    public static void main(String[] args) {\n"
                         f"{body}\n    }}\n}}\n", encoding="utf-8")
        sources = [str(p) for p in sorted(root.rglob("*.java"))]
        return (runs(["javac", "-encoding", "utf-8", "-d", folder, *sources, str(check)], folder, 120)
                and runs(["java", "-ea", "-cp", folder, "BenchCheck"], folder, 30))


def passed(task, root, ui):
    if "reply" in task:
        return bool(ui.replies) and task["reply"] in ui.replies[-1]
    if "java" in task:
        return java_passes(task["java"], root)
    return runs([sys.executable, "-B", "-c", task["check"]], root, 20)


def run_task(client, task, think):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for name, content in task["files"].items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(content, encoding="utf-8")
        ui = QuietUI()
        session = Session(root, client, ui)
        session.think = think
        first, began = len(client.history), time.monotonic()
        session.send(task["prompt"])
        seconds = time.monotonic() - began
        records = client.history[first:]
        logged = session.log.tasks()[0]
        return {"passed": passed(task, root, ui), "seconds": seconds, "requests": len(records),
                "tokens": sum(r.get("reply_tokens", 0) for r in records),
                "measures": tasklog.tally(logged.steps),
                "error": next((r["error"] for r in records if r.get("error")), "")}


def available(only=""):
    """(the tasks to run, the names of those left out for lack of a program)."""
    wanted = [t for t in TASKS if only.lower() in t["name"]]
    able = [t for t in wanted if "needs" not in t or shutil.which(t["needs"])]
    return able, [t["name"] for t in wanted if t not in able]


def bench(client, think, tasks, repeat=1):
    results = []
    for task in tasks:
        for _ in range(repeat):
            result = run_task(client, task, think)
            mark = paint(SYM["ok"] if result["passed"] else SYM["no"], "green" if result["passed"] else "red")
            trouble = ", ".join(f"{k} {result['measures'][k]}" for k in ("invalid", "errors", "repeats")
                                if result["measures"][k])
            print(f"    {mark} {task['name']:<20} {result['seconds']:6.1f}s  {result['tokens']:>6} tokens"
                  f"  {trouble}  {clean(result['error'][:80])}".rstrip(), flush=True)
            results.append(result)
    loaded = get(client.base_url.removesuffix("/v1"), "/api/ps") or {}
    share = next((f"{gpu_share(m)}%" for m in loaded.get("models") or [] if m.get("name") == client.model), "?")
    totals = {key: sum(r["measures"][key] for r in results) for key in tasklog.tally([])}
    return {"model": client.model, "passed": sum(r["passed"] for r in results), "runs": len(results),
            "seconds": sum(r["seconds"] for r in results), "requests": sum(r["requests"] for r in results),
            "gpu": share, **totals}


def table(rows, think):
    """The comparison, best first."""
    lines = [paint(f"  {'model':<22}{'passed':>7}{'time':>7}{'calls':>7}{'invalid':>9}{'errors':>8}"
                   f"{'repeats':>9}{'commands':>10}{'on GPU':>8}", "bold")]
    for r in sorted(rows, key=lambda r: (-r["passed"], r["seconds"])):
        score = f"{r['passed']}/{r['runs']}"
        lines.append(f"  {clean(r['model']):<22}{score:>7}{r['seconds']:>6.0f}s{r['calls']:>7}{r['invalid']:>9}"
                     f"{r['errors']:>8}{r['repeats']:>9}{r['refused']:>10}{r['gpu']:>8}")
    lines.append(paint(f"  thinking {think}. repeats: calls blocked for being sent again unchanged. "
                       "commands: times it\n  asked to run something, which the benchmark refuses.", "dim"))
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(prog="poc-bench", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("models", nargs="*", help="models to compare (default: all that can use tools)")
    p.add_argument("--model-url", default=os.environ.get("MODEL_URL", "http://127.0.0.1:11434/v1"))
    p.add_argument("--think", choices=("on", "off"), default="on")
    p.add_argument("--only", default="", help="only tasks with this in their name, such as java")
    p.add_argument("--repeat", type=int, default=1, help="runs of each task (default 1)")
    args = p.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    if os.name == "nt":
        os.system("")
    client = LLMClient(args.model_url, "", os.environ.get("MODEL_API_KEY", ""))
    try:
        found = client.describe_models()
    except LLMError as e:
        print(paint(str(e), "red"))
        return 1
    names = args.models or [m["name"] for m in found if m["tools"] is not False]
    missing = [n for n in names if n not in [m["name"] for m in found]]
    if missing:
        print(paint("Not on the server: " + ", ".join(missing), "red"))
        return 1
    tasks, skipped = available(args.only)
    if skipped:
        print(paint("Skipped, javac is not on PATH: " + ", ".join(skipped), "yellow"))
    if not tasks or args.repeat < 1:
        print(paint("There is nothing to run.", "red"))
        return 1
    rows = []
    try:
        for name in names:
            client.model = name
            print(paint(f"\n  {name}", "bold") + paint("  (loading may add to the first task)", "dim"))
            rows.append(bench(client, args.think, tasks, args.repeat))
    except KeyboardInterrupt:
        print("\nStopped.")
    if rows:
        print("\n" + table(rows, args.think))
    return 0
