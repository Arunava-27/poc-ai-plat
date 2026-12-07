# poc-ai-plat

A small "work with AI on a folder" command-line tool: pick a project, give prompts, review each edit as a diff,
approve commands, and track the result with git. The model runs on a separate machine.

```
 App machine (Windows or Linux)                  Model machine (Linux, RTX 3050 8 GB)
 terminal -- poc-agent -- agent loop ---HTTP---> Ollama (qwen3.5:4b)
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
ollama pull qwen3.5:4b
```

`ollama ps` (while a request is running) shows whether the model fits on the GPU. If much of it
is on the CPU, replies will be slow; try a smaller model.

## 2. App machine

Needs Python 3.10+, git and an `ssh` client. No packages to install, and no GPU.
On the model machine you need an SSH server (e.g. `openssh-server`).

### Windows with Git Bash

If Python or Git is missing, install them from PowerShell and open a new window:

```powershell
winget install Python.Python.3.12 Git.Git
```

In Git Bash, clone or copy this repository, `cd` into it, and add it to your `PATH`:

```bash
echo "export PATH=\"\$PATH:$PWD\"" >> ~/.bashrc && source ~/.bashrc
```

One Git Bash window in your project is enough (step 3).
When started this way, **the agent's commands run in Git Bash** too. The default Git Bash window
is bridged to Python with `winpty`, which ships with Git; this happens automatically.

PowerShell and Command Prompt work as well (add the folder to your Windows `PATH`); there the
agent's commands run in `cmd.exe`.

### Linux or macOS

From this repository:

```bash
mkdir -p ~/.local/bin && ln -s "$PWD/poc-agent" "$PWD/poc-tunnel" "$PWD/poc-bench" ~/.local/bin/
```

(`~/.local/bin` must be on your `PATH`.)

## 3. Start with one command

Inside your project, the first time, name the model machine:

```bash
poc-agent --tunnel USER@MODEL_MACHINE_IP
```

After that, plain `poc-agent` is enough. If nothing answers on the local port, it opens the SSH
tunnel itself (type your password if asked), closes it when you leave, and reopens it before your
next request if it dropped. If a tunnel is already open it is used as it is. `--no-tunnel` turns
this off. With an SSH key (below) nothing needs typing.

## The tunnel on its own

Ollama has no authentication, so don't open it to the whole network. By default it listens only
on the model machine itself, and `poc-tunnel` reaches it through SSH. On the **app machine**, run
this once with your model machine's user and address, and leave it running:

```bash
poc-tunnel USER@MODEL_MACHINE_IP
```

Type the SSH password if asked. It then shows **Connected successfully**, the Ollama version,
whether the model is installed and loaded, and a status line with uptime and response time.
It reports when the connection drops or the model server stops answering, and reconnects.
The address is remembered, so later a plain `poc-tunnel` is enough. Ctrl+C disconnects.
`poc-tunnel --status` checks once. If port 11434 is busy, use `--port` and give `poc-agent`
the matching `--model-url`.

To stop typing the password (also on every reconnect), set up an SSH key on the app machine
(skip the first command if you already have one):

```bash
ssh-keygen -t ed25519
```

```bash
ssh-copy-id USER@MODEL_MACHINE_IP
```

## 4. Options

You can also pass the folder: `poc-agent path/to/project`.

| Option | Meaning |
| --- | --- |
| `--tunnel USER@ADDRESS`, `--no-tunnel` | Model machine to connect to; never open a tunnel |
| `--provider` / `MODEL_PROVIDER` | `openai` (default): any OpenAI-compatible server. `anthropic`: the Anthropic API |
| `--model-url` / `MODEL_URL` | The server's address (default for `openai`: `http://127.0.0.1:11434/v1`) |
| `--model` / `MODEL_NAME` | Model on that server (default: the one chosen with `/model`, else `qwen3.5:4b`) |
| `MODEL_API_KEY` | Sent as a bearer token, if your server needs one |
| `--auto-accept` | Accept edits without asking |
| `-c` / `--continue` | Continue the latest session for the folder |
| `--think on\|hidden\|off` | Show the model's thinking (default), hide it, or turn it off |
| `--context` | Context window set on the model server (default 16384) |
| `--gui`, `--gui-port N`, `--no-open` | Use a window in your browser instead of the terminal (see below) |

## Using it

Type a request in the input box.

### A window in your browser

```bash
poc-agent --gui              # opens your browser; --no-open prints the address only
```

The same agent, in a page instead of the terminal: the conversation streams in as it happens, edits are shown as
coloured diffs with buttons to approve them, commands show the same full disclosure and the same four choices
(once, session, project, no), and plans are reviewed with Start, Change and Cancel. A side panel has the queue, the
files the agent changed (with Show diff, Undo and Commit), background jobs, memory and skills. The box at the
bottom takes messages and every `/command` (type `/` for the list). Press Stop, or Esc, to stop a task.
It uses only Python's standard library and works on Windows and Linux.

- It listens on `127.0.0.1` only, so only this computer can reach it. The address printed at the start carries a
  random token, and every request must present it. **Keep the address private**: whoever has it can run what the
  agent can run. The server also refuses requests for any other host name, which stops a web page elsewhere from
  reaching it.
- While the agent works, messages you send are queued, as in the terminal. Commands that only show something
  (`/queue`, `/jobs`, `/usage`, `/memory`, `/skills`, `/status`, `/diff`, `/log`, `/help`) also run at once; the
  others wait until the task ends.
- You can reload the page, or open it twice: the conversation is replayed from the server. It is kept until you quit
  and holds the last 4000 events.
- To use it from another computer, tunnel the port yourself (`ssh -L 8765:127.0.0.1:8765 you@that-computer`) rather
  than opening it to the network.
- `/exit` has no meaning in the page. Stop the server with Ctrl+C in the terminal.

### The input box

| Key | Does |
| --- | --- |
| `/` | Lists the commands as you type; arguments such as models and branches are listed too |
| `@` | Lists files and folders; Enter on a folder goes into it, typing a name also finds it in sub-folders |
| Up / Down | Choose in a list; otherwise move between lines or recall earlier input |
| Tab / Enter | Take the choice. Tab keeps editing; Enter also runs commands that need nothing more |
| Esc | Close a list |
| Shift+Tab | Switch mode: **ask before edits** → **auto-accept edits** → **plan first** |
| Ctrl+T | Switch thinking: on, hidden, off |
| Alt+Enter, Ctrl+J, or `\` then Enter | New line. Pasted text keeps its lines |
| Ctrl+C / Ctrl+D | Clear the input / quit |

The line under the box shows the mode, thinking, model and how full the memory is. Recent input is
kept in `~/.poc-agent/history.json`. If the box misbehaves in a terminal, start with
`POC_PLAIN=1 poc-agent` for a plain prompt.

Every edit is shown as a diff, and edits and commands ask first (see Permissions). Ctrl+C stops
the agent.

| Command | Does |
| --- | --- |
| `/plan <request>`, `/plan on\|off` | Agree on numbered steps first (see below) |
| `/permissions ...` | What runs unasked in this project, and what never runs (see below) |
| `/model [n\|name]` | List the models on the server, or switch |
| `/fetch <url>` | Read a web page into the conversation (see below) |
| `/config`, `/config init`, `/config set\|unset <name>` | This project's settings file (see below) |
| `/compact`, `/autocompact [on\|off\|30-90]` | Summarise now; set when it happens automatically |
| `/usage` | Memory and context fill, tokens and time for this session, today and 7 days |
| `/mode ask\|auto\|plan` | Same as Shift+Tab |
| `/branch [name]`, `/merge <branch>` | List, create or switch branches; merge one into the current one |
| `/status`, `/diff [file]` | Show uncommitted changes |
| `/commit [message]` | Commit the files the agent edited; without a message the model drafts one |
| `/commit-all [message]` | Commit every changed file in the folder |
| `/log` | Recent commits |
| `/undo` | Restore files the agent edited in its last turn, unless you changed them since |
| `/auto on\|off` | Toggle auto-accept for edits |
| `/init` | Make the folder a git repository |
| `/think on\|hidden\|off` | Same choice as `--think`; `off` is fastest, with less careful answers |
| `/queue [add\|remove\|clear\|run]` | Messages waiting for the agent (see below) |
| `/jobs [output n\|stop n\|stop all]` | Commands the agent runs in the background (see below) |
| `/memory [add\|remove\|clear]` | What the agent remembers about this project (see below) |
| `/skills [show name\|new name ...]` | Instructions the agent loads when a task fits (see below) |
| `/clear` | Clear the screen. The conversation and what the agent remembers are kept |
| `/new` | Start a fresh conversation |
| `/sessions`, `/resume [n]` | List and continue saved conversations |
| `/doctor` | Check the model server and git, and send a test request |
| `/requests [n]` | Recent model requests: duration, tokens, errors |
| `/limits [name n\|off]` | What one task may spend (see below) |
| `/tasks [n\|stats]` | What each task did: tool calls, approvals and results (see below) |
| `/exit` | Quit |

The agent never commits on its own.

### Model providers

The agent talks to a model only through the `Provider` class in `app/providers.py`: send the
conversation and tools, get text and tool calls back, and list the models. Two are included:

| Provider | Use | Needs |
| --- | --- | --- |
| `openai` (default) | Ollama, llama.cpp, vLLM, LM Studio, or any OpenAI-compatible server | `--model-url` if not local |
| `anthropic` | The Anthropic Messages API | `ANTHROPIC_API_KEY` in the environment |

```bash
ANTHROPIC_API_KEY=... ./poc-agent . --provider anthropic --model claude-sonnet-5-5
```

The key is read from the environment only and is never saved. A hosted provider is not tunnelled
to, and the model you pick with `/model` is remembered separately for each provider. Everything
else works the same: permissions, limits, the task log and plan mode. The hosted API sends your
prompts, files the agent read and command output to that service, unlike a model on your own
machine. To add another backend, subclass `Provider`, set `kind`, and list it in `kinds()`.
Thinking text is shown only by providers that stream it; the Anthropic provider does not ask for it.
`poc-bench` still measures the `openai` provider only.

### Typing while the agent works

You do not have to wait. While the agent is working, type a message and press Enter: it joins a
queue and is sent, one message after another, when the agent has finished. What you are typing and
how many messages are queued show on the line that says the agent is thinking.

- `/queue` lists the waiting messages, `/queue remove 2` drops one, `/queue clear` drops all, and
  `/queue add <message>` adds one from the prompt.
- If you stop a task with Ctrl+C, or it ends without finishing (a limit, a model error), the queue
  pauses instead of carrying on. `/queue run` continues; `/queue clear` drops it.
- A queued message is an ordinary request: the agent still asks before every edit and command.
- Anything the agent asks you is answered only by keys pressed afterwards. Keys you were typing a
  moment before the question appeared are thrown away, so the end of a sentence you were typing
  can never answer it. A half-typed message is offered again at the next prompt.
- Without a real terminal (or with `POC_PLAIN` set) there is no type-ahead; `/queue add` still works.

The input box is kept on the last rows of the window, both when you are typing a request and while
the agent works: its output scrolls above it. This needs a terminal at least 16 rows tall; in a
smaller one, or with `POC_NODOCK=1` set, the box follows the output instead.

### Background commands

For a server, a watcher or a slow test run, the agent can start a command in the background and
carry on. It asks you first, like any command, with a notice that the command keeps running until
it ends, you stop it, or you quit. It can then read the latest output and stop it.

- `/jobs` lists them, `/jobs output 1` shows the latest output, `/jobs stop 1` or `/jobs stop all`
  ends them. You are told at the next prompt if one ended by itself.
- At most 5 run at once, each keeps its last 100,000 characters of output, and all are stopped when
  poc-agent exits. Ctrl+C stops the agent's task, not the jobs.
- Allowing "this command" for the session or project covers starting it in the background too.

### Memory and skills

**Memory.** The agent keeps short notes about a project between conversations, such as how to run the tests or a
convention you asked for. It saves one with the `remember` tool, and every note is shown on screen when it is
saved. The notes are put in its instructions at the start of each task.
- `/memory` lists them, `/memory add <note>` adds one of your own, `/memory remove <n>` and `/memory clear`
  take them away. They are yours: nothing is hidden from you.
- Notes are stored in `~/.poc-agent/memory/`, one file per project. They are never put in the project folder,
  so they are not committed or shared.
- A note is one sentence of at most 300 characters, at most 30 per project. Anything that looks like a password
  or key is refused, and once a web page has been read in a conversation nothing more is remembered from it.

**Skills.** A skill is a markdown file with instructions for a kind of task, such as cutting a release or reviewing
a change. Only its name and one line describing it are in the agent's instructions; when a task fits, the agent
loads the whole file with `use_skill`.
- Project skills are in `.poc-agent/skills/<name>.md` and can be committed and shared. Your own are in
  `~/.poc-agent/skills/`. A project skill replaces a personal one of the same name.
- The one-line description is a `description:` line, or else the first line of the file. Names use lower-case
  letters, digits, `-` and `_`.
- `/skills` lists them and `/skills show <name>` prints one.
- `/skills new <name> [what it is for]` has the model write one. It is written from your description and from the
  work in the current conversation, so after a task that went well, `/skills new release` turns what was done into
  steps. You see the text first and choose to save it in the project, for yourself in every project, or not at all.
  The agent can also write a skill with its normal file tools, and you approve that like any other edit.
- Skills are instructions from the project: treat a skills folder from someone else like an `AGENTS.md` file.

### Running commands

Commands run directly on your computer, as you, so every one is shown in full before it runs, with
a notice of what that means: it has all your access, can change or delete any file you can reach,
can use the network, and `/undo` reverts only the agent's file edits, not what a command did.
You choose:

| Choice | Effect |
| --- | --- |
| Yes, run it once | Only this time |
| Allow for this session | Until you quit |
| Always allow in this project | Remembered for this folder, listed and removed with `/permissions` |
| No | Nothing is run, and the agent is told so |

The session and project choices cover a family of commands such as `npm test` where that is safe,
and only the exact command otherwise. There is also "always allow only this exact command". Allowed
commands still ask while auto-accept is on, after a web page was read, and after an unreviewed edit.

### Task states and limits

A task is always in one state: starting, thinking, using tools, waiting for you,
summarising or ended. The allowed changes between them are listed in `app/lifecycle.py`, and any
other change is treated as a bug.

Each request you make may spend at most:

| Limit | Default | Counts |
| --- | --- | --- |
| `requests` | 80 | Replies asked of the model, including summaries |
| `minutes` | 30 | Time working. Time spent waiting for your answers is left out |
| `tokens` | 60000 | Tokens written by the model, as the server reports them |
| `reply` | 180 | Seconds one reply from the model may take; a reply that runs on is cut off |

`/limits` shows them, `/limits minutes 10` or `/limits reply off` changes one for all your
projects, and `/limits reset` restores the defaults. A project file can only lower them:
`/config set limits minutes=10 requests=20`.

At a limit the task stops and is logged as `out of budget`; say `continue` to go on with a new
budget. A reply being written and a running command are cut off when the time runs out. The request
and token limits are checked before the next request, so the last reply can go over the token limit.
The time limit cannot interrupt a server that has stopped sending anything; use Ctrl+C. The older
limits still apply: 25 steps per plan step.

### Tool contracts

Each tool has a typed contract in `app/contracts.py`, and the description the model is shown is
generated from it. A call that does not fit (a missing or unknown argument, a list where text is
expected) does nothing: the model is told what is wrong so that it can correct it. The one
conversion made is a whole number written as text, such as `"40"`.

### Task log

`/tasks` lists the recent requests in this folder and how each ended: `finished`, `unfinished`, `stopped`, `out of budget`, `model error` or `crashed`. `finished` means the model
completed its work. Nothing checks the result: ask the agent to run your tests, or run them yourself.
`/tasks 1` shows every step of the latest one: the tool, its target, who allowed it, how it ended
and the exit code or error, then how long was spent in each state. `/tasks stats` totals these for each model.

The log is kept in `~/.poc-agent/tasks/`, outside your project. It records your request (the first
200 characters), paths, commands, addresses and search texts, but no file contents, keyboard input
or command output. A secret typed into a request or a command would be in it.

### Plan mode

`/plan add a settings page` lets the agent read the code and propose 2 to 8 steps. Nothing can
change while it plans. Answer `y` to start, Enter to cancel, or type what to change. The steps are
then done one at a time with a checklist, and one `/undo` reverts them all.

### Running without being asked

The agent never runs anything on its own after editing: no build, test or check. A command runs
only when you approve it, or when a permission you gave allows it (see Permissions). Those
commands run code the agent may have edited, so **when edits are auto-accepted you are asked
anyway**. Your permissions live in `~/.poc-agent/projects/`, outside your project.

### Project settings

`/config init` creates `.poc-agent.json` in the project folder. Commit it to share the settings.
You can edit it by hand (changes apply to the next request) or with `/config set <name> <value>`.

```json
{
  "model": "qwen3.5:4b",
  "think": "off",
  "mode": "ask",
  "autocompact": 70,
  "web": false,
  "skip": ["coverage", "target"]
}
```

| Name | Meaning |
| --- | --- |
| `model`, `think`, `mode` | What to start with. `mode` can be `ask` or `plan` |
| `autocompact` | Percentage of memory at which to summarise, or `0` |
| `web` | `false` stops the agent asking to read web pages (`/fetch` still works) |
| `skip` | Folder names left out of listings, search and `@` |

Command-line options win over the file, and the file wins over your own saved choices.

Because the file may come with a cloned project, it is not trusted: it **cannot allow commands or
turn on auto-accept**, and the agent's edits to the file always ask. Project instructions for the model go
in `AGENTS.md`, and your private choices stay in `~/.poc-agent/`.

### Permissions

By default the agent asks before every edit, command and web address, with a menu: move with the
arrows and press Enter, or press the letter. **No** is selected at first.

| At a prompt for | Choices besides *once* and *no* |
| --- | --- |
| A command | `s` allow this kind (such as all `python` commands) for this session; `a` always in this project; `e` always, only this exact command |
| An edit | `s` all edits for this session; `a` always edits in that folder |
| A web page | `s` that site for this session; `a` always in this project |

*Session* means until you leave or type `/new`; it is never saved. *Always* is stored per project.
Commands that delete, move, download or start another shell, pipes and redirects, and commands
with keyboard input can only be allowed exactly as written.

`/permissions` lists the rules of the current project and changes them:

```
/permissions allow run npm test *
```

```
/permissions deny read .env*
```

| Rule | Effect |
| --- | --- |
| `allow run <pattern>` | Matching commands run unasked (also what the prompt's `a` and `e` add) |
| `allow edit <pattern>` | Edits to matching files are applied unasked; the diff is still shown |
| `allow web <site>` | That site's pages are fetched unasked, unless the address has a `?query` |
| `deny run\|edit\|read\|web <pattern>` | Never done, and not asked |
| `share run\|edit\|read\|web <pattern>` | A deny rule saved in `.poc-agent.json` |
| `remove <n>`, `clear` | Delete rules |

- **Deny wins.** Allow rules are only yours (`~/.poc-agent/projects/`); a project file can only deny.
- Patterns use `*`, which also crosses folders. `src/` means everything below it. A name without `/`
  matches in any folder.
- A command pattern never covers commands containing `; & | < > $ ( ) %` and the like, or keyboard input.
- Allowed commands still ask while auto-accept is on, after a web page was read, and after an edit
  was applied unasked in the same request, because the code they run has not been reviewed.
- **These rules are not a sandbox.** They guard the agent's tools. A command you approve can read or
  change anything you can, and a clever command can get around a `deny run` rule.

### Web pages

The model has no internet access of its own and cannot search or crawl. It can ask to read **one
page** at a time with its `fetch_page` tool, and you can add one yourself with `/fetch <url>`. The
app machine makes the request; the page comes back as text, 6000 characters at a time.

- Every address the model asks for needs your approval. Read it: whatever is in the address is sent
  to that site. A redirect to another site asks again.
- Only `http` and `https`, and only public addresses: nothing on this machine or your network.
- Web text can contain instructions meant to steer the model. So after a page has been read, edits
  and commands **always ask**, even with auto-accept or "always allow", until `/new`.
- No cookies or logins, no system proxy, and pages built by JavaScript come back mostly empty.

### Long conversations

When memory reaches 80% (change it with `/autocompact`), older conversation is replaced by a
summary the model writes, before a request or once in the middle of a long one. `/compact` does it
on demand. Details can get lost; use `/new` for an unrelated task.

- **Streaming:** replies appear as the model writes them. A tool call (such as writing a large
  file) arrives in one piece, so the spinner runs until it is ready.
- **`@file`:** mention `@path/to/file` to attach its content, or `@folder/` to attach its file list.
  Names with spaces are written `@"my notes.txt"`.
- **`AGENTS.md`:** put project rules in this file at the top of the folder (first 4000 characters
  are sent with every request).
- **Repeats:** a call you rejected, or a command that failed with nothing changed since, is not
  run or asked again in the same turn. After three such repeats the turn stops.
- **Sessions** are saved under `~/.poc-agent/sessions/`. They contain your prompts, the file
  contents the agent read and the before/after text used by undo. The newest 30 per folder are kept.

## Models

Add models on the **model machine** with `ollama pull <name>`, then switch in the agent with
`/model`. To compare them on small coding tasks, four each in Python and plain files, JavaScript and Java:

```bash
poc-bench
```

or only some: `poc-bench qwen3.5:9b qwen3.5:4b`.

| Option | Does |
| --- | --- |
| `--think off` | Compare without thinking |
| `--only rename` | Only the tasks with this in their name |
| `--repeat 3` | Run every task several times; single runs vary a lot |

The JavaScript tasks need `node` and the Java tasks `javac` where the benchmark runs; without them
those tasks are skipped. The agent itself needs neither, and works with projects in any language.
Edits are accepted and the model's commands refused, but **judging a task runs the code the model
wrote**, with your user's permissions.

Besides passes and time, the table counts what each model needed, taken from the task log: tool
calls, `invalid` calls (they broke a tool's contract), `errors`, `repeats` (blocked because the same
call was sent again) and `commands` (times it asked to run something). For your own work,
`/tasks stats` gives the same for each model, plus how often you answered, refused or stopped it.

Measured on the RTX 3050 8 GB with a 16k context. Times are for one pass through the twelve tasks:
the average of three passes with thinking off, and a single pass with it on. Each task is limited to
4 minutes.

| Model | Passed, thinking off | Time | Passed, thinking on | Time | On GPU |
| --- | --- | --- | --- | --- | --- |
| `qwen3.5:4b` (default) | 35/36 | 111 s | 11/12 | 244 s | 100% |
| `mimo-v2.6:9b` | 33/36 | 229 s | 11/12 | 378 s | 88-100% |
| `qwen3.5:9b` | 33/36 | 361 s | 10/12 | 490 s | 88% |

With thinking off, over 36 runs:

| Model | Tool calls | Invalid | Errors | Repeats | Asked to run a command |
| --- | --- | --- | --- | --- | --- |
| `qwen3.5:4b` | 152 | 0 | 2 | 10 | 8 |
| `mimo-v2.6:9b` | 310 | 11 | 20 | 67 | 74 |
| `qwen3.5:9b` | 117 | 0 | 0 | 0 | 3 |

- Most failures were one task, `js: fix a bug`. With thinking off, `qwen3.5:9b` and `mimo-v2.6:9b`
  failed it all three times and `qwen3.5:4b` once; all three failed it with thinking on. It is not
  impossible for them: a later run of each Qwen model passed.
- `qwen3.5:9b` sometimes wrote for minutes on that task until the time limit stopped it, which
  accounts for much of its total time.
- Repeats mostly follow the benchmark refusing commands, so a model that likes to run its work
  scores worse here than it might with you.

Times include loading each model. The tasks are small and nearly all pass, so treat small
differences in passes as chance.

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
| "Cannot talk to model server" | `poc-tunnel` not running or reconnecting, or Ollama stopped |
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

GitHub runs them on Windows and Linux after every push (`.github/workflows/tests.yml`). That does
not cover how keys and colours behave in a real terminal.

## Limits (it is a POC)

- Approved commands run with your user's permissions. Undo does not revert what a command did.
- File tools are confined to the opened folder and cannot touch `.git`.
- A 9B model is far weaker than Claude: give it small, specific tasks.
