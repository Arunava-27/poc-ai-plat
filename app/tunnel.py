"""Open the SSH tunnel to the model machine and show whether it works. Runs on the app machine.

    poc-tunnel USER@MODEL_MACHINE_IP    connect (the address is remembered)
    poc-tunnel                          connect to the remembered address
    poc-tunnel --status                 check once whether the model server answers
"""
import argparse
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from .monitor import get, gpu_share
from .ui import COLOR, SYM, box, paint, style, width

CONFIG = Path.home() / ".poc-agent" / "tunnel.json"
CHECK_EVERY = 10  # seconds between health checks
RETRY_LIMIT = 30  # longest wait between reconnect attempts


def ssh_command(target, port, remote_port):
    return ["ssh", "-N", "-L", f"127.0.0.1:{port}:127.0.0.1:{remote_port}",
            "-o", "ExitOnForwardFailure=yes",  # fail loudly if the tunnel cannot be set up
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",  # notice a dead link
            target]


def valid_target(target):
    # a leading "-" would be read by ssh as an option
    return bool(target) and not target.startswith("-") and not any(c.isspace() for c in target)


def saved_target():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))["target"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def save_target(target):
    try:
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps({"target": target}), encoding="utf-8")
    except OSError:
        pass  # only a convenience


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def probe(port, model, timeout=5):
    """Ask the model server how it is. None if it does not answer."""
    url = f"http://127.0.0.1:{port}"

    def ask_server(path):
        try:
            return get(url, path, timeout)
        except http.client.HTTPException:
            return None

    began = time.monotonic()
    version = ask_server("/api/version")
    if not isinstance(version, dict) or "version" not in version:
        return None
    delay = round(1000 * (time.monotonic() - began))
    installed = [m.get("name") for m in (ask_server("/api/tags") or {}).get("models") or []]
    loaded = (ask_server("/api/ps") or {}).get("models") or []
    state = ", ".join(f"{m.get('name')} loaded, {gpu_share(m)}% on GPU" for m in loaded)
    return {"version": version["version"], "ms": delay, "installed": model in installed,
            "loaded": state or "no model loaded"}


def line(good, text):
    print(paint(f"  {SYM['ok'] if good else SYM['no']} {text}", "green" if good else "red"))


def unaffected_by_ctrl_c():
    """Popen settings that keep Ctrl+C, used to stop the agent, from closing its tunnel. The child
    stays on the same terminal, so ssh can still ask for a password."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"preexec_fn": lambda: signal.signal(signal.SIGINT, signal.SIG_IGN)}


class Link:
    """A tunnel that another program opens for itself and closes when it ends."""

    def __init__(self, target, port, remote_port=11434):
        self.target, self.port, self.remote_port = target, port, remote_port
        self.proc = None

    def open(self):
        """Log in and wait until the port is forwarded. False if ssh gave up."""
        self.close()
        try:
            # ssh gets no standard input, so it cannot take keys meant for the agent. It asks for
            # passwords on the terminal itself.
            self.proc = subprocess.Popen(ssh_command(self.target, self.port, self.remote_port),
                                         stdin=subprocess.DEVNULL, **unaffected_by_ctrl_c())
        except FileNotFoundError:
            line(False, "ssh was not found. It comes with Git for Windows and with Windows itself.")
            return False
        try:
            while self.alive() and not port_open(self.port):
                time.sleep(0.3)
        except KeyboardInterrupt:
            self.close()
            raise
        return self.alive()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def close(self):
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None


def report(health, port, model, via):
    print()
    print(box([(f"{SYM['ok']} Connected successfully", "green"),
               (f"tunnel   localhost:{port}  ->  {via}", None),
               (f"server   Ollama {health['version']}, answered in {health['ms']} ms", None),
               (f"model    {model} " + ("is installed" if health["installed"] else "is NOT installed"),
                None if health["installed"] else "red"),
               (f"state    {health['loaded']}", "dim")], "green"))
    if not health["installed"]:
        print(paint(f"  On the model machine run: ollama pull {model}", "yellow"))


class Status:
    """Timestamped events, with one line underneath that keeps updating."""

    def __init__(self):
        self.live = sys.stdout.isatty() and COLOR

    def update(self, good, text):
        if self.live:
            shown = f"{SYM['dot']} {text}  (Ctrl+C to disconnect)"[:width() - 1]
            sys.stdout.write("\r\033[2K" + style(shown, "green" if good else "red"))
            sys.stdout.flush()

    def event(self, color, text):
        self.clear()
        print(paint(time.strftime("%H:%M:%S  "), "dim") + paint(text, color), flush=True)

    def clear(self):
        if self.live:
            sys.stdout.write("\r\033[2K")
            sys.stdout.flush()


def elapsed(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02}m" if hours else f"{minutes}m {seconds:02}s"


def watch(proc, port, model, health, status):
    """Report changes until ssh exits. Returns how long the connection lasted."""
    began = checked = time.monotonic()
    state, misses = health["loaded"] if health else None, 0 if health else 2
    while proc.poll() is None:
        if time.monotonic() - checked >= CHECK_EVERY:
            found = probe(port, model)
            checked = time.monotonic()
            if proc.poll() is not None:
                break
            if found:
                if misses >= 2:
                    status.event("green", f"{SYM['ok']} the model server is answering again")
                if found["loaded"] != state:
                    status.event("dim", found["loaded"])
                health, state, misses = found, found["loaded"], 0
            else:
                misses += 1
                if misses == 2:  # one slow answer is not worth an alarm
                    status.event("red", f"{SYM['no']} connected, but the model server stopped answering."
                                        " On the model machine: ./poc-monitor")
        up = f"connected {elapsed(time.monotonic() - began)}"
        if misses < 2:
            status.update(True, f"{up}  {health['ms']} ms  {health['loaded']}")
        else:
            status.update(False, f"{up}  model server not answering")
        time.sleep(1)
    return time.monotonic() - began


def stop(proc):
    if proc and proc.poll() is None:
        try:
            proc.wait(timeout=1)  # Ctrl+C usually reaches ssh too; let it tidy the terminal
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait()


def keep_connected(target, args):
    status, connected, delay, proc = Status(), False, 2, None
    try:
        while True:
            print(paint(f"Connecting to {target} ...  (type your password if ssh asks)", "bold"), flush=True)
            try:
                proc = subprocess.Popen(ssh_command(target, args.port, args.remote_port))
            except FileNotFoundError:
                line(False, "ssh was not found. It comes with Git for Windows and with Windows itself.")
                return 1
            while proc.poll() is None and not port_open(args.port):
                time.sleep(0.5)
            if proc.poll() is None:  # ssh listens only once it has logged in
                health = probe(args.port, args.model)
                if proc.poll() is None:
                    connected, delay = True, 2
                    save_target(target)
                    if health:
                        report(health, args.port, args.model, target)
                    else:
                        print()
                        line(True, "SSH connected")
                        line(False, "but the model server does not answer. On the model machine:"
                                    " sudo systemctl restart ollama")
                    print()
                    lasted = watch(proc, args.port, args.model, health, status)
                    status.event("red", f"{SYM['no']} Connection lost after {elapsed(lasted)}")
            if not connected:
                print()
                line(False, f"Could not connect (ssh exit code {proc.returncode}). The reason is above.")
                print(paint("  Check that the model machine is on, the user and address are right,\n"
                            f"  and that this works: ssh {target}", "yellow"))
                return 1
            print(paint(f"Reconnecting in {delay}s  (Ctrl+C to quit)", "yellow"), flush=True)
            time.sleep(delay)
            delay = min(delay * 2, RETRY_LIMIT)
    except KeyboardInterrupt:
        status.clear()
        print("\nTunnel closed.")
        return 0
    finally:
        stop(proc)


def main(argv=None):
    p = argparse.ArgumentParser(prog="poc-tunnel", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", nargs="?", help="user@address of the model machine")
    p.add_argument("--status", action="store_true", help="check the model server once and quit")
    p.add_argument("--port", type=int, default=11434, help="port on this machine")
    p.add_argument("--remote-port", type=int, default=11434, help="Ollama port on the model machine")
    p.add_argument("--model", default=os.environ.get("MODEL_NAME", "qwen3.5:9b"))
    args = p.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    if os.name == "nt":
        os.system("")  # turns on colour codes in the Windows console

    if args.status or port_open(args.port):
        health = probe(args.port, args.model)
        if health:
            report(health, args.port, args.model, "model server")
            if not args.status:
                print(paint(f"  Port {args.port} already answers, so nothing new was opened. Another tunnel"
                            "\n  is probably running (or Ollama is installed on this machine).", "yellow"))
            return 0
        if args.status:
            line(False, f"Not connected: no model server answers on localhost:{args.port}. Run poc-tunnel.")
        else:
            line(False, f"Port {args.port} is taken by something that is not answering. Close the old"
                        " tunnel, or use --port.")
        return 1

    target = args.target or saved_target()
    if not target:
        try:
            target = input("Model machine (user@address): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
    if not valid_target(target):
        line(False, "Give the model machine as user@address, for example: poc-tunnel me@192.168.1.10")
        return 1
    return keep_connected(target, args)
