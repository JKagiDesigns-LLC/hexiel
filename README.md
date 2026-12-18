<p align="center">
  <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/logo.svg" alt="hexiel logo — angel wings around an H" width="180">
</p>

<h1 align="center">hexiel</h1>

<p align="center">
  <b>A coding agent that runs on your own hardware — and that you can drive from your phone.</b><br>
  Local models through Ollama (tuned for a mini-PC with no graphics card) or any cloud model.<br>
  Python does the searching, mapping and test-running, so the model reads less and you pay less.
</p>

<p align="center">
  <a href="https://pypi.org/project/hexiel/"><img src="https://img.shields.io/pypi/v/hexiel" alt="PyPI version"></a>
  <a href="https://github.com/JKagiDesigns-LLC/hexiel"><img src="https://img.shields.io/github/stars/JKagiDesigns-LLC/hexiel?style=social" alt="GitHub stars"></a>
</p>

<p align="center"><b>🌐 Website:</b> <a href="https://hexiel.tech">hexiel.tech</a> · designed by <a href="https://www.jkagidesigns.com">JKagiDesigns LLC</a></p>

<p align="center">
  <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/tui-welcome.png" alt="hexiel terminal UI welcome screen" width="49%">
  <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/tui.png" alt="hexiel fixing a bug in the terminal UI" width="49%">
</p>

```bash
curl -fsSL https://hexiel.tech/install.sh | sh        # macOS, Linux   (Windows: irm https://hexiel.tech/install.ps1 | iex)
cd ~/code/your-project && hexiel
```

The installer finds the API keys and local Ollama models you already have, asks before using each one, and
picks a model that answers. [More install options ↓](#quickstart)

## Why hexiel

- **Your hardware, your models.** Tuned on a mini-PC's integrated graphics with Ollama.
  Nothing has to leave your machine: code, docs, even image descriptions can stay local.
- **Drive it from your phone.** Start a job at your desk, then watch it, answer its questions and approve
  its commands with [Hexiel Remote](#hexiel-remote-optional-paid) in your phone's browser. Optional, and the
  only paid part ($8/month after a 14-day trial); the agent itself is free.
- **Spends fewer tokens.** Old file bodies aren't re-sent once they're on disk (half the carried tokens across
  45 real sessions), search results are summarised per file (about 8× smaller), and a command's output can be
  waited on for one line instead of polled turn after turn.
- **Doesn't get stuck.** Commands that hang are parked as background tasks, password prompts give up after
  10 minutes, and it updates itself when idle.
- **Python does the looking.** Everything that doesn't need a model (searching,
  mapping the project, waiting on tests, distilling web pages, batching work in a
  `python` script) runs locally in Python. The prompt is kept lean: on an Intel iGPU
  mini-PC running `qwen3.6:35b-a3b-coding`, each request's prompt processing
  dropped from 46.5 s to 23.7 s in v0.2.6.
- **Any model, local or cloud.** Ollama (local or Cloud), Anthropic, OpenAI,
  Gemini, xAI, OpenRouter, DeepSeek, or any OpenAI-compatible server (vLLM,
  LM Studio, TGI). Switch per session or permanently, from the UI.
- **Terminal *and* browser.** A full-screen TUI, a browser UI, one-shot headless
  runs, and an OpenAI-compatible API — one agent core behind all of them.
- **Brings your ecosystem.** Your existing Claude Code skills (`~/.claude/skills`)
  and OpenWebUI tool/pipe/filter plugins work as-is.
- **Remembers and keeps track.** File-based memory (`MEMORY.md`), a `todo.md`
  that survives crashes, auto-compaction at a Claude-Code-sized context window.
- **Knows the versions you use.** A free, local **knowledge library** (RAG): point it at the
  docs for Java 21, Tomcat 10.1, Angular 18… — downloaded for you or dropped in by hand —
  and every model answers from *those* docs, with citations, instead of from memory.
  [Details](docs/KNOWLEDGE.md).
- **Fixes itself.** Crashes become incident files; `/heal` reproduces, fixes,
  tests and proposes a merge request — you approve it.
- **Free to use, can't be resold.** GPLv3 + Commons Clause.

## Quickstart

One line, no Python needed:

```bash
curl -fsSL https://hexiel.tech/install.sh | sh        # macOS, Linux
irm https://hexiel.tech/install.ps1 | iex             # Windows (PowerShell)
```

The installer refuses to run as root, brings [uv](https://docs.astral.sh/uv/) (a pinned release, downloaded
with its `.sha256` and verified) when there is no Python 3.11+, installs hexiel with it, puts `hexiel` on your
PATH, and runs `hexiel --setup`. Setup looks in the usual places on your machine for what is already there —
API keys exported in your shell or `.env`, and the keys, MCP servers, skills and rules of Claude Code, Codex,
Gemini CLI, OpenCode, Goose, Aider, Continue and Cursor, plus your local Ollama — shows each finding with
where it came from (secrets masked), asks y/n per item, stores the keys in `~/.config/hexiel/auth.toml`
(mode 0600; the shell's own value always wins), and picks the first model that actually answers: a model
loaded on your Ollama, one pulled there, Ollama Cloud if you are signed in, else the cheapest profile with a
working key — proven with one request. Only API keys are taken: a subscription login (claude.ai, ChatGPT,
Google) is named and refused, with the API-key or Ollama alternative. What is still missing gets one line
each with the sign-up link and the exact command. Run it again any time: `hexiel --setup`, or `/import`
inside a session. Paste a key without editing files: `hexiel auth set anthropic` (or a variable name);
`hexiel auth list` shows what is stored, masked.

Prefer your own tooling? From [PyPI](https://pypi.org/project/hexiel/):

```bash
pipx install 'hexiel[serve]'          # or, inside a virtualenv: pip install 'hexiel[serve]'
hexiel --setup                        # find keys and agents already here, pick a model that answers
hexiel --doctor                       # health report with fixes (grouped, :checkhealth style)
cd ~/code/your-project && hexiel
```

No `pipx`, or `pip` says *externally-managed-environment* (Arch, Debian/Ubuntu, Fedora, Homebrew)? Your OS
protects its system Python on purpose. Install pipx (`sudo pacman -S python-pipx`, `sudo apt install pipx`,
`sudo dnf install pipx`, `brew install pipx`) and run `pipx ensurepath`, or use a plain virtualenv:
`python -m venv ~/.hexiel-venv && ~/.hexiel-venv/bin/pip install 'hexiel[serve]'`.

Or from source (to hack on it):

```bash
git clone https://gitlab.com/jkagidesigns1/public/applications/hexiel.git
cd hexiel
python -m venv .venv
.venv/bin/pip install -e '.[serve]'     # Windows: .venv\Scripts\pip install -e ".[serve]"
.venv/bin/hexiel --doctor               # preflight checks with copy-paste fixes
.venv/bin/hexiel                        # start the TUI
```

Then put it on your PATH so it runs from any project:

```bash
ln -s "$PWD/.venv/bin/hexiel" ~/.local/bin/hexiel
cd ~/code/your-project && hexiel
```

hexiel always treats **the directory you launch it from as the project**: it
detects that tree's toolchain, reads its skills and keeps its state
(`.hexiel/` — todo, memory, incidents, web cache) right there. The header shows
the hexiel version and the project you're in; `hexiel -c` resumes the last
conversation *of this project*.

**Windows:** works out of the box — the agent shells through PowerShell (`pwsh`,
`winget install Microsoft.PowerShell`), and `bash` falls back to it when no
WSL/git-bash is on PATH.

### Ways to run it

```bash
hexiel                    # full-screen terminal UI
hexiel --serve            # browser UI at http://127.0.0.1:8777
hexiel -p "explain this repo in one paragraph"   # one-shot, headless
hexiel -c                 # resume this project's last conversation
hexiel -m sonnet          # pick a model profile for this run
hexiel --setup            # (again) find keys and agents on this machine, pick a model that answers
hexiel --doctor           # health report: Runtime · Models · Tools · Integrations · Project, with fixes
hexiel auth set anthropic # store a key (hidden input) in ~/.config/hexiel/auth.toml, 0600
hexiel --acp              # be the agent inside Zed / JetBrains (Agent Client Protocol on stdio)
hexiel marketplace search # browse the skills & plugins catalogues you added
```

**In your editor (ACP).** Zed — add to `settings.json`, then pick *hexiel* in the agent panel:

```json
"agent_servers": { "hexiel": { "command": "hexiel", "args": ["--acp"] } }
```

JetBrains IDEs (AI Assistant → Agents → add a custom agent, or `~/.jetbrains/acp.json`): command `hexiel`, arguments
`--acp`. Add `-m PROFILE` to pin a model. The editor gets streamed answers, tool cards (with diffs for edits),
approval prompts, hexiel's todo list as the plan, Ask/Auto modes, its own MCP servers, and past sessions to reopen.

**VS Code, Neovim and Vim** have thin plugins in [`editors/`](editors/) that run the same `hexiel --acp`: a VS Code chat panel
(selection → ask, edit approvals, *View diff*), a Neovim Lua plugin (`:Hexiel`, `:'<,'>HexielSend`, `:HexielDiff`, approvals through
`vim.ui.select`) and a Vim 9 script with the same commands. Each folder has its own README.

## Using it

| | |
|---|---|
| <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/tui-picker.png" alt="live model picker"> | <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/web-picker.png" alt="live model picker in the browser"> |
| **`Ctrl+P` / `/model`** lists every model you can use *right now* — local Ollama, Ollama Cloud, Claude, OpenRouter… — queried live each time, never stale. | The same live picker in the browser UI. |
| <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/tui-menu.png" alt="slash command menu"> | <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/tui-config.png" alt="settings editor"> |
| **Type `/`** for the command menu — every command and skill with what it does; ↑/↓, Tab to complete, Enter to run. `/model ` lists your profiles. | **`/config`** shows every setting in a table. Pick a row, pick a value, then choose **this session** or **save permanently** (one line of `config.toml` changes; comments are kept). |

- **Screenshots:** type an image path in your message (`why does @shot.png look
  broken?`, `~/Pictures/error.jpg`) and it's attached for vision models.
- **Recall** (`↑` / `↓`): step back through the last 25 things you sent this session —
  attachments and all, since they're named in the text; `↓` past the newest returns
  to what you were typing.
- **Sidequest** (`/sidequest`, or `/sidequest <question>`): step away into a throwaway
  context for something unrelated. The chat you left is saved and replayed untouched
  when you run `/sidequest` again; the detour is never saved, so it can't leak into
  `-c` or the current context.
- **Reading history:** scroll up while hexiel works and it never yanks you back down;
  a floating **↓ scroll to bottom** tag returns you to the newest messages (scrolling
  back down by hand does the same).
- **Budget:** the sidebar's SPEND block tracks each paid bill against your plan. For
  Ollama Cloud it follows `/api/balance` on the same periodic refresh as the spend
  figure: the plan's own billing period (not a guessed day of the month), the monthly
  allowance, and what is left of it *plus any credits you bought on top* — so an
  upgrade (Pro → Max) or a credit top-up shows up as a bigger budget and a new
  "$ left" figure without editing `config.toml`. Under the bar: what is left and when
  the plan renews, what today cost, this week's pace, and the day the money runs out
  at that pace. DeepInfra follows the prepaid wallet balance and the month's itemised
  spend, and OpenRouter follows purchased credits vs usage, so top-ups and purchases
  grow the bar on the next refresh. (Ollama's paid plans have no daily cap — only
  monthly credits.) Pin your own cap and cycle day with `detect_limits = false` in
  that account's `[spend.NAME]` table; `/usage` prints the same for every account.
- **Activity line:** while hexiel works, the bottom-left shows what it's doing —
  thinking, writing, running your tests — with elapsed time and tokens.
  `Ctrl+C` stops a turn — double-tapping `Esc` also stops the current task
  (handy when `Ctrl+C` reads as "close").
- **Approvals:** edits and commands ask first (`y` / `a`lways / `n`); `/auto`
  goes hands-free. A `git commit` (or push) approval shows what would be recorded —
  the changed files and stat line — and `d` expands the diff (staged, or what `-a`
  would stage) before you answer.
- **System prompt, yours:** `/prompt` shows the prompt the model is working from
  and lets you edit it, in the terminal and the browser. Save it for this session,
  this directory (`<project>/.hexiel/system-prompt.md`, shared with the repo) or
  globally (`~/.config/hexiel/system-prompt.md`); `Reset` rebuilds the default.
- **Updates:** hexiel checks for new releases in the background. `/update` (or
  the web UI's update button) installs it and restarts, resuming your conversation.
  It refuses to update a checkout with uncommitted changes.

### Control, safety and flow

| | |
|---|---|
| **Model picker** (`Ctrl+P` / `/model`) | Every model reachable *right now* — local Ollama, Ollama Cloud, Anthropic, OpenAI, OpenRouter… queried live each time, searchable |
| **Auto-resume** | Hit a rate or usage limit? hexiel counts down to the reset and continues the same turn; with `fallback_profile` it switches to e.g. your local model instead |
| **Sight for text-only models** | An image sent to a model that cannot see is described by a small local vision model (Florence-2 on the CPU, `hexiel[see]`, downloaded once with `hexiel --get-vision`): what the picture shows, the objects and where they are, and the text read with position — so the model can still answer about it. Nothing leaves your machine |
| **Video and audio, no script** | The `video` tool runs ffmpeg for you — trim, join, convert, compress to a size, speed, captions, GIFs, slideshows, extract audio, poster frames — with a bundled ffmpeg on every OS, and the result plays right in the chat (web player, poster card in the terminal). **Make whole videos** from a list of scenes — pictures with a slow pan/zoom, clips, title cards, on-screen text, captions, a voice-over read by a free local voice (piper, espeak, macOS `say`, Windows voices) or OpenAI/DeepInfra, background music that dips under the voice, and sizes for YouTube, Reels/Shorts or square posts. **AI clips** from a text prompt (and a starting picture) through DeepInfra (LTX, Wan, Google Veo 3.1) or Google Gemini — these cost money, so hexiel always tells you the price and asks first, even in auto mode. Pick the default in config.toml with `video_provider`, `video_model`, `tts`, `tts_voice` |
| **Dead cloud accounts skipped** | A cloud account that can't answer — rejected key, no credits, monthly limit, budget stop — is checked once when a session starts and skipped by every model chain (main, router, overflow, planner, image descriptions, tool models) for `cloud_cooldown_minutes` (default 60), in every hexiel window: the session starts on the next usable model (often your local one), says until when, and switches back by itself. `/accounts` shows what is skipped, `/accounts recheck` tries again now |
| **Permission rules** | Claude Code syntax — `Bash(git status:*)`, `Read(./.env)`, `Edit(src/**)`, `WebFetch(domain:…)`; deny > ask > allow; reads `.claude/settings.json`. "Always" answers are scoped to that kind of call |
| **Plan mode** (`/plan`) | Investigate and propose a plan; nothing is changed until you turn it off |
| **Undo** (`/undo`) | Reverts the files hexiel changed in its last turn, turn by turn |
| **Hooks** | Claude Code compatible (`PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `Stop`, `SessionStart`); exit 2 blocks |
| **Custom commands** | Markdown prompts in `.hexiel/commands/` or `.claude/commands/` become `/name` (with `$ARGUMENTS`) |
| **Orchestrate mode** (default) | The main model is the lead: it answers chat and tiny things itself, plans with `todo`, and hands every real job to a typed subagent — `explore` (read-only code search, path:line findings), `edit` (makes the change in its own git worktree, tests, commits for you to merge), `run` (tests/builds/commands, reports), `research` (web, with sources), `media` (AI images and video). Each role has a focused toolset, a step budget and its own model: `subagent_profiles = { explore = "cheap", edit = "mid" }`, else `subagent_profile`, else the main model. Independent jobs run in parallel (`max_subagents`, default 4); their tokens count in /usage. The lead is offered ~10 tools instead of ~45 (about 3,600 fewer tool-definition tokens per request). `agent_mode = "solo"` or `/mode solo` turns it off |
| **Subagents** (`task` tool) | Without a role: searches and research run in a helper's own context; only the answer comes back — optionally on a cheaper/local `subagent_profile`. `mode="write"` does the same for implementation jobs: its own git worktree, the full toolkit, approvals auto-yes inside the box (ask rules and paid calls still ask you), committed for you to merge; fan out several task calls in one reply and they run in parallel |
| **Instant checks** | Every write/edit is syntax-checked locally (Python, JSON, TOML, shell, JS) in the same step |
| **Context metering** (`/context`) | See what actually occupies the model's window — system prompt, tool definitions, per-role history, images — and prune old tool results without losing the thread |
| **Cache-stable by design** | The system prompt never embeds anything volatile (date, git state ride the current user turn instead), so the prefix keeps reading from the provider or Ollama cache at a fraction of the input price; local Ollama models also stay resident (`keep_alive`) with a pinned context and a start-up pre-warm, so no 30–120s reload after you idle |
| **Also** | `/usage` (tokens in/cached/out), desktop notifications when you're needed, opt-in git `auto_commit`, Claude prompt caching, a guard that stops runaway model output |

### For analysts, researchers and small businesses

No code needed — just ask:

| Ask | What hexiel does (locally, cheaply) |
|---|---|
| *"Which region beat its target? sales.csv vs targets.xlsx"* | Reads a compact **schema card** of each file (not the file), answers with **SQL** (DuckDB) across CSV / Excel / Parquet / JSON — only the aggregated result reaches the model |
| *"Keep a list of my customers and invoices"* | Creates and updates a **local SQLite database** (`.hexiel/data.db`) — no setup |
| *"Add an 'actual' column to Q3 in budget.xlsx"* | Edits **Excel** cells, ranges and sheets, keeping your formatting |
| *"Chart revenue by month"* | An interactive **HTML chart** you can open in any browser |
| *"Every Monday at 8am, summarise last week's sales and flag anything odd"* | A **scheduled job** that runs even when hexiel is closed (systemd/cron, launchd, Windows Task Scheduler); results land in `/inbox` with a desktop notification |
| *"What do these papers say about irrigation? Cite pages."* | Indexes your PDFs / Word / Markdown once, then answers from the best passages with **[file p.N] citations** — keyword + (optional, local) semantic search, never whole documents in the prompt |
| *"Research the state of IndexNow adoption"* | **Deep research**: plans sub-questions, then searches and reads many pages **in parallel** in Python and hands the model one cited evidence pack |
| *"Connect my Firebase project"* | `/mcp add firebase` — also `supabase`, `notion`, `github`, `playwright` (browser automation), `filesystem` |
| *"Fix the cell that loads the dataset in my notebook"* | Reads and edits **Jupyter notebooks** cell by cell (`notebook` tool) — list cells, replace/insert/delete, clear outputs |
| *"What's on my screen?"* | Grabs a **screenshot**, reads the text in it (**OCR**), or reads/writes the **clipboard** — the desktop toolset, loaded automatically whenever hexiel runs on a desktop |

Data and scheduling tools load **only when needed** (automatically when a project
contains data files, or on request), so coding sessions don't pay for them in
every prompt.

### Knowledge library — your docs, your versions (RAG)

Models guess at the version of Java, Angular or Tomcat you actually run. Give hexiel the
documentation once and it looks things up instead. Free, local, in the free core.

```bash
hexiel knowledge find "Apache Tomcat 10.1 documentation"   # free web search for the official docs
hexiel knowledge add https://tomcat.apache.org/tomcat-10.1-doc/ -t tomcat-10.1
# …or just copy files into the folder yourself:  $(hexiel knowledge path)/java-21/*.md|html|pdf|docx
hexiel knowledge sync                # one command: index what's new, changed or deleted
hexiel knowledge sync --refresh      # also re-download your web sources first
hexiel knowledge status              # topics, passages, whether semantic search is on
```

One subfolder per topic (`java-21/`, `docker-compose/`, `angular-18/`). hexiel then calls
`knowledge_search` on its own for version-specific questions and cites the file; if you
ask about something not in the library it can find the official docs and offer to
download them (`knowledge_add`, with your approval). Search is hybrid — SQLite keyword
(BM25) plus **Ollama embeddings** (`nomic-embed-text`, pulled automatically on first sync),
so "how do I encrypt connections?" finds the TLS page. No Ollama? Keyword search still
works. hexiel works out which topics a project uses from its files (a `pom.xml` naming
Java 21 and cucumber → `java-21`, `cucumber-7`) and attaches the passages that match each
message to it automatically — keyword-only, a few hundred tokens, a hard 150 ms budget — so
the model reads your docs before it answers. Pin a project explicitly with
`.hexiel/knowledge.toml` (`topics = ["java-21"]`); `knowledge_auto = "off"` turns the
attachment off.
The crawler stays on the docs site, honours `robots.txt` and rate-limits itself. In the
TUI/browser: `/knowledge` and `/knowledge sync`. Full guide: **[docs/KNOWLEDGE.md](docs/KNOWLEDGE.md)**.

### Browser UI

`hexiel --serve` runs the same agent in a browser (with the same `/` command menu and live model picker): streamed markdown, tool-call
cards, approval dialogs (a `git commit`/push approval lists the changed files and opens the diff on demand), model picker, ⚙ settings,
context gauge, todo, memory
and sessions. Local-only by default; `--host 0.0.0.0` prints a loud warning
(anyone who can reach the port can run commands on your machine).

| | |
|---|---|
| <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/web.png" alt="hexiel browser UI"> | <img src="https://gitlab.com/jkagidesigns1/public/applications/hexiel/-/raw/main/docs/screenshots/web-settings.png" alt="browser settings panel"> |

### Pasting text and images

The prompt is multi-line (Enter sends; Shift+Enter, Ctrl+J or Alt+Enter add a newline) and pasted text is
sanitized (control characters, escape sequences and invisible/bidi characters are dropped). Pastes over
~1,500 characters or 15 lines collapse to a `[Pasted text #1 +240 lines]` tag in the prompt and expand when you send.
Copy an image and press `Ctrl+V` (or `Alt+V`) in the terminal UI, or just paste in the browser, to attach it.
Terminal clipboard images need `wl-clipboard` or `xclip` (Linux) or `pngpaste` (macOS); the browser works everywhere.
Pasted images are saved under `.hexiel/pastes/` in the project (add it to `.gitignore`).

### Agent instruction files, made small

On first start in a project, hexiel offers (once) to find `CLAUDE.md`, `AGENTS.md`, `AGENTS.override.md` (OpenAI
Codex/ChatGPT), Codex's `project_doc_fallback_filenames`, `.cursorrules`, Copilot/Gemini/Windsurf files, and Claude/Codex
local memories, and split the instruction files **verbatim** into small topic files under `.hexiel/instructions/`
(by heading/subject, with oversized sections broken down further so no topic file is huge).
The system prompt then carries only a short `INDEX.md`; topics that match your request are attached for that turn, sized to
the model's context window. The index — and the primary `AGENTS.md` in commit mode — also lists the topics in your
knowledge library (downloaded reference docs such as Java 21) with their folder path, so the model knows what docs it can
look up with `knowledge_search`. You choose whether to keep it all out of git/svn (`ignore`) or commit it (`commit`:
`AGENTS.md` becomes the index and other agents' files become pointers; originals are backed up in `.hexiel/imported/`).

When the project is reopened, changed or newly created agent files (a `CLAUDE.md` another agent updated, a new
`.cursorrules`, rules appended to a generated pointer, or hand edits to a generated `AGENTS.md`) are picked up
automatically in the same mode without re-asking. Old-layout imports are rewritten into the current small-file layout
on open, and every rewrite is verified byte-for-byte against the source before replacing anything; backups stay in
`.hexiel/imported/`. If a project has no instruction files at all, hexiel creates a sensible default set: NASA's Power of
10 coding rules, doc-comment standards per language (JSDoc, docstrings, Javadoc, rustdoc…), discovering a function's full
context before editing, required unit tests that pass before completion, and checking local docs/reference library before
researching online. Claude memories are copied both ways with a note in each tool about the other; Codex/ChatGPT local
memories (`$CODEX_HOME/memories_v2/` or `memories/`: summary, MEMORY, raw memories, rollout summaries) are imported
one-way into hexiel's global memory, and the global/project `MEMORY.md` indexes are loaded into the prompt.

```bash
hexiel instructions scan | import [--yes [--commit]] | init | sync | refresh | restore
```

### A small model for the small jobs (per-tool models)

Reading a big file or a long web page doesn't need your strongest model. Map tools to cheaper profiles in `config.toml`:

```toml
[tool_models]
read = "small-local"       # a quick model condenses big files before the main model sees them
grep = "small-local"
web_fetch = "small-local"
search = "strong-local"    # alias for web_search
```

When a mapped tool returns more than `digest_min_chars` (default 3000, set in `[settings]`), that model condenses the
output *for your current request*, and the main model gets the summary with a note; it can ask for the raw text by
calling the tool again with `full: true`. Small outputs, errors and images pass through. A helper that takes longer than
`digest_timeout` (default 90 s) is given up on and you get the raw output, as you do if it errors. The same output for the
same request is only summarised once. Tools that *author* changes (`write`, `edit`, `bash`) always use the main model,
since it has to write its own work; for planning, set `planner_profile` (see `/delegate`).

A slow helper (say a Raspberry Pi) should only see small inputs. A value can be a list, tried in order with the first
model that isn't busy preferred (and, if one fails or times out, the next is tried; a helper that just failed is skipped for two
minutes), or a table with limits for that tool:

```toml
[tool_models]
read = { models = ["pi", "gmktec"], min_chars = 1500, max_input = 6000, timeout = 45 }
grep = "pi"
search = ["gmktec"]
```

`min_chars` / `max_input` / `timeout` override the global values for that tool: smaller outputs aren't touched, bigger ones
than `max_input` aren't sent (you get the raw text), and `timeout` caps the wait. **`/toolmodels`** shows each tool's models,
whether they are ready or busy, and the limits; **`/toolmodels test`** times a one-word request on each; **`/usage`** adds
how many outputs were condensed and roughly how many tokens that kept out of the main model's context.

**Busy notice.** With several hexiel windows (or background runs) sharing one local model, requests queue silently.
hexiel now says so — "⏳ gmktec is busy with 1 other request from another hexiel window … this one may wait its turn" —
for models served from this machine or your network (cloud models serve everyone at once and aren't tracked).

### Seeing images and PDFs

Paste (Ctrl+V / Alt+V in the terminal, plain paste in the browser), drop a file onto the web UI, or mention a path
(`@shot.png`, `~/Downloads/spec.pdf`) and you can see what you attached. In the **web UI** images appear as thumbnails
in your message and when the model looks at one (`view_image`); click for full size. PDFs get a card that opens a
reader (with an "open in a new tab" link). In the **terminal**, an attached file shows as a clickable line that opens
it in your system viewer; install the `view` extra (`pipx install 'hexiel[view]'`, or `pipx inject hexiel textual-image`) and images (and, with poppler's `pdftoppm`, a PDF's
first page) also draw inline in terminals that support it, with a block-character fallback elsewhere. The model gets
images directly; for PDFs it reads the text. Only files that came up in the conversation are ever served to the
browser.

**Text-only models see images too.** When the active model can't take images (qwen3-coder, gpt-oss, deepseek, glm…),
each attached image is described once by a vision model and the description goes in its place — nothing is silently
dropped. The describer comes from `[tool_models] describe_image` (a small local vision model first is the cheap
choice); with none usable, tesseract reads the text in the image. A profile's `vision = "yes"` or `"no"` overrides
the guess from the model name. The model can also ask itself: `describe_image path=… question=…`.

```toml
[models.laptop-vision]
provider = "openai"
model = "gemma4:12b"
base_url = "http://127.0.0.1:11434/v1"

[tool_models]
describe_image = { models = ["laptop-vision", "anthropic-sonnet"] }
```

Without any vision model, an image still turns into a **card**: size, brightness, main colours, which regions hold
content, the text (with positions, when tesseract is installed) and any QR codes or barcodes (pyzbar or `zbarimg`).
Scanned PDFs — pages with no text layer — are rendered (poppler's `pdftoppm`) and read the same way. The `render`
tool opens an HTML file, Markdown file or URL in headless Chromium/Firefox and looks at the result (or describes it
for text-only models), so "does the page look right?" has an answer.

### Making images

The `image` tool makes and changes pictures on your machine without needing a model that can see: resize, crop,
add text, combine, compress, QR codes, app icons. It also has ready-made sizes (`og`, `twitter`,
`instagram-square`, `instagram-story`, `youtube-thumb`, `favicon`, `a4`…), text that wraps and shrinks to fit a box,
simple bar, line and pie charts from numbers, and a one-call title card for social posts (background, title,
subtitle, logo). Ask in plain words, for example "make an OG image for this blog post".

It can also **generate images with AI** from a description, or edit one you point at. It uses whichever of these
you have set up:

| Generator | Setup |
|---|---|
| ComfyUI on your own machine (free) | start it; hexiel looks at `http://127.0.0.1:8188` (`comfyui_url` to change) |
| OpenAI | `hexiel auth set OPENAI_API_KEY` |
| Google Gemini | `hexiel auth set GEMINI_API_KEY` |
| OpenRouter | `hexiel auth set OPENROUTER_API_KEY` |
| DeepInfra | `hexiel auth set DEEPINFRA_API_KEY` |

A running ComfyUI is used first, then the first key found. To choose, set it in `config.toml`:

```toml
[settings]
image_provider = "deepinfra"                     # or comfyui, openai, gemini, openrouter; "auto" = as above
image_model = "black-forest-labs/FLUX-2-pro"     # optional; each generator has a sensible default
# comfyui_checkpoint = "sd_xl_base_1.0.safetensors"   # default: the first checkpoint ComfyUI lists
# comfyui_workflow = "~/comfy/my-workflow-api.json"   # your own workflow, with {{prompt}} where the text goes
```

Cloud generators cost money per image. Each result says which service and model made it, the size and the file it
wrote. New files never replace existing ones unless you name the file.

For anything you'd ask an image app for — "a logo for my photo app called Lumo", "a hero image for the landing
page", "a flat illustration for the blog header" — hexiel uses **design** mode. A fast text model turns your words
into a professional prompt (style, composition, lighting, palette, the exact text in quotes), hexiel picks the model
that is best at that kind of picture (logo, typography, photo, illustration, UI, edit), makes 4 candidates at once,
and a vision model scores each one (does it match, is the text spelled right, any glitches, composition, looks,
fit for the use). The best one is saved, with a contact sheet of all four and their scores; if even the best scores
low, it makes one more round with the judge's notes. Logos also get a transparent PNG and, with `pip install
vtracer`, an SVG. You approve once, and the approval shows the plan and the most it can cost.

```toml
[tool_models]
image_prompt = ["glm-flash"]           # writes the prompts (a fast text model)
image_judge = ["anthropic-sonnet"]     # scores the candidates (a vision model); DeepInfra's Qwen3-VL is the fallback

[image_routes.deepinfra]               # optional: the model per kind (defaults in hexiel/imagedesign.py)
logo = "ByteDance/Seedream-5.5"
```

### Teams of agents

`task` hands a job to a helper that works alone. A **team** is 2-6 named helpers working at the same time that talk
to each other: an implementer and a reviewer who asks it questions, a researcher feeding a writer, frontend and
backend agreeing on an API. Ask for one in plain words ("have a backend agent and a reviewer work on this
together"). Each member sends with `team_msg` (to a name, or `all`, optionally waiting for a reply); the message
reaches the other member before its next step. Write-mode members each get their own git worktree. You see the
traffic live, `/team` shows the board, and the answer brings back every member's result and the message log.

### Skills & plugins marketplace

```
/marketplace add https://example.com/hexiel-marketplace.json   # or a folder, or a git repo
/marketplace search pdf          # ○ available  ● installed  ↑ update
/marketplace install pdf-tables
/marketplace update              # newer versions only; a changed file with the same version is flagged, not taken
/marketplace remove pdf-tables
```

(`hexiel marketplace …` does the same from a shell.) A catalogue lists skills (a SKILL.md or a zip of a skill
folder), plugins (Python), MCP servers and bundles. Claude Code `marketplace.json` catalogues work too: each
plugin's `skills/`, `commands/` and `.mcp.json` are installed. Items with a `sha256` are refused when the download
does not match; plugins and MCP servers run code, so the install says so — review the source first.

```json
{"name": "team-picks", "items": [
  {"name": "pdf-tables", "kind": "skill", "version": "1.0.0", "url": "pdf-tables.md", "sha256": "…",
   "description": "Pull tables out of PDFs into CSV"},
  {"name": "sqlite", "kind": "mcp", "version": "1.0", "mcp": {"command": "uvx", "args": ["mcp-server-sqlite"]}}]}
```

### Hexiel Remote (optional, paid)

Drive the hexiel on your own machine from any browser or phone, and run cloud-triggered automations
(schedules and webhooks) on it. $8/month after a 14-day trial — see <https://remote.hexiel.tech>. The agent itself
stays free; this client's source is public and the subscription is enforced by the relay.

```bash
hexiel remote login          # email + password -> revocable device token (stored 0600); offers to keep the machine connected
hexiel remote status         # is the background service running, and does the relay see this machine?
hexiel remote install        # (re)install the background service: systemd user unit, launchd agent or Windows scheduled task
hexiel --serve --remote      # connect in the foreground instead (one connection per machine)
```

Signing in only registers the machine; it shows **online** while something holds the connection open. The background
service (`hexiel remote install`, offered at login) does that whenever the computer is on and you're logged in, so
automations run without a terminal open. It works in its own folder (`~/.local/share/hexiel/remote-workspace`), not your
home directory; point it at a project with `hexiel remote install --dir ~/code/project`. Linux: run
`loginctl enable-linger $USER` to keep it running while nobody is logged in. Logs: `~/.local/share/hexiel/remote.log`.

**Take over a chat you already have open.** In the terminal UI or the local web UI, type `/remote-control`: that same
live chat (its history, tool output and approvals) becomes drivable from remote.hexiel.tech, and whatever you type
there lands in the chat on your computer. Not signed in yet? It asks for your login (or sends you to sign up) first.
While it's on, the background service is paused (one connection per machine) and restarts when you type
`/remote-control off` or exit. `/remote-control status` shows where it stands. An approval can be answered in the
terminal or the browser, whichever is first.

Only the web UI's own pages and API cross the tunnel (never `/v1`). The relay can see tunneled traffic (TLS, not end-to-end encrypted).

### Bug reports and error tracking

- `/bug <what happened>` and `/feature <idea>` send a report (your hexiel version and OS attached); `/bugs` lists yours and
  whether they are resolved. Everything is tracked at <https://hexiel.tech/support>: a public queue anyone can read, and,
  signed in with your Hexiel Remote login, your own reports and the errors your hexiel sent.
- When hexiel hits an error it already saves it locally for `/heal`. With `error_reports = "account"` (the default) a
  **scrubbed** copy is also sent for tracking *if you are signed in to Hexiel Remote*: home paths, API keys, tokens, e-mail
  addresses and LAN IPs are removed, and your prompts and tool arguments are never included (only their sizes). `"all"` also
  sends from installs without an account (they appear by title only in the public queue); `"off"` — or `HEXIEL_NO_REPORTS=1` —
  sends nothing. Reports that can't be delivered are retried later.

## Models

**Fastest start:** `/model add <preset>` in the terminal UI — presets for Claude
(`sonnet`, `opus`, `haiku`), OpenAI (`gpt`), Gemini (`gemini`), xAI (`grok`),
DeepSeek, Kimi, GLM, Mistral, Groq, Together, Fireworks, OpenRouter, Azure,
Bedrock, and local Ollama / LM Studio / vLLM / llama.cpp. `hexiel --presets`
lists them; **[docs/MODELS.md](docs/MODELS.md)** has copy-paste config for each,
including provider quirks hexiel handles for you.

Profiles live in `~/.config/hexiel/config.toml` (written on first run). Switch
with `/model NAME`, `hexiel -m NAME`, or the settings table.

```toml
default = "local"

[models.local]                      # Ollama on this machine or a home server
provider = "openai"
base_url = "http://localhost:11434/v1"
model = "qwen3.6:35b-a3b-coding"    # coding + screenshots + tool calling in one model
context_window = 65536              # match the server's OLLAMA_CONTEXT_LENGTH
extra_body = { reasoning_effort = "none" }   # skip slow "thinking" on modest hardware

[models.sonnet]
provider = "anthropic"
model = "claude-sonnet-5-5"
api_key_env = "ANTHROPIC_API_KEY"
```

**Picking a local model:** on low-end hardware, prefer mixture-of-experts
models with ~3B active parameters (they run several times faster than dense
models of the same size) that have vision + tool-calling. `qwen3.6:35b-a3b-coding`
passed all of hexiel's checks (tool calls, screenshots, a compiled Java task) on
an Intel iGPU at ~12 tokens/s. Hybrid "thinking" models should run with
`reasoning_effort = "none"`; otherwise one step can take minutes.

## What hexiel does

### Tools
`bash` · `python` (batch many steps into one local script) · `read` (also `symbol=` for one definition,
`around=` for a few lines) · `write` ·
`edit` · `glob` · `grep` · `list` · `map` (cached project tree) · `file_info` ·
`powershell` · `test` (your detected runner) · `view_image` · `web_search` / `web_fetch` (no API key
needed) · `memory` · `todo` · `gitlab_mr` · `skill` · `knowledge_search` / `knowledge_find_docs` / `knowledge_add`
· `notebook` (Jupyter .ipynb cell edits) · `render` (look at an HTML/Markdown page or URL) · `team` / `team_msg` · desktop toolset: `screenshot` · `clipboard` · `ocr` (auto-loaded when a display is present;
screenshots attach to the conversation and OCR uses tesseract) · media toolset: `image` (edit, charts, cards, AI generation) and
`video` (edit, build from scenes, AI clips) · containers toolset: `container` (docker/podman + compose; auto-loaded when the
project has a Dockerfile or compose file) and `henv` (persistent named environments — Linux containers and Windows 11
VMs; auto-loaded for Windows-only software) — plus any MCP server's tools and any OpenWebUI plugin in `plugins/`.

Toolsets stay out of every request until a task needs them (the model loads one with the tiny `load_tools` tool), so a
plain coding session doesn't pay for ~1,900 tokens of image, video and container instructions on every turn.
`toolsets = "all"` in `[settings]` keeps them all loaded.

Code navigation from a local symbol index (Python via `ast`, regex outlines for JS/TS, Go, Rust, Java/Kotlin/C#, C/C++,
Ruby, PHP, shell, Lua — or exact tree-sitter ranges for 30+ languages with the `code` extra,
`pipx install 'hexiel[code]'`; persisted between sessions): `find` (typo-tolerant names plus a ranked search over
docstrings and comments, and by meaning when an embedding model such as `nomic-embed-text` answers — one call
instead of a grep chain) · `where_is` · `callers` · `outline` · `symbols`. And exact answers
with no model in the loop: `util` (date math, units, regex test, JSON paths, CSV column stats, hashes, base64,
semver, arithmetic) · `have` (is a program or Python package installed, and the install command for this OS when not).
Optional maths toolset: `maths` (exact symbolic algebra/calculus with sympy, full unit conversion with pint, and
statistics with stdlib/numpy — plain arithmetic and common units work without the `maths` extra).

### Persistent environments (`henv`) — Linux containers and Windows VMs

When a job needs an operating system or kernel your machine doesn't have — a Windows-only `.exe` or MSI, a
PowerShell module, the Windows SDK, or an old Linux distro with a different glibc — `henv` ("hexiel env") creates a
named environment and keeps it: disk, installed software and home directory survive stop and start.

| Kind | What it really is | Where it runs |
|---|---|---|
| `kind="linux"` (default) | Linux container (Docker/Podman + Compose, default `ubuntu:24.04`); the project is shared at `/work` and `/root` is persistent | Any host with Docker or Podman |
| `kind="windows"` | Real Windows 11 VM via pinned `dockurr/windows` (versions 10/11/2022; first boot installs Windows for 10–30 min) | Native Linux with Docker/Podman **and** `/dev/kvm` |
| `kind="windows"` from macOS or a host without KVM | Same Windows VM, run on a Linux host over SSH (`henv_remote_host`) | Any host that can SSH to a Linux + Docker + KVM machine |

Docker Desktop's Linux VM, Docker VMM and Docker Sandboxes cannot run Windows guests. Without a Linux+KVM host
(or a `henv_remote_host`), `henv` says so and points at UTM, Parallels or VMware. Every environment supports the
same lifecycle: `list`, `status` (state, install progress, ports, disk, auto-stop countdown), `create`, `exec`
(Linux shell or Windows SSH), `copy`, `logs`, `stop`/`start`/`restart`, `pin`/`unpin`, `destroy`, `prune` and
`tunnel` (forward a remote Windows console/RDP/SSH port). `henv create` and `henv destroy` always ask for approval,
even with `auto_approve = true`; `destroy` with `purge=false` leaves the data directory for manual recovery.

Idle environments stop after **30 minutes** by default; pinned environments, a running `exec`, and environments
with established connections on their published ports are skipped. `henv create` installs the every-minute job
timer so auto-stop continues while hexiel is closed, and `0` disables it. State lives in
`~/.local/share/hexiel/henv/` (`registry.json` is `0600`; each environment has `env.json`, its generated
`compose.yml`, and data directories). `hexiel --doctor` checks Docker, `/dev/kvm`, free disk/RAM and
`henv_remote_host` reachability.

```toml
[settings]
henv_idle_minutes = 30                          # stop running envs idle this long; 0 disables
henv_max_disk_gb = 64                           # largest disk a Windows VM may request (and its default)
henv_max_count = 3                              # most saved environments at once
henv_remote_host = ""                           # e.g. "josh@build-linux" — Linux + Docker + /dev/kvm over SSH
henv_windows_image = "dockurr/windows:6.06"     # pinned Windows VM image
```

### Context discipline
- **Auto-compaction, Claude-Code style:** at 82% of the context window, older
  history is summarized (task, recent work, decisions, errors, next steps) and
  the conversation continues. Real provider usage numbers drive it.
- **Local-first token economy:** tool output is budgeted and distilled in Python
  before the model sees it.

| Work | Where it runs |
|---|---|
| Toolchain discovery, project map, file indexing | local (Python) |
| Multi-step reads/searches/parsing | one `python` script instead of many model round-trips |
| Long command output | repeated lines collapsed with a count, every error/warning line kept, head + tail |
| `git status`, `pip list`, `ls -l` | a compact digest when the output is long |
| Waiting for tests / containers / builds | local; only the verdict + failures reach the model |
| Duplicate tool calls | answered from cache until the file (or, for searches, the tree) changes |
| Re-reading a file after edits | just the diff against the earlier read, while that read is still in context |
| The first message of a session | a project brief rides along: type, entry points, test command, recent commits, open todos |
| "Convert this video", "OCR this" | the matching slice of what's installed (ffmpeg, tesseract, …) or how to get it |
| Tools for programs that aren't installed | their definitions aren't sent at all |
| Web pages | distilled to text; full text parked on disk for follow-up reads |
| Old tool output and images in long sessions | dropped locally before any summarization call |
| Skills | one-line index; full instructions load only when used |
| Reasoning, planning, writing code | the model — spend tokens there, nowhere else |

### Project instructions, todo and memory — maintained automatically
- **Project instructions:** `AGENTS.md` / `CLAUDE.md` / `HEXIEL.md` (any letter
  case) at the project root are loaded into every session; a root `todo.md` is
  pointed out so the model reads it when you say "continue".
- **todo.md:** multi-step work is tracked in `todo.md` in the directory hexiel was opened in (an existing one is used and edited in place) (`- [ ]`
  queued, one `- [~]` in progress, `- [x]` done). When a request takes three or
  more tool calls and the model hasn't planned it itself, hexiel logs it as a
  task, refreshes the *where we left off* line after every step and ticks it off
  when the turn completes — in Python, at zero token cost. If hexiel or your
  laptop dies mid-task, `hexiel -c` resumes from an accurate checkpoint.
- **Memory:** `~/.local/share/hexiel/memory/` (global) and
  `<project>/.hexiel/memory/` (project), markdown notes indexed by `MEMORY.md`.
  The model saves what it learns; and every auto-compaction also extracts
  *durable facts* (build/test commands, conventions, your preferences) into
  `auto-facts.md` — deduplicated, no extra model call.
- Skills are `SKILL.md` folders from `~/.local/share/hexiel/skills/`, the
  project, **`~/.claude/skills/`, `~/.agents/skills/` and Codex's skills** — Claude Code and Codex/ChatGPT skills work unchanged.
- **Scheduled jobs:** asking for something recurring ("every Monday at 8am…") loads the `schedule` tool automatically;
  adding a job installs the every-minute OS tick (systemd user timer, cron, launchd or Task Scheduler) and verifies it.

### Self-healing — fix hexiel, then share the fix with everyone
Crashes and provider errors are recorded to `.hexiel/incidents/`. Run `/heal`
(or `/heal <what went wrong>` for a bug you noticed) and hexiel:

1. makes an **isolated copy of its own source** at the version you're running
   (a git worktree — or, for `pip` installs, a clone of the release tag) under
   `~/.local/share/hexiel/heal/`. Your project and your install are untouched;
2. reproduces the bug, fixes the root cause and adds a test, running the suite there;
3. opens a **lazygit-style review**: changed files on the left with checkboxes,
   a colour diff on the right (`space` include/exclude, `a` all/none);
4. you choose:
   - **Send to hexiel (and keep)** — commits only the files you ticked and opens a
     merge request to the official repo (via a fork if you're not a maintainer), so
     every hexiel user gets the fix once it's reviewed. Needs a free GitLab account
     (`/setup-gitlab <token>`).
   - **Keep just for me** — applies the ticked files to your hexiel.
   - **Discard**, or **decide later** with `/heal review`.

### MCP servers
hexiel runs [Model Context Protocol](https://modelcontextprotocol.io) servers —
local (stdio) and remote (streamable HTTP). It reads **Claude Code's `.mcp.json`**
from your project (and `~/.config/hexiel/mcp.json`), so existing setups just work:

```json
{ "mcpServers": {
    "files":  { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."] },
    "remote": { "type": "http", "url": "https://example.com/mcp",
                "headers": { "Authorization": "Bearer ${MY_TOKEN}" } } } }
```

or in `config.toml`, with an optional allowlist to keep prompts small on modest hardware:

```toml
[mcp.servers.files]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "."]
tools = ["read_file", "list_directory"]     # expose only these
```

Tools appear as `mcp__<server>__<tool>`; read-only tools skip the approval prompt.
`/mcp` shows each server's status, tool count and schema-token cost.

### GitLab merge requests for your own projects (`/ship`, `gitlab_mr`)
- **Owner flow:** turn uncommitted work into a merge request (branch → commit →
  push → MR), approving each step.
- **Contributor flow:** hexiel forks the repo, pushes to *your* fork and opens
  an MR upstream — attributed to you.
- Auth via `HEXIEL_GITLAB_TOKEN` / `GITLAB_TOKEN` or `/setup-gitlab <token>`.
  gitlab.com and self-hosted.

### OpenWebUI compatibility
1. **Use hexiel from OpenWebUI** (or any OpenAI client): point a connection at
   `http://127.0.0.1:8777/v1/chat/completions`. Read-only tools stay available;
   write tools are disabled over the API.
2. **Use OpenWebUI plugins in hexiel:** drop `Tools` / `Pipe` / `Filter` plugin
   files into `plugins/` — methods become tools, `Valves` are honored.
   Put plugins you chose in `~/.local/share/hexiel/plugins/` (always loaded). A project's own
   `plugins/` folder loads only after `hexiel --trust-project` in that project, so code in a freshly
   cloned repo never runs by surprise. Plugin tools always ask for approval. Plugins load at startup.
   Guide: https://hexiel.tech/plugins/

## Contributing

Fork → branch → merge request; the maintainer reviews and approves. hexiel can
do the whole flow for you (`/ship`). See [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
.venv/bin/pytest                    # 117 tests: tools, providers, compaction, TUI, MCP,
                                    # self-heal, settings, updater, web UI, plugins
.venv/bin/python scripts/screenshots.py   # regenerate these screenshots
```

## License

GPLv3 with the [Commons Clause](LICENSE): free to use, study, fork and
contribute — **not** free to sell as a product or service.
