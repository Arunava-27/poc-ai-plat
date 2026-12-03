"""Minimal client for any OpenAI-compatible chat endpoint (Ollama, llama.cpp, vLLM)."""
import json
import re
import time
import urllib.error
import urllib.request
import uuid


class LLMError(Exception):
    pass


class LLMClient:
    def __init__(self, base_url, model, api_key="", timeout=600, log_path=None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.log_path = log_path
        self.history = []  # one record per chat request, newest last

    def _request(self, path, payload=None, timeout=None):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:500]
            raise LLMError(f"Model server returned HTTP {e.code}: {body}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise LLMError(f"Cannot talk to model server at {self.base_url}: {e}") from e

    def list_models(self):
        data = self._request("/models", timeout=5)
        return [m.get("id") for m in data.get("data", [])]

    def chat(self, messages, tools):
        payload = {"model": self.model, "messages": messages, "tools": tools, "temperature": 0.2}
        names = {t["function"]["name"] for t in tools}
        text, calls = self._complete(payload, names)
        if not text and not calls:
            # Thinking models sometimes put the whole answer in their hidden reasoning.
            text, calls = self._complete({**payload, "reasoning_effort": "none"}, names)
        return text, calls

    def _complete(self, payload, names):
        began = time.monotonic()
        record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "status": "error"}
        try:
            data = self._request("/chat/completions", payload)
            try:
                msg = data["choices"][0]["message"]
            except (KeyError, IndexError, TypeError) as e:
                raise LLMError(f"Unexpected response from model server: {str(data)[:300]}") from e
            text, calls = normalise(msg, names)
            usage = data.get("usage") or {}
            record.update(status="ok" if text or calls else "empty",
                          prompt_tokens=usage.get("prompt_tokens", 0),
                          reply_tokens=usage.get("completion_tokens", 0),
                          tools=[c["name"] for c in calls])
            return text, calls
        except LLMError as e:
            record["error"] = str(e)
            raise
        except KeyboardInterrupt:
            record["status"] = "stopped"
            raise
        finally:
            record["seconds"] = round(time.monotonic() - began, 1)
            self._log(record)

    def _log(self, record):
        """Remember a request. Prompts and file contents are deliberately not logged."""
        self.history.append(record)
        if self.log_path:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record) + "\n")
            except OSError:
                pass  # logging must never break a session


def normalise(msg, tool_names):
    """Return (text, tool_calls) where each call is {id, name, arguments: str}."""
    text = msg.get("content") or ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    calls = []
    for call in msg.get("tool_calls") or []:
        fn = call.get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args or {})
        calls.append({"id": call.get("id") or new_id(), "name": fn.get("name", ""), "arguments": args})
    if not calls and text:
        calls = calls_from_text(text, tool_names)
        if calls:
            text = ""
    return text, calls


def calls_from_text(text, tool_names):
    """Small models sometimes print the tool call as text instead of using the API field."""
    blocks = re.findall(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, flags=re.S)
    if not blocks:
        bare = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
        blocks = [bare]
    calls = []
    for block in blocks:
        try:
            obj = json.loads(block)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("name") in tool_names and isinstance(obj.get("arguments"), dict):
            calls.append({"id": new_id(), "name": obj["name"], "arguments": json.dumps(obj["arguments"])})
    return calls


def new_id():
    return "call_" + uuid.uuid4().hex[:12]
