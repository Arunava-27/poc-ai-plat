"""What the agent needs from a model, and the ways of getting it.

A provider turns the conversation (in the OpenAI message format the agent keeps) into one reply:
text and tool calls. The agent uses only what Provider lists, so another backend needs a new
subclass and a line in KINDS, and nothing in the agent loop changes.

    openai      any OpenAI-compatible server (Ollama, llama.cpp, vLLM, LM Studio)   llm.py
    anthropic   the Anthropic Messages API                                          claude.py
"""
import json
import time


class Provider:
    """Subclasses must set kind and about, and implement chat() and list_models()."""

    kind = ""
    about = ""
    base_url = ""
    default_url = ""
    default_model = ""
    needs_key = False   # a hosted service that cannot work without an API key
    local = True        # runs on a machine of yours, so an ssh tunnel to it can make sense

    def __init__(self, model, log_path=None):
        self.model = model
        self.log_path = log_path
        self.history = []  # one record per chat request, newest last

    def chat(self, messages, tools, on_delta=None, think=True):
        """The next reply as (text, calls); each call is {id, name, arguments: a JSON string}.
        With on_delta(kind, text), where kind is "content" or "reasoning", it is streamed."""
        raise NotImplementedError

    def list_models(self):
        """The names of the models the server has."""
        raise NotImplementedError

    def describe_models(self):
        """[{name, size, tools}]; size and tools are None where the server cannot say."""
        return [{"name": name, "size": None, "tools": None} for name in self.list_models()]

    def loaded_models(self):
        """What the server has in memory, or None where that does not apply or is unknown."""
        return None

    def recorded(self, work):
        """Run work(record) -> (text, calls, prompt_tokens, reply_tokens), keeping a record of the request.
        Prompts and file contents are deliberately not recorded."""
        began = time.monotonic()
        record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "model": self.model, "status": "error"}
        try:
            text, calls, prompt, reply = work(record)
            record.update(status="ok" if text or calls else "empty", prompt_tokens=prompt, reply_tokens=reply,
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
        self.history.append(record)
        if self.log_path:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record) + "\n")
            except OSError:
                pass  # logging must never break a session


def kinds():
    """{name: class}. Imported here because the providers import this module."""
    from .claude import AnthropicProvider
    from .llm import LLMClient
    return {cls.kind: cls for cls in (LLMClient, AnthropicProvider)}


def create(kind, url, model, api_key="", log_path=None):
    """The provider of that kind. url may be empty for a hosted service with a fixed address."""
    found = kinds()
    if kind not in found:
        raise ValueError(f"unknown provider '{kind}'; choose from: {', '.join(found)}")
    cls = found[kind]
    return cls(url or cls.default_url, model, api_key, log_path=log_path)
