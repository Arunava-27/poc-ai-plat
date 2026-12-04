"""Live view of the model machine (Linux with systemd). Run it next to Ollama.

    ./poc-monitor            refreshes every 2 seconds, Ctrl+C to quit
    ./poc-monitor --once     print one snapshot
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.request

from .ui import clean, paint

REQUEST = re.compile(r"\[GIN\] (\S+) - (\S+) \| (\d{3}) \|\s*([^|]+?)\s*\|\s*[^|]+\|\s*(\w+)\s+\"([^\"]+)\"")
PROBLEM = re.compile(r"level=(WARN|ERROR)|panic:|out of memory", re.I)
CHAT_PATHS = ("/v1/chat/completions", "/api/chat", "/api/generate")


def run(*command):
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def get(url, path, timeout=3):
    try:
        with urllib.request.urlopen(url + path, timeout=timeout) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def gpu_share(model):
    """Percentage of a loaded model that sits in video memory."""
    return round(100 * model.get("size_vram", 0) / max(model.get("size", 1), 1))


def parse_log(text):
    """Split Ollama's journal into (chat requests, problem lines)."""
    requests, problems = [], []
    for line in text.splitlines():
        match = REQUEST.search(line)
        if match:
            _, clock, status, took, _, path = match.groups()
            if path in CHAT_PATHS:
                requests.append({"time": clock, "status": int(status), "took": took, "path": path})
        elif PROBLEM.search(line):
            problems.append(line.split("]: ", 1)[-1])
    return requests, problems


def snapshot(url, minutes):
    out = [paint("poc-monitor", "bold") + paint("  " + time.strftime("%H:%M:%S"), "dim"), ""]

    def row(label, text, style=None):
        out.append(f"  {label:<10}" + (paint(text, style) if style else clean(text)))

    version = get(url, "/api/version")
    if version:
        row("Ollama", f"up, version {version.get('version')}", "green")
    else:
        row("Ollama", f"NOT RESPONDING at {url}  (try: sudo systemctl restart ollama)", "red")

    models = (get(url, "/api/ps") or {}).get("models") or []
    for m in models:
        share = gpu_share(m)
        row("Model", f"{m.get('name')} loaded, {share}% on GPU, context {m.get('context_length', '?')}",
            "yellow" if share < 70 else None)
    if not models:
        row("Model", "not loaded (loads on the next request)", "dim")

    gpu = run("nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
              "--format=csv,noheader,nounits").strip().split("\n")[0]
    if gpu.count(",") == 3:
        busy, used, total, temp = (v.strip() for v in gpu.split(","))
        row("GPU", f"{busy}% busy, {used}/{total} MiB, {temp} C")

    peers = [line.split()[-1] for line in run("ss", "-Htn", "state", "established", "( sport = :22 )").splitlines()]
    row("SSH", ", ".join(peers) if peers else "no connections, so no tunnel from another machine",
        None if peers else "yellow")

    log = run("journalctl", "-u", "ollama", "--since", f"-{minutes}min", "--no-pager", "-o", "short")
    requests, problems = parse_log(log)
    failed = sum(r["status"] >= 400 for r in requests)
    out += ["", paint(f"Requests in the last {minutes} min: {len(requests)}, failed: {failed}", "bold")]
    for r in requests[-10:]:
        style = "red" if r["status"] >= 400 else "green"
        out.append(f"  {r['time']}  " + paint(str(r["status"]), style) + f"  {r['took']:>10}  {r['path']}")
    if not requests:
        out.append(paint("  none finished yet (a request is logged when it completes)", "dim"))

    out += ["", paint("Warnings and errors", "bold")]
    width = shutil.get_terminal_size().columns - 4
    out += [paint("  " + line[:width], "yellow") for line in problems[-6:]] or [paint("  none", "dim")]
    if not log:
        out.append(paint("  Cannot read the Ollama log. Add yourself to the 'adm' group.", "red"))
    return "\n".join(out)


def main(argv=None):
    p = argparse.ArgumentParser(prog="poc-monitor", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:11434", help="Ollama address")
    p.add_argument("--minutes", type=int, default=30, help="how far back to read the log")
    p.add_argument("--once", action="store_true")
    args = p.parse_args(argv)
    try:
        while True:
            text = snapshot(args.url, args.minutes)
            if args.once:
                print(text)
                return
            sys.stdout.write("\033[H\033[2J" + text + "\n\n" + paint("Ctrl+C to quit", "dim") + "\n")
            sys.stdout.flush()
            time.sleep(2)
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
