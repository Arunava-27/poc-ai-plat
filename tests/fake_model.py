"""A scripted stand-in for the model server, to try the app without a GPU.

    python3 -m tests.fake_model          # serves http://127.0.0.1:11435/v1
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def call(name, **args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c_" + name, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


SCRIPT = [
    call("list_files"),
    call("write_file", path="hello.py", content='print("hello from the agent")\n'),
    call("run_command", command=("python" if os.name == "nt" else "python3") + " hello.py"),
    {"role": "assistant", "content": "I created hello.py and ran it."},
]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send({"data": [{"id": "fake"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        # The step is the number of assistant replies since the last user message.
        step = 0
        for message in request["messages"]:
            step = 0 if message["role"] == "user" else step + (message["role"] == "assistant")
        self.send({"choices": [{"message": SCRIPT[min(step, len(SCRIPT) - 1)]}]})


if __name__ == "__main__":
    print("Fake model on http://127.0.0.1:11435/v1", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 11435), Handler).serve_forever()
