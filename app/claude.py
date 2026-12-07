"""The Anthropic Messages API as a provider.

The agent keeps its conversation in the OpenAI message format; this turns it into Anthropic's and
the reply back. The API key comes from the environment (ANTHROPIC_API_KEY or MODEL_API_KEY), never
from a file. Extended thinking is not requested, so there is no reasoning to show.
"""
import json
import time

from .llm import LLMClient, LLMError

VERSION = "2023-06-01"
MAX_TOKENS = 8192


class AnthropicProvider(LLMClient):
    kind = "anthropic"
    about = "the Anthropic Messages API (needs an API key in ANTHROPIC_API_KEY)"
    default_url = "https://api.anthropic.com"
    default_model = "claude-sonnet-5-5"
    needs_key = True
    local = False

    def _headers(self):
        return {"Content-Type": "application/json", "x-api-key": self.api_key, "anthropic-version": VERSION}

    def _unreachable(self, error):
        return LLMError(f"Cannot talk to the Anthropic API at {self.base_url}: {error}")

    def list_models(self):
        data = self._request("/v1/models?limit=100", timeout=10)
        return [m.get("id") for m in data.get("data", [])]

    def describe_models(self):
        return [{"name": name, "size": None, "tools": True} for name in self.list_models()]

    def loaded_models(self):
        return None

    def chat(self, messages, tools, on_delta=None, think=True):
        if not self.api_key:
            raise LLMError("The Anthropic API needs a key: set ANTHROPIC_API_KEY in the environment.")
        system, converted = convert_messages(messages)
        payload = {"model": self.model, "max_tokens": MAX_TOKENS, "temperature": 0.2, "messages": converted}
        if tools:
            payload["tools"] = [convert_tool(t) for t in tools]
        if system:
            payload["system"] = system

        def work(record):
            data = self._read(payload, on_delta, record)
            text, calls = "", []
            for block in data.get("content") or []:
                if block.get("type") == "text":
                    text += block.get("text", "")
                elif block.get("type") == "tool_use":
                    calls.append({"id": block.get("id") or "", "name": block.get("name", ""),
                                  "arguments": json.dumps(block.get("input") or {})})
            usage = data.get("usage") or {}
            return text.strip(), calls, usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        return self.recorded(work)

    def _read(self, payload, on_delta, record):
        """The reply as {content: [blocks], usage}, streamed when on_delta is given."""
        if not on_delta:
            return self._request("/v1/messages", payload)
        began = time.monotonic()
        blocks, usage, finished = {}, {}, False
        try:
            with self._open("/v1/messages", {**payload, "stream": True}) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:])
                    kind = event.get("type")
                    if kind == "error":
                        raise LLMError(f"Model server reported: {str(event.get('error'))[:300]}")
                    if kind == "message_start":
                        usage.update((event.get("message") or {}).get("usage") or {})
                    elif kind == "message_delta":
                        usage.update(event.get("usage") or {})
                    elif kind == "content_block_start":
                        blocks[event["index"]] = dict(event.get("content_block") or {})
                        blocks[event["index"]].setdefault("json", "")
                    elif kind == "content_block_delta":
                        record.setdefault("first_token", round(time.monotonic() - began, 1))
                        self._add(blocks[event["index"]], event.get("delta") or {}, on_delta)
                    elif kind == "message_stop":
                        finished = True
                        break
        except (OSError, ValueError, KeyError, AttributeError) as e:
            raise self._unreachable(e) from e
        if not finished:
            raise LLMError("The connection closed before the reply was complete.")
        content = []
        for _, block in sorted(blocks.items()):
            if block.get("type") == "tool_use":
                try:
                    block["input"] = json.loads(block["json"]) if block["json"] else {}
                except ValueError:
                    block["input"] = {}
            content.append(block)
        return {"content": content, "usage": usage}

    @staticmethod
    def _add(block, delta, on_delta):
        """One streamed piece of a block."""
        piece = delta.get("type")
        if piece == "text_delta":
            block["text"] = block.get("text", "") + delta.get("text", "")
            on_delta("content", delta.get("text", ""))
        elif piece == "input_json_delta":
            block["json"] += delta.get("partial_json", "")
        elif piece == "thinking_delta":
            on_delta("reasoning", delta.get("thinking", ""))


def convert_tool(tool):
    function = tool["function"]
    return {"name": function["name"], "description": function.get("description", ""),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}}}


def convert_messages(messages):
    """(system text, messages in Anthropic's form). Results of tools that were called together are
    sent as one user message, and a reply must not hold an empty text block."""
    system, converted = [], []

    def add(role, blocks):
        if converted and converted[-1]["role"] == role:
            converted[-1]["content"] += blocks
        else:
            converted.append({"role": role, "content": blocks})

    for message in messages:
        role, text = message["role"], message.get("content") or ""
        if role == "system":
            system.append(text)
        elif role == "user":
            add("user", [{"type": "text", "text": text}] if text else [])
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": text or "(no output)"}])
        elif role == "assistant":
            blocks = [{"type": "text", "text": text}] if text.strip() else []
            for call in message.get("tool_calls") or []:
                function = call["function"]
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    arguments = {}
                blocks.append({"type": "tool_use", "id": call["id"], "name": function["name"],
                               "input": arguments if isinstance(arguments, dict) else {}})
            add("assistant", blocks or [{"type": "text", "text": "(no reply)"}])
    return "\n\n".join(system), [m for m in converted if m["content"]]
