"""Compare the models on the server on a few small coding tasks.

    poc-bench                      every model that can use tools
    poc-bench qwen3.5:9b other:7b  only these

Each task runs in a temporary folder. Edits are accepted automatically and the model's commands are
refused, but the checks RUN THE PYTHON FILES THE MODEL WROTE, with your user's permissions.
"""
import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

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


def passed(task, root, ui):
    if "reply" in task:
        return bool(ui.replies) and task["reply"] in ui.replies[-1]
    try:
        done = subprocess.run([sys.executable, "-B", "-c", task["check"]], cwd=root, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=20)
    except subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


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
        records = client.history[first:]
        return {"passed": passed(task, root, ui), "seconds": time.monotonic() - began,
                "tokens": sum(r.get("reply_tokens", 0) for r in records),
                "error": next((r["error"] for r in records if r.get("error")), "")}


def bench(client, think):
    results = []
    for task in TASKS:
        result = run_task(client, task, think)
        mark = paint(SYM["ok"] if result["passed"] else SYM["no"], "green" if result["passed"] else "red")
        print(f"    {mark} {task['name']:<12} {result['seconds']:6.1f}s  {result['tokens']:>6} tokens"
              f"  {clean(result['error'][:80])}", flush=True)
        results.append(result)
    loaded = get(client.base_url.removesuffix("/v1"), "/api/ps") or {}
    share = next((f"{gpu_share(m)}%" for m in loaded.get("models") or [] if m.get("name") == client.model), "?")
    return {"model": client.model, "passed": sum(r["passed"] for r in results),
            "seconds": sum(r["seconds"] for r in results), "gpu": share}


def main(argv=None):
    p = argparse.ArgumentParser(prog="poc-bench", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("models", nargs="*", help="models to compare (default: all that can use tools)")
    p.add_argument("--model-url", default=os.environ.get("MODEL_URL", "http://127.0.0.1:11434/v1"))
    p.add_argument("--think", choices=("on", "off"), default="on")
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
    rows = []
    try:
        for name in names:
            client.model = name
            print(paint(f"\n  {name}", "bold") + paint("  (loading may add to the first task)", "dim"))
            rows.append(bench(client, args.think))
    except KeyboardInterrupt:
        print("\nStopped.")
    if rows:
        print(paint(f"\n  {'model':<28} passed   time    on GPU   (thinking {args.think})", "bold"))
        for r in sorted(rows, key=lambda r: (-r["passed"], r["seconds"])):
            print(f"  {clean(r['model']):<28} {r['passed']}/{len(TASKS)}    {r['seconds']:6.0f}s   {r['gpu']}")
    return 0
