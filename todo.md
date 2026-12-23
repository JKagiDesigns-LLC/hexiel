# hexiel roadmap — in flight (started 2026-11-06)

Feature program from competitor research + performance/token research. Each feature ships in its
own pip release (tag vX → CI publishes), gets its GitLab ticket updated with a screenshot/copy as it
lands, and is documented on hexiel.tech the same day so the site never goes stale.

## Release 1.12.8 — context windows + compaction hardening (planned 2026-12-23)
- [x] Python-only deterministic compaction: build a compact event ledger (user messages/current request verbatim, assistant final answers, tool call/result facts, file changes, todo/timers/background jobs) over the unchanged original session.
- [x] Python-only deterministic compaction: content-addressed blob store for original messages/tool outputs, stable IDs, manifest with files/commands/keywords, and a recall/context_search tool so archived material stays exactly retrievable.
- [x] Python-only deterministic compaction: deterministic reductions — extract exit codes/failing tests/errors/diff hunks from tool output, dedupe repeated reads, keep newest file reads + deltas, elide old tool bodies, drop repetitive logs, archive old user/assistant text verbatim with hashes.
- [x] Python-only deterministic compaction: verification invariants (all user intent archived or verbatim, current request verbatim, tool call/result pairing intact, ledger fits budget, reversible/restorable) and make it the first compaction stage, with AI summary only an optional last resort.
- [x] Deep before/after testing for compaction: measure token savings, intent retention, recall accuracy, latency, and behavior on many situations (long coding turns, parallel reads, repeated reads, huge logs, test failures, corrections/approvals, todos/background jobs, local vs cloud windows, compaction retries, multi-session concurrency); compare baseline vs new on identical saved sessions and require no regression.
- [x] Route cached tool-result hits through the same output cap/spill path as fresh results (a repeated huge read currently bypasses `_cap_tool_output`).
- [x] If automatic compaction fails with a provider error, immediately fall back to `_force_fit` before sending the next request instead of sending an oversized prompt and waiting for a second overflow.
- [x] Detect when the fixed system prompt + tool schemas alone exceed the compaction threshold; warn once, skip pointless summary compactions, and consider deferring optional tool schemas for that model.
- [x] Use `effective_window()` / `prompt_window()` everywhere the UI or diagnostics reason about context: TUI footer/sidebar, `/context`, web UI status, assist, instruction selection, and doctor; make doctor compare `num_ctx`, output reserve and unloaded-model context via `/api/show`.
- [x] Make `_force_fit` protect the newest real user message as well as the newest assistant tool round, so overflow recovery never drops the current request when there is no summary.
- [x] Budget sequential tool calls in one assistant message as a batch (not each with `batch=1`), base caps on remaining headroom, and prune old spill files under `tool-output`.
- [x] Model catalog: treat `:cloud`/`-cloud` models and `remote_host` metadata as cloud even behind localhost (cloud default window, no `num_ctx`); make per-model `/api/show` lookups concurrent or lazy.
- [x] Live config reload: refresh settings such as `compact_threshold`, `compact_profile`, planner/overflow settings with session-override tracking; make `add_profile` one locked read-modify-write transaction.
- [x] OpenCode-inspired: background/precomputed compaction near the ceiling using the cached prefix, swapped in only when compaction is actually due.
- [x] OpenCode-inspired: dynamic per-request output limit fitted to remaining room (`context - measured - estimated*1.15`, floor 1k), plus configurable compaction buffer as percent or tokens (default 15% or at least 16k free).
- [x] OpenCode-inspired: multi-step overflow shrink budgets (85%, 70%, 50%, 35%) for compaction requests and retries; never resend the rejected conversation unchanged after an overflow.
- [x] OpenCode-inspired: leveled oldest-first transcript shortening (whole -> clip tool outputs -> omit outputs/clip inputs -> user only -> omit), never omitting the newest exchange, with an omitted-exchange count note.
- [x] OpenCode-inspired: anchor measured token usage to model + variant + agent + system/tool signature; include cache read/write, output and reasoning tokens; show measured vs estimated separately in `/context`.
- [x] OpenCode-inspired: validate summary headings and nudge once if missing; use a structured update prompt that consolidates the previous checkpoint; pin running background jobs/subagents/timers into the checkpoint metadata.
- [x] OpenCode-inspired: model capability/limit metadata for input vs output windows and provider context caps, rather than one `context_window` number per profile.

## Release 1.12.0 — reliability fixes
- [x] `henv destroy purge` is read strictly (`_bool_arg`): a model sending `purge="false"` as a string
      (`bool("false")` is True) used to delete the container, disk and data the caller asked to keep; the
      approval wording and the action now agree for every true/false spelling.
- [x] Web UI `/static` handler: compare real path components instead of a string prefix, so a sibling
      directory whose name begins like `hexiel/web` (e.g. `websecrets/`) can never be served, and `..`
      traversal is refused by construction (1.12.1).
- [x] Streaming: a non-JSON SSE line (a `data: ping` heartbeat, a partial chunk from a proxy) used to
      raise inside the stream loop and lose the whole reply; `_iter_sse` now skips heartbeats and both
      provider loops tolerate a malformed chunk (1.12.2).
- [x] `henv`: every call runs auto-stop first, which could stop the very environment the call targets
      (`henv exec name=X` then failed "is stopped — start it first"); the named environment is now
      exempt from that pre-action auto-stop (1.12.2).
- [x] Boolean tool arguments read strictly, everywhere (`helpers.as_bool`/`as_bool_flag`): `bool("false")`
      is True, so a string/number where a boolean was wanted flipped the meaning. Fixed `sql` read_only
      (an unapproved write was possible via `read_only=0`/missing), `protect` delete_source (deleted the
      original), `serve` lan (bound 0.0.0.0 with no auth), image edit/convert `strip`, design `raw` and
      `refine`, office merge `pdf`, todo `all`, edit `replace_all`, grep `ignore_case`, shell
      `run_in_background` (1.12.3).
- [x] Tool arguments are coerced to their schema type once, at the call boundary (`session._coerce_args`):
      a model sending `k="6"`, `n="2.5"` or `b="false"` used to raise inside the tool (filed as a
      hexiel incident, when it was the model's mistake) or read the wrong value. A value that cannot be
      read as its declared type is answered as the model's mistake with a retry, never an incident (1.12.4).
- [x] OCR card: tesseract TSV is external output — a row with an empty or non-numeric column raised
      ValueError and lost the whole image card; the row is now skipped and the rest kept (1.12.5).
- [x] `redact_secrets` masks only what the person sees (chat view, web UI, /share), not what the model
      reads: the model keeps real values so it can read a .env or pass a password to sudo. The old
      behaviour scrubbed tool output and typed text out of the model's context, which broke exactly
      those tasks (1.12.6).

## Release 1.11.0 — persistent environments (`henv`)
- [x] `henv` tool (ticket 1a0e613eb367): persistent named environments with `list`, `status`, `create`, `exec`,
      `copy`, `logs`, `start`, `stop`, `restart`, `pin`/`unpin`, `destroy`, `prune`, `tunnel` and `autostop`.
      Linux containers (Docker/Podman + Compose, project at `/work`, persistent home) and Windows 11 VMs;
      registry/state in `home_data_dir()/henv` with 0600 atomic writes and locking; auto-loaded in the containers
      toolset and for Windows-only requests; `create`/`destroy` always ask approval (`costly`).
- [x] Windows VM driver (ticket e19072546519): pinned `dockur/windows` on native Linux + KVM, generated compose
      with read-back ports, SSH exec via askpass, status install progress/readiness; remote Linux + KVM host over
      SSH (`henv_remote_host`, `DOCKER_HOST=ssh://`) for macOS/no-KVM hosts plus `henv tunnel`; actionable errors
      when Windows guests are impossible; doctor checks and toolchain virtualization line.
- [x] Auto-stop (ticket 6a09124d78e8): `henv_idle_minutes = 30` (0 disables), skips pinned, busy and connected
      environments; `create`/`start`/`exec`/`copy` update `last_used` while `list`/`status` do not; triggered by
      every `henv` call, startup background thread and the jobs minute tick (timer installed on `henv create`);
      config/docs for `henv_idle_minutes`, `henv_max_disk_gb`, `henv_max_count`, `henv_remote_host`,
      `henv_windows_image`; README, website capabilities/config/what's-new updated.

## Release 0.8.5 — performance + token economy (nothing user-visible broken; everything faster/cheaper)
- [x] Prefix-cache stability: git state + today's date moved out of the cached system prompt
      (env facts go to a separate fresh line in the payload tail; stable-prefix layers: tools →
      system → env → history).  Local Ollama PLLM/prefix cache also benefits.
- [x] keep_alive for Ollama (models stay resident; no more 30–120s reload after idle; configurable
      `[models.NAME] keep_alive = "-1"` with a session default in settings).
- [x] num_ctx pinned once per model (context never silently changes; cache not thrown away).
- [x] Pre-warm at startup: fire-and-receive an empty warm request so the first real message is fast.
- [x] prompt_cache_key (OpenAI) = session id; cache hit-rate surfaced in /usage (local: from
      prompt_eval_duration; OpenRouter: cache_discount) and on the sidebar/status.
- [x] /context — manual context meter: what's in the window (system/tools/history/tool results),
      with selective clear of old tool results / old turns.

## Release 0.8.6 — everyday UX (terminal + config discovery)
- [x] Terminal autocomplete: paths (@, ~, quoted, first-qualifier), /commands, /model names,
      Ctrl+R fuzzy reverse-history. (#25)
- [x] Cross-harness instruction discovery: .cursor/rules/*, .codex/(AGENTS/rules), GEMINI.md,
      .clinerules, COPILOT.md/.agent.md etc. read alongside CLAUDE.md/AGENTS.md (last wins, layered). (#26)
- [x] Session fork: /fork — branch the conversation from any point into a new session file. (#27)
- [x] Session share: /share — self-contained single-file HTML transcript (no server, no secrets)
      placed next to the session; open or attach anywhere. (#28)
- [x] Watch mode: /watch — hexiel stays alive and reacts to AI:/AI? comments saved in any editor. (#29)

## Release 0.8.7 — isolation + accuracy
- [x] Worktree isolation: /wt (list/create/open), sub+headless runs can run in their own worktree;
      parallel agent runs safe on one repo. Env files copied via post_setup hook (Devin-style). (#36)
- [x] LSP diagnostics tool: pyright/pylsp-based diagnos for python, tsc for TS/JS, go vet, cargo-
      check; surfaced as a read-only `diagnostics` tool + run after edits when available (cheap, local). (#38)
- [x] Formatter integration: black/ruff/prettier/gofmt detected; edits auto-format the touched
      region/format-on-write with formatter="off" escape hatch; instant-checks upgraded. (#39)
- [x] Sandboxing (opt-in safe profile): macOS sandbox-exec profile, Linux bubblewrap/landlock with
      sudo-config note plus container fallback (docker/podman); approval gates bypass only inside. (#40)
- [x] CI runner mode: `hexiel --ci` reads issue/commit context from env (GitLab first), runs
      headless with read-only default, comments results back via API token if provided. (#41)

## Release 0.8.10 — budget truth + knowledge that shows up by itself
- [x] SPEND bar follows the provider: Ollama's /api/balance gives the plan's own billing period, what is
      left of the allowance and the credits bought on top → budget = spent + left (a top-up grows the bar
      instead of overflowing it), "$ left · renews <date>", today's bill, this week's pace, "runs out ~<date>";
      a top-up is announced once; the same block in the web UI sidebar; /usage prints it all.
- [x] Knowledge library used automatically: topics detected from the project tree (manifests, dependency
      names, file types; version hints pick java-21 over java-8), searched by default, and passages that
      match a message are attached to that turn (keyword search, no model call, hard 150 ms budget, ≤1500
      chars, cached read-only connection). `knowledge_auto = "off"` turns it off; /knowledge shows the cost.

## Release 0.9.0 — doctor, :checkhealth style
- [x] doctor.py around a Check record (group, level OK/WARNING/ERROR/INFO, label, detail, advice lines,
      optional fix). Grouped output: Runtime · Models · Tools · Integrations · Project; counts at the end.
- [x] Reclassify the fresh-install false failures (memory dir, skills, test runner, GitLab token, "no
      config yet") to INFO/WARNING; "provider endpoint" is an ERROR when the default model is not in the
      server's inventory; the default model is proven with a one-token request (401 → "ollama signin").
- [x] New checks: Ollama Cloud sign-in state; each key env named by a profile (masked); PATH shadowing;
      terminal colours; pwsh on Windows; disk space; helper tools (pyright, ruff, prettier, tesseract…).
- [x] `--fix` applies the safe generic fixes (dirs, optional extras, pull the chosen local model);
      `--json` for CI and the web UI (/api/doctor). `/doctor` in the TUI and the web chat.
- [x] Tests with a fake home, fake endpoints and a fake probe; fresh install shows no ERROR.

## Release 0.9.1 — installer with discovery and guided setup
- [x] install.sh (macOS/Linux) + install.ps1 (Windows) on hexiel.tech: uv first (a pinned release, .sha256
      verified; brings Python), pipx or venv on request; never root; PATH for new terminals; last step runs
      `hexiel --setup` (from /dev/tty when piped). Smoke-tested in a clean Ubuntu container as a non-root user.
- [x] hexiel/discover.py — read-only scan, keys masked, nothing written before the review step:
      Claude Code (~/.claude, ~/.claude.json, skills, .mcp.json) · Codex (~/.codex auth.json/config.toml/
      AGENTS.md) · Gemini CLI (~/.gemini) · OpenCode (~/.local/share/opencode/auth.json, ~/.config/opencode)
      · Goose (~/.config/goose, %APPDATA%\Block\goose) · Aider/Continue · Cursor (mcp.json, rules) · Ollama
      (~/.ollama, localhost:11434, cloud sign-in) · shell rc files + ~/.env + Windows user env (registry) ·
      keychains via `keyring` (only entries other agents stored). Windows paths under %USERPROFILE%.
- [x] Rules: API keys only — subscription OAuth tokens (claude.ai, ChatGPT, Google logins) are detected,
      named, and refused with the API-key / Ollama alternative; keys go to ~/.config/hexiel/auth.toml
      (0600), never config.toml, and are exported at startup (the shell wins); every finding carries
      provenance; review y/n per row; unknown variables (a DB password in .env) are never taken.
- [x] Defaults after import: default profile = first that answers now (loaded local Ollama model → pulled
      model (profile added) → Ollama Cloud if signed in → cheapest profile with a working key), proven with
      one request. What was not found → one line per provider (sign-up link + exact command);
      `hexiel auth set NAME|VARIABLE`, `hexiel auth list`, `hexiel auth remove`.
- [x] Re-runnable: `hexiel --setup` / `hexiel setup` (auto on the very first terminal start), `/import` in
      the TUI and the web chat. (The web Setup page is in 0.9.2.)
- [x] Tests: fake-home fixtures (linux/mac/windows layouts), every source, "OAuth never written", "no leaves
      config untouched", auth CLI and startup export.
- [x] hexiel.tech install section redesigned around the two one-liners + "just works out of the box".

## Release 0.9.2 — trust: CI, plain-language errors, web parity
- [x] GitLab CI test stage on push + install smoke matrix (clean Ubuntu/macOS/Windows: install.sh →
      `hexiel doctor --json` → one `-p` prompt). Fix the order-dependent test_escalate failure.
      (conftest clears model cooldowns between tests; the pipeline runs once the branch is pushed.)
- [x] Errors in one sentence with the fix: dead server (retry capped and visible), missing sign-in (ADVICE
      line, not raw JSON), crashes ("saved as an incident, run /heal", not a traceback).
- [x] Web UI: welcome card with example prompts, Setup page (keys, model, budget), Health page.
- [x] Budget hard stop: `stop_at` per account refuses cloud requests past the budget → local fallback.
- [x] Website: lead with "ask questions about your spreadsheet or PDF" next to the coding demo (DuckDB,
      openpyxl, pypdf already in the box); 60-second bug-fix demo.

## Release 0.9.3 — Python does the looking: more visibility, fewer tokens (local models first)
- [x] Symbol index: tree-sitter over the project at startup (refreshed on change, persisted in .hexiel/);
      tools `symbols`/`outline`/`where_is`/`callers`; `read(path, symbol=…)` and `read(path, around=line)`.
- [x] One `find` tool merging rapidfuzz (typo-tolerant names), BM25 over docstrings/comments, and the
      embedding model when present — one call instead of a grep chain.
- [x] Vision for non-vision models: `[tool_models] vision = <small ollama vision model>` describes any
      image a non-vision chat model receives (structured card: text with positions, widgets, errors
      verbatim); no-model path = Pillow + tesseract layout + pyzbar; PDF pages rendered only when the text
      layer is empty; render-and-look for HTML/Markdown via a headless browser.
- [x] Capability inventory: PATH walk cached by PATH hash (formatters, linters, LSPs, tesseract, ImageMagick,
      ffmpeg, pandoc, jq, rg, gh/glab, cloud CLIs, databases, browsers, importable Python packages, OS/GPU/RAM);
      only the relevant slice in the prompt; `have(name)` + the doctor's install line when a tool is
      missing; tool definitions for absent binaries are not sent at all.
- [x] Structured command output (git status, test results, pip list, ls as data) and a no-model log
      condenser (dedupe, keep errors + tail, "N similar lines removed").
- [x] Auto-context on the first message (project type, entry points, how to test, recent commits, open
      todos) built locally; diff-aware reads after edits; tool-result cache keyed by args + file mtimes.
- [x] Deterministic helper tools: date math, units, regex test, JSON path, CSV stats, hash/base64, semver.
- [x] Performance budget for every item above: measured in tests (ms per call on a 100k-line repo and a
      20k-passage library); anything over budget degrades to "nothing attached", never to a slow turn.
- As built (differences from the plan above): the index is pure Python (`ast` + regex outlines with brace/indent
  scoping) rather than tree-sitter — no new dependency, 0.25 s cold on this repo, 32k definitions in the perf test;
  `find` uses its own fuzzy scorer and BM25, no rapidfuzz and no embeddings yet; `read(path, symbol=…)` and
  `read(path, around=…)` are on the existing `read`. Vision: describe-once for known text-only families (unknown
  models keep their images), `describe_image` tool, tesseract fallback; NOT yet: Pillow layout card, pyzbar, PDF page
  rendering when the text layer is empty, render-and-look for HTML. Inventory: catalogued programs only (no version
  calls), no LSP/database probing beyond PATH; definitions left out for powershell and container when absent.
  Performance budgets are asserted for the symbol index, find/lookup, the log condenser and the brief (0.6 s budget).
- [x] Follow-ups (0.9.4): tree-sitter as the `code` extra (exact ranges for 30+ languages; the regex outlines stay
      the no-dependency path, `HEXIEL_SYMBOLS=regex` forces them); `find` blends in embedding similarity when an
      embedding model answers (vectors cached next to the index, filled in the background, `HEXIEL_EMBED=off`);
      vision: Pillow image card (size, colours, where the content is, OCR text with positions, QR/barcodes via
      pyzbar or zbarimg), PDF pages without a text layer rendered and read, `render` tool (headless browser
      screenshot of HTML/Markdown/URLs, looked at or described).

## Deferred → built in 0.9.4
- [x] ACP server (serve hexiel into Zed/JetBrains): `hexiel --acp [-m PROFILE]`; new/load/prompt/cancel/set_mode,
      editor MCP servers, permission requests, tool cards with diffs, the todo list as the plan.
- [x] Agent teams (peer messaging layer on top of the delegate pattern): `team` tool, 2-6 named members in
      parallel, `team_msg` send/broadcast/wait delivered mid-turn, /team board.
- [x] Skills/plugin marketplace plumbing: `/marketplace` + `hexiel marketplace`; sources (URL, folder, git),
      hexiel and Claude Code marketplace.json indexes, sha256 pins, update/remove by install record.

## Release 0.9.5 — local models that misuse the tool channel
- [x] A tool call written into the reply text (gpt-oss's `{"cmd": [...]}` shell format, `{"name", "arguments"}`
      wrappers, the OpenAI wire format, or bare keys that fit exactly one tool) is turned back into a real call,
      so the turn keeps working. Only when the JSON comes last and sits outside a ``` block: examples in an
      answer are shown, never run.
- [x] "continue" / "go on" / "next" are never answered tool-less by the router's chat model: the main model
      takes them, with its tools.

## Release 0.9.6 — don't hammer a cloud account that can't answer; CI green (the CI fixes finished in 0.9.7)
- [x] A cloud account found unusable (rejected key, no credits, monthly limit, budget stop) is skipped for
      `cloud_cooldown_minutes` (default 60) by every chain — main, router, overflow, planner, vision, tool models —
      and across processes; checked once when a session starts; the session starts on the next usable model
      with a notice and returns by itself when the cooldown ends. `/accounts` shows it, `/accounts recheck` retries. A 401/402/403 now fails
      over to the next model instead of ending the turn.
- [x] qwen3.5 / qwen3.6 see images (llama-server with an mmproj): no describe detour for gmktec.
- [x] CI tests pass in the root container runner (sudo, clipboard, ruff, timing assumptions).

## Reopened by the owner (2026-11-12 comments on the tickets) — do these before the rest of the roadmap
Each ticket was marked fixed in 0.9.3/0.9.4 and reopened; the comment says what was missed.

- [x] **"See" an image without vision** (b531ece24d7e, c259c37acb2d) — *the card is not useful: the model still cannot tell
      what the picture is.* The tool itself must look with Python and describe it in words. Today's card is size,
      colours, regions and OCR; add what actually answers "what is this?":
      - [x] local captioning model as an optional extra (`hexiel[see]`: Florence-2-base int8 on onnxruntime, CPU, ~265 MB
            downloaded once by `hexiel --get-vision`, installers do it unless HEXIEL_NO_VISION_MODEL=1) → a detailed
            description in the image card (`hexiel/looker.py`, ~4–6 s per image)
      - [x] objects with where they are (Florence <OD> tokens → "square (top-left, 30% wide)")
      - [x] scene classification: "this is a terminal / chart / document / photo / solid / blank" (1.9.10). Measured,
            not guessed: edge density, colour spread, saturation, dominant-colour share, and whether any text was read.
            `scripts/bench_image_card.py` scores it on a fixed 20-image set: 30% -> 90% accurate.
      - [x] people / face counts (1.9.11): a face detector the local captioning model does not have — YuNet (232 KB,
            `hexiel --get-faces`, optional extra `hexiel[faces]`) run on the CPU in `hexiel/faces.py`. The card and
            `image_desc` now say `people: 2 faces (middle-right, middle-left)`; a picture with nobody in it adds no
            line. Checked against real photographs, and it does NOT fire on a hand-drawn cartoon face.
      - [x] OCR that needs no system program (rapidocr-onnxruntime in `hexiel[see]`); tesseract stays preferred when present
      - [x] chart / screenshot / document-page awareness (1.9.10): the scene line names the chart and the OCR text
            already in the card quotes its labels; the same measurements separate a chart from a plain page.
      - [x] one assembled description handed to the model in place of the image (1.9.10): the card OPENS with
            `scene: terminal - a screenshot of a terminal or editor window. it says: <first lines of its text>`, with the
            measurements following as evidence.
      - [x] benchmarked on a fixed 20-image set (`scripts/bench_image_card.py`, which builds its own set): scene 90%,
            word recall 92%.
      - [x] ticket acceptance: a text-only model answers "what is in this image?" from the description alone —
            CHECKED against two real text-only models (DeepSeek-V4.1-Flash, MiMo-V2.6-Pro) that were given the
            Python description and never the image: both answered "1 person / 1 face, middle-centre" and one
            inferred "portrait-style". A terminal screenshot was correctly called a document quoting its text.
- [x] **ACP in other editors** (6e2a2e38dc0d) — DONE: `editors/vscode`, `editors/nvim`, `editors/vim` (answer: Zed/JetBrains/Neovim-via-CodeCompanion
      already work with `hexiel --acp`; VS Code needs an extension). Neovim plugin only syntax-checked here (no nvim on this machine) — VS Code, Neovim and Vim: answer the question (ACP clients exist for
      Neovim via CodeCompanion/avante; VS Code needs an extension) and then build thin plugins: a VS Code extension
      that launches `hexiel --acp`, a Neovim Lua plugin (chat split, send selection, apply diff) and a Vim9 script
- [x] **Starter skills for the marketplace** (5d13e3a5e169) — DONE in 0.9.9: a built-in `hexiel` catalogue shipped in the package
      (hexiel/starter, works offline, cannot be removed) with 14 skills, sha256-pinned; screenshot scripts/screenshot_market.py. Ship a first-party marketplace index with useful skills so it is
      not empty: commit-message, code-review, test-writer, explain-this-repo, release-notes, changelog, refactor-plan,
      regex-helper, sql-explainer, docs-writer, meeting-notes, email-drafter, data-cleaner, translate; each with a
      test that it loads and a screenshot of `/marketplace` listing them
- [x] **Tree-sitter in the views** (fa9b1b84872b) — use it for what people *see*, not only for symbol ranges: syntax-highlight
      code and structured files (JSON, YAML, TOML, Markdown code fences) in the TUI and web UI for file views, diffs
      and tool output; fall back to Pygments/regex when the extra is missing; screenshots of both UIs
  - [x] `hexiel/highlight.py` (tree-sitter leaf heuristics, Pygments fallback) and `read`/JSON tool output coloured in
        the TUI and web UI, live and when a chat is reloaded (`scripts/screenshot_hl.py`)
  - [x] Diffs coloured in both UIs (`highlight.diff_preview`, 1.9.9) — additions/removals get a whole-line
        background, context lines keep the file's syntax, and `+`/`-` are no longer coloured as syntax
  - [x] A `bash` result takes its format from the file named in the command (`cat ci.yml`), 1.9.9
  - [x] Markdown code fences in replies — already coloured by Textual's own lexer (checked, 8.2.8): no change
  - [x] YAML/TOML from unnamed output — decided NOT to sniff: a traceback and a set of meeting notes are both
        valid YAML mappings, so any shape test that accepts a real manifest accepts prose too. The file name
        is the signal; JSON is the one format still recognised from text, because a bare object cannot be prose
- [x] **Ticket notifications by plan** (6760ea29be7a; hexiel-cloud commit, needs deploy) — a reporter is told when their ticket is fixed only if they are a paying
      customer (they have access to the server); free users get only "a new update is available". Check the notifier
      against entitlement (cloud `pay.entitled`), add tests for paid vs free, and show the difference in the settings UI

## Phone assistant — widgets and "default assistant" (asked 2026-11-16; app repo `hexiel-app`, Capacitor/Angular)
Goal: hexiel on the phone can be the assistant the user summons the way they would Gemini or Siri, if they choose it.
- [x] **Research first** (one short doc in hexiel-app/docs): what each OS lets a third-party app do —
      Android `ROLE_ASSISTANT` / `VoiceInteractionService` + `VoiceInteractionSessionService` (power-button / swipe-from-corner
      assistant gesture, "default digital assistant app" in Settings), `RecognitionService`, App Actions / shortcuts;
      iOS: no true default-assistant slot — App Intents + App Shortcuts ("Hey Siri, ask hexiel …"), Siri/Spotlight
      suggestions, Action Button / Back Tap / Lock Screen controls, Live Activities. Say plainly which parts are impossible on iOS
- [ ] **Android home-screen widgets** (Jetpack Glance or AppWidgetProvider, native module in `android/`): (1) quick-ask box
      (tap → mic or keyboard, answer inline), (2) running-chats list with a busy/approval-waiting badge, (3) one-tap "approve"
      for a pending approval, (4) automation run results. Update via push / WorkManager; widget config activity to pick the machine
- [ ] **Android default assistant**: implement `VoiceInteractionService` + session (assist gesture opens a compact overlay: mic,
      text box, streamed answer, "open in app"); manifest + `android.app.role.ASSISTANT` request flow from Settings in the app
      ("Make hexiel my phone assistant"); hotword is out of scope (the OS owns it); works from the lock screen only for safe
      read-only asks; honours the app's sign-in and the relay subscription check
- [ ] **iOS widgets** (WidgetKit extension, SwiftUI): small = quick-ask button (deep link into the app with the mic open),
      medium = recent chats + approvals badge, lock-screen widgets and a Control Center control (iOS 18); App Group shared storage
      for the token/relay address; widget timeline refreshed from push
- [ ] **iOS Siri / Shortcuts**: App Intents ("Ask hexiel", "Approve pending", "Run automation …") exposed as App Shortcuts so
      "Hey Siri, ask hexiel to …" works with no setup; Action Button / Back Tap instructions in the app's settings page
- [x] **Voice that works hands-free**: wake from the assistant gesture straight into listening, spoken answer by default when
      launched by voice, short answers mode (the model is asked for a spoken-length reply), interrupt by tapping/speaking
- [x] **Security**: assistant surfaces never auto-approve writes or commands from the lock screen; the pending-approval widget
      requires device unlock; no chat text on the lock screen unless the user opts in
- [ ] Tests: unit tests for the intent/deep-link parsing and widget data model (vitest where JS, JUnit/XCTest where native);
      screenshots of each widget and of the assistant overlay on an emulator/simulator as ticket evidence
- [ ] **Chat: a jump-to-newest button** (asked 2026-12-18). Opening a chat must land on the newest message, a new
      message must never steal the view while the reader has scrolled up, and a button must appear to return to the
      bottom. The follow logic is done and committed (`hexiel-app` `src/app/shared/chat-view.ts`: `following`,
      `STICK_PX`, `onScroll`, `toBottom`), and `scrollToBottom()` + a public `following` were added for the button —
      but nothing calls them: `chat.page.ts`'s `<hx-chat-view>` has no button and `chat-view.spec.ts` has no test.
      Wire the button (icon + `aria-label`, hidden while `following()` is true), add vitest cases for the scroll-up
      guard and the jump, and document it in `docs/assistant-platform-capabilities.md`.
- [x] Store listing + privacy text updated (microphone, speech, assistant role); website page for the phone app lists the widgets
- [ ] **Image upload in the app does not work** (reported by the owner 2026-12-18). Sending a picture from the phone
      fails. The path is `attach.prepareFile` (shrink to `MAX_UPLOAD` 6 MB) → `relay.upload` (`POST /api/paste-image`,
      `Content-Type` resolved by `guessType` because Android's picker hands over an empty `file.type`) → the machine's
      `webui.api_paste_image` (20 MB cap, `clipboard.save_image`). Limits do not explain it (6 MB < relay's 8 MB < 20 MB),
      so reproduce on a device and catch the real failure: the picker (`PICKER_ACCEPT` excludes HEIC), the canvas
      re-encode, a 401 from the relay, or `save_image` rejecting the type. The 78f717d fix (empty Content-Type) is in;
      this is something else.

## Next — Python does the work: files, media and documents without model walls (researched 2026-11-12)
Principle: every tool is deterministic Python that returns a short text summary plus the output path, so ANY
model (text-only, small, local) can create and change images, video, documents and data. The model only sees
pixels when it can (and wants to). One tool per domain with an `op` argument (few tool definitions, loaded as
a group by load_tools); heavy libraries are optional extras (hexiel[media], [office], [pdf], [audio], [db])
offered by `have` and installed with approval into hexiel's own environment; every destructive op previews
first and writes an undo record. Tests use generated fixtures, no network.

### 0.9.7 — images: view, create, edit anything (ticket 878919f4975a)
- [x] `image` tool on Pillow (already a dependency): inspect (size, mode, EXIF, DPI, alpha, palette, histogram,
      the image card), view (terminal thumbnail; text description for blind models via the card + OCR)
- [x] edit: crop (box, auto-trim, aspect), resize/fit/pad/thumbnail, rotate/flip, brightness/contrast/
      saturation/gamma, blur/sharpen/filters, grayscale/sepia/invert, replace a colour, transparency,
      rounded corners, border/shadow, watermark (text or logo), text and shapes on top, redact a region
- [x] create: canvas with shapes/text/gradients, placeholders, banners, social cards, collage/grid/contact
      sheet, side-by-side, GIF from frames, QR codes (segno), favicons + app-store icon sets, sprite sheets
- [x] compare: pixel diff of two screenshots with the changed regions as boxes (visual regression)
- [x] convert/compress: PNG/JPEG/WebP/AVIF/ICO/TIFF/PDF, HEIC in (pillow-heif), SVG out→PNG (resvg/cairosvg),
      compress to a size budget, strip metadata (privacy), batch over a folder or glob
- [ ] charts and diagrams as images: matplotlib (when installed), graphviz / mermaid through `render`
- [ ] optional extras: background removal (rembg), upscaling, local image generation (ComfyUI / SD API)
      when one is configured — never required
- [x] see it where you work: every image/video/document a tool creates appears in the chat — inline image in the
      TUI (textual-image, block fallback), real <img>/<video>/<audio>/PDF viewer in the web UI — plus an
      "Outputs" list of this session's files (open, reveal, copy path)
- Shipped in 0.9.7: the `image` tool (info, edit with 22 steps, create, combine, diff, convert, gif, qr, icons) replaces the
  ImageMagick `image_edit`; files a tool reports (ToolResult.outputs) show under its line in the TUI and web UI.
  Still open here: charts/diagrams as images, the optional rembg/upscale/generator extras, the Outputs list.

### 0.9.8 — video and audio: let text-only models work with media
- [x] `video` tool on ffmpeg (system one, else the bundled imageio-ffmpeg — works on every OS, no admin): info, trim,
      join, convert, compress to a size, resize/crop/rotate/flip, speed, fade, mute/volume, text overlay,
      burn-in subtitles, GIF, slideshow from images + music, audio extract/normalise/replace, poster frames and
      contact sheets. (Still open: watermark image, screen recording to a file.)
- [x] "see" a video without a vision model: frames at scene changes → contact sheet + OCR + describe_image
- [x] audio: info, trim/join/convert/normalise, silence removal; transcription with faster-whisper (local)
      → text/SRT subtitles; speech from text with piper (local) — optional extras
- [x] viewer: video/audio players in the web UI, a poster frame + duration card in the TUI
- [x] installers: Pillow, segno, pillow-heif and a bundled ffmpeg are core dependencies (the 0.9.7 image tool had
      Pillow missing from them — that is what failed CI); installers check them and add tesseract when unattended

### 0.9.9 — Office documents and PDFs (the most-asked automation after Excel)
- [x] Word (python-docx): read with structure (headings, tables, comments), create from Markdown, fill a
      template's {{placeholders}}, edit text/tables in place keeping styles, docx→PDF (LibreOffice headless
      when installed), compare two versions
- [x] PowerPoint (python-pptx): deck from an outline (title/bullets/images/charts/notes), read slides and
      notes, replace text, insert images, export slides as images (LibreOffice) so blind models get a card
- [x] Excel beyond reading: formatting, formulas, charts, conditional formatting, pivots via DuckDB,
      merge/split workbooks, one sheet per group
- [x] mail merge: template (docx/md/email) × CSV/Excel rows → many documents / PDFs / .eml drafts
- [x] PDF (pypdf; pymupdf/pdfplumber/ocrmypdf optional): merge/split/reorder/rotate/extract pages, fill and
      read forms, stamp/watermark/number pages, real redaction, compress, tables → CSV, OCR scans, Markdown/
      HTML → PDF (the browser `render` path)
- [x] conversions through pandoc when installed: md ↔ docx ↔ html ↔ epub ↔ odt
- [x] viewer: PDF pages, Word/PowerPoint/Excel previews (rendered pages or HTML) in the web UI, page thumbnails
      and a text preview in the TUI

### 0.10.0 — files, OS and system work in Python (works the same on Windows, no bash needed)
- [x] `files` tool: bulk rename with preview + undo, organise by type/date (photos by EXIF date), duplicates
      by hash, large/old files, folder size tree, checksums, zip/tar/7z create and extract, copy/sync with
      progress — every destructive op previews first and logs an undo record
- [ ] `system` tool (psutil + stdlib): processes (find, kill with approval), ports in use, disk/memory/CPU,
      services, env vars, network checks (DNS, ping, port open, TLS certificate expiry), installed programs
- [ ] email and calendar files: read .eml/.msg/mbox (extract-msg), write .eml drafts, send via SMTP only with
      approval; .ics events and vCards create/read
- [ ] `serve` tool: a local web server for a folder, a built site or a generated report — live reload, LAN URL
      and a QR code for the phone, stops with the session; the web UI previews it in a panel

### 0.10.1 — databases, notebooks, APIs
- [ ] `sql` beyond DuckDB/SQLite: Postgres/MySQL/SQL Server/Oracle through SQLAlchemy, read-only by default,
      schema explorer, ER diagram, query → CSV/Excel/chart, explain plans; connections from the secrets store
- [x] notebooks: run a notebook (nbclient / papermill with parameters), summarise outputs, clear outputs,
      convert to HTML/PDF/script (nbconvert)
- [x] `http` tool: call an API with auth from secrets, explore an OpenAPI spec, HTML tables → CSV, RSS
- [x] data formats: JSON/YAML/TOML/XML/CSV convert and validate (jsonschema), pretty-print, diff

### Later — everyday and engineering helpers (things people pay for or a model can't do)
- [ ] receipts/invoices: OCR → structured fields → spreadsheet; budgets and expense summaries
- [ ] maps: geocode (geopy), distances, folium HTML maps; timezones and meeting-time finder
- [ ] exact maths and units: sympy (algebra, calculus), pint (units), statistics with scipy when installed
- [ ] engineering: dependency audit (pip-audit / npm audit), licence scan, SBOM, code metrics (radon),
      profiling (cProfile / py-spy), JWT decode, cron explain, load test smoke (httpx)
- [ ] offline translation of text and documents (argos-translate) — no tokens, no cloud
- [ ] study aids: flashcards and quizzes → Anki decks (genanki), printable worksheets
- [ ] publish from Markdown: static website, e-book (EPUB), printable booklet — then `serve` it
- [ ] dashboards: an interactive HTML dashboard (plotly offline) from a spreadsheet, served locally
- [ ] printables: barcodes, QR codes, labels, name badges, certificates from a CSV
- [ ] protect a file: encrypt/decrypt with a password (cryptography), secure delete
- [x] website: "built in — no model needed" section on hexiel.tech showing what hexiel does in Python itself
