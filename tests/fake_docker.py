"""A stand-in for the Docker client, so that the sandbox's logic can be tested without Docker.
It records what it was asked and runs "container" commands directly, so it isolates NOTHING.
"""
import json
import os
import subprocess
import sys


def main(args):
    log = os.environ["FAKE_DOCKER_LOG"]
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(args) + "\n")
    state = os.environ.get("FAKE_DOCKER", "")
    if args[0] == "version":
        if state == "stopped":
            print("failed to connect to the docker API")
            return 1
        print("29.0.0")
    elif args[0] == "image":
        return 1 if state == "no image" else 0
    elif args[0] == "run":
        mount = args[args.index("--mount") + 1]
        folder = mount.split("source=", 1)[1].split(",target=", 1)[0]
        command = args[-1]
        if command.startswith("python:"):  # run by this Python, so that tests need no shell
            return subprocess.run([sys.executable, "-c", command[7:]], cwd=folder).returncode
        print("ran in the sandbox")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
