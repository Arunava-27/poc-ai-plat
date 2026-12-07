"""A scripted stand-in for the model server, to try the app without a GPU.

    python3 -m tests.fake_model          # serves http://127.0.0.1:11435/v1
"""
import json
import os
import time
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
        message = SCRIPT[min(step, len(SCRIPT) - 1)]
        time.sleep(float(os.environ.get("FAKE_MODEL_DELAY", "0")))  # to have time to type while it works
        if request.get("stream"):
            self.stream(message)
        else:
            self.send({"choices": [{"message": message}]})

    def stream(self, message):
        """The same reply in pieces, as server-sent events."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        deltas = [{"reasoning": "Let me think "}, {"reasoning": "about it."}]
        text = message["content"]
        deltas += [{"content": text[i:i + 5]} for i in range(0, len(text), 5)]
        for index, call in enumerate(message.get("tool_calls", [])):
            name, arguments = call["function"]["name"], call["function"]["arguments"]
            deltas.append({"tool_calls": [{"index": index, "id": call["id"], "function": {"name": name}}]})
            deltas += [{"tool_calls": [{"index": index, "function": {"arguments": arguments[i:i + 7]}}]}
                       for i in range(0, len(arguments), 7)]
        chunks = [{"choices": [{"delta": d}]} for d in deltas]
        chunks.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        chunks.append({"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10}})
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    print("Fake model on http://127.0.0.1:11435/v1", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 11435), Handler).serve_forever()
