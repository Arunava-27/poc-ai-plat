# poc-ai-plat

A small "work with AI on a folder" command-line tool: pick a project, give prompts, review each edit as a diff,
approve commands, and track the result with git. The model runs on a separate machine.

```
 App machine (Windows or Linux)                  Model machine (Linux, RTX 3050 8 GB)
 terminal -- poc-agent -- agent loop ---HTTP---> Ollama (qwen3.5:9b)
                            |  OpenAI-compatible API
                            +- your project files + git
```

Files and commands stay on the app machine. The model machine only receives chat requests
(which include the file contents the agent reads).

## 1. Model machine

Install [Ollama](https://ollama.com/download/linux), then give it a larger context window
(the default is too small for agent work):

```bash
sudo systemctl edit ollama
```

Add these lines in the editor, save, and exit:

```
[Service]
Environment="OLLAMA_CONTEXT_LENGTH=16384"
```

```bash
sudo systemctl restart ollama
```

```bash
ollama pull qwen3.5:9b
```

`ollama ps` (while a request is running) shows whether the model fits on the GPU. If much of it
is on the CPU, replies will be slow; try a smaller model.

## 2. Connect the two machines

Ollama has no authentication, so don't open it to the whole network. By default it listens only
on the model machine itself. From the **app machine**, open an SSH tunnel and leave it running
(the model machine needs an SSH server, e.g. `openssh-server`):

```bash
ssh -N -L 11434:127.0.0.1:11434 USER@MODEL_MACHINE_IP
```

## 3. App machine

Needs Python 3.10+ and git. No packages to install, and no GPU.

### Windows

Install both from PowerShell, then open a new window:

```powershell
winget install Python.Python.3.12 Git.Git
```

Clone or copy this repository, `cd` into it, and add it to your `PATH`:

```powershell
[Environment]::SetEnvironmentVariable("Path", [Environment]::GetEnvironmentVariable("Path", "User") + ";$PWD", "User")
```

Open a new window. The SSH tunnel from step 2 runs in its own window (the `ssh` client is
built into Windows 10 and 11). Then, inside any project:

```powershell
poc-agent
```

Commands the agent runs go through `cmd.exe`.

### Linux or macOS

From this repository:

```bash
mkdir -p ~/.local/bin && ln -s "$PWD/poc-agent" ~/.local/bin/poc-agent
```

Then start it inside any project (`~/.local/bin` must be on your `PATH`):

```bash
poc-agent
```

You can also pass the folder: `poc-agent path/to/project`.

| Option | Meaning |
| --- | --- |
| `--model-url` / `MODEL_URL` | Any OpenAI-compatible endpoint (default `http://127.0.0.1:11434/v1`) |
| `--model` / `MODEL_NAME` | Model name on that server (default `qwen3.5:9b`) |
| `MODEL_API_KEY` | Sent as a bearer token, if your server needs one |
| `--auto-accept` | Accept edits without asking |
| `-c` / `--continue` | Continue the latest session for the folder |
| `--think on\|hidden\|off` | Show the model's thinking (default), hide it, or turn it off |
| `--context` | Context window set on the model server (default 16384) |

## Using it

Type a request at the `>` prompt. Every edit is shown as a diff: `y` accepts, Enter rejects,
`a` accepts this and all later edits. Every shell command asks first. Ctrl+C stops the agent.

| Command | Does |
| --- | --- |
| `/status`, `/diff [file]` | Show uncommitted changes |
| `/commit <message>` | Commit the files the agent edited |
| `/commit-all <message>` | Commit every changed file in the folder |
| `/log` | Recent commits |
| `/undo` | Restore files the agent edited in its last turn, unless you changed them since |
| `/auto on\|off` | Toggle auto-accept for edits |
| `/init` | Make the folder a git repository |
| `/think on\|hidden\|off` | Same choice as `--think`; `off` is fastest, with less careful answers |
| `/new` | Start a fresh conversation |
| `/sessions`, `/resume [n]` | List and continue saved conversations |
| `/doctor` | Check the model server and git, and send a test request |
| `/requests [n]` | Recent model requests: duration, tokens, errors |
| `/exit` | Quit |

The agent never commits on its own.

- **Streaming:** replies appear as the model writes them. A tool call (such as writing a large
  file) arrives in one piece, so the spinner runs until it is ready.
- **`@file`:** mention `@path/to/file` in a prompt to attach its content.
- **`AGENTS.md`:** put project rules in this file at the top of the folder (first 4000 characters
  are sent with every request).
- **Repeats:** a call you rejected, or a command that failed with nothing changed since, is not
  run or asked again in the same turn. After three such repeats the turn stops.
- **Sessions** are saved under `~/.poc-agent/sessions/`. They contain your prompts, the file
  contents the agent read and the before/after text used by undo. The newest 30 per folder are kept.

## Monitoring

**On the model machine**, a live view of Ollama, GPU, SSH connections, finished requests and
warnings (Linux with systemd; your user needs to be able to read the journal, e.g. group `adm`):

```bash
./poc-monitor
```

For the raw log:

```bash
journalctl -u ollama -f
```

**On the app machine**, use `/doctor` and `/requests`. Requests are logged to
`~/.poc-agent/requests.log` (times, token counts and errors, never prompts or file contents).

| Symptom | Likely cause |
| --- | --- |
| "Cannot talk to model server" | SSH tunnel window closed, or Ollama stopped |
| Monitor shows no SSH connection | The tunnel is not open |
| Spinner past 90 s, GPU busy | The model is slow; wait, or Ctrl+C |
| Spinner running, GPU idle, no new requests | The request is not arriving; restart the tunnel |
| Model mostly on CPU | Not enough free video memory; close other GPU programs |

## Try it without a model

Run these in two terminals, from this repository:

```bash
python3 -m tests.fake_model
```

```bash
mkdir -p /tmp/agent-demo && ./poc-agent /tmp/agent-demo --model-url http://127.0.0.1:11435/v1 --model fake
```

## Tests

```bash
python3 -m unittest
```

## Limits (it is a POC)

- Approved commands are **not sandboxed** and run with your user's permissions. Undo does not
  revert what a command did.
- File tools are confined to the opened folder and cannot touch `.git`.
- A 9B model is far weaker than Claude: give it small, specific tasks.
