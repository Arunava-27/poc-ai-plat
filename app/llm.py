"""Minimal client for any OpenAI-compatible chat endpoint (Ollama, llama.cpp, vLLM)."""
import http.client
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

    def _open(self, path, payload=None, timeout=None, base=None):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request((base or self.base_url) + path, data=data, headers=headers)
        try:
            return urllib.request.urlopen(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:500]
            raise LLMError(f"Model server returned HTTP {e.code}: {body}") from e
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
            raise self._unreachable(e) from e

    def _unreachable(self, error):
        return LLMError(f"Cannot talk to model server at {self.base_url}: {error}")

    def _request(self, path, payload=None, timeout=None, base=None):
        try:
            with self._open(path, payload, timeout, base) as resp:
                return json.load(resp)
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise self._unreachable(e) from e

    def _stream(self, payload, on_delta, record):
        """Read a streamed reply, reporting text as it arrives. Returns the same shape as _request."""
        payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        began = time.monotonic()
        content, calls, slots, usage, finished = [], [], {}, {}, False
        try:
            with self._open("/chat/completions", payload) as resp:
                if "event-stream" not in resp.headers.get("Content-Type", ""):
                    return json.load(resp)  # a server that ignores "stream"
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    if line[5:].strip() == "[DONE]":
                        finished = True
                        break
                    chunk = json.loads(line[5:])
                    if chunk.get("error"):
                        raise LLMError(f"Model server reported: {str(chunk['error'])[:300]}")
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        reasoning = delta.get("reasoning") or delta.get("reasoning_content")
                        if reasoning or delta.get("content") or delta.get("tool_calls"):
                            record.setdefault("first_token", round(time.monotonic() - began, 1))
                        if reasoning:
                            on_delta("reasoning", reasoning)
                        if delta.get("content"):
                            content.append(delta["content"])
                            on_delta("content", delta["content"])
                        for part in delta.get("tool_calls") or []:
                            add_call_part(calls, slots, part)
                        finished = finished or bool(choice.get("finish_reason"))
        except (OSError, ValueError, AttributeError, http.client.HTTPException) as e:
            raise self._unreachable(e) from e
        if not finished:
            raise LLMError("The connection closed before the reply was complete. Check the tunnel.")
        return {"choices": [{"message": {"content": "".join(content), "tool_calls": calls}}], "usage": usage}

    def list_models(self):
        data = self._request("/models", timeout=5)
        return [m.get("id") for m in data.get("data", [])]

    def loaded_models(self):
        """What Ollama has in memory right now, or None if the server cannot say."""
        try:
            found = self._request("/api/ps", timeout=5, base=self.base_url.removesuffix("/v1"))
            return found["models"] or []
        except (LLMError, KeyError, TypeError):
            return None

    def describe_models(self):
        """[{name, size, tools}] for the models on the server. size and tools are None if unknown."""
        native = self.base_url.removesuffix("/v1")  # Ollama's own API, which says more
        try:
            sizes = {m.get("name"): m.get("size") for m in
                     self._request("/api/tags", timeout=5, base=native).get("models", [])}
        except (LLMError, AttributeError):
            sizes = {}
        return [{"name": name, "size": sizes.get(name), "tools": self.supports_tools(name) if sizes else None}
                for name in self.list_models()]

    def supports_tools(self, name):
        try:
            shown = self._request("/api/show", {"model": name}, 5, self.base_url.removesuffix("/v1"))
            return "tools" in shown["capabilities"]
        except (LLMError, KeyError, TypeError):
            return None

    def chat(self, messages, tools, on_delta=None, think=True):
        """Ask for the next reply. With on_delta(kind, text) the reply is streamed."""
        payload = {"model": self.model, "messages": messages, "tools": tools, "temperature": 0.2}
        if not think:
            payload["reasoning_effort"] = "none"
        names = {t["function"]["name"] for t in tools}
        text, calls = self._complete(payload, names, on_delta)
        if not text and not calls:
            # Thinking models sometimes put the whole answer in their hidden reasoning.
            text, calls = self._complete({**payload, "reasoning_effort": "none"}, names, on_delta)
        return text, calls

    def _complete(self, payload, names, on_delta=None):
        began = time.monotonic()
        record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "model": self.model, "status": "error"}
        try:
            if on_delta:
                data = self._stream(payload, on_delta, record)
            else:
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
        except Exception as e:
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


def add_call_part(calls, slots, part):
    """Merge one streamed piece of a tool call into the list of calls."""
    index = part.get("index", 0)
    call = slots.get(index)
    if call is None or (part.get("id") and call["id"] and part["id"] != call["id"]):
        call = slots[index] = {"id": "", "function": {"name": "", "arguments": ""}}
        calls.append(call)
    call["id"] = part.get("id") or call["id"]
    function = part.get("function") or {}
    call["function"]["name"] = function.get("name") or call["function"]["name"]
    arguments = function.get("arguments") or ""
    call["function"]["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments)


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
