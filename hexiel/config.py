"""Configuration loading and defaults for hexiel."""

import dataclasses
import os
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def home_config_dir() -> Path:
    return Path(os.environ.get("HEXIEL_HOME", Path.home() / ".config" / "hexiel"))


def home_data_dir() -> Path:
    return Path(os.environ.get("HEXIEL_DATA", Path.home() / ".local" / "share" / "hexiel"))


def memory_dir() -> Path:
    return home_data_dir() / "memory"


def skills_dirs() -> list[Path]:
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    dirs = [home_data_dir() / "skills"]
    # compat with existing Claude Code and OpenAI Codex/ChatGPT skills so nothing has to be copied over
    dirs.append(Path.home() / ".claude" / "skills")
    dirs.append(Path.home() / ".agents" / "skills")
    dirs.append(codex_home / "skills")
    dirs.append(Path.cwd() / ".hexiel" / "skills")
    dirs.append(Path.cwd() / ".claude" / "skills")
    dirs.append(Path.cwd() / ".agents" / "skills")
    dirs.append(Path.cwd() / ".codex" / "skills")
    return dirs


CONFIG_FILE = home_config_dir() / "config.toml"
OLLAMA_HOST = "http://localhost:11434"


def list_ollama_models(base_url: str = "") -> list[str]:
    """Live model inventory from an Ollama server (local or cloud-backed)."""
    import httpx
    root = (base_url or OLLAMA_HOST).removesuffix("/v1").removesuffix("/")
    try:
        resp = httpx.get(f"{root}/api/tags", timeout=10)
        return sorted(m["name"] for m in resp.json().get("models", []))
    except (httpx.HTTPError, ValueError):
        return []

DEFAULT_CONFIG = '''\
# hexiel configuration. Profiles live under [models.*]; pick one with /model NAME
# or `hexiel --model NAME`. "default" selects the boot model.

default = "glm-flash"

[settings]
auto_approve = false        # false = ask first | "except-commits" = auto-approve all but git/svn commits | true = everything
compact_threshold = 0.82    # auto-compact when the prompt reaches this share of the context window
request_timeout = 900       # seconds per provider request
search_backend = "duckduckgo"   # "duckduckgo" (no key) or "searxng"
searxng_url = ""            # e.g. http://localhost:8888 when search_backend = "searxng"
# cloud_cooldown_minutes = 60  # a cloud account that can't answer (rejected key, no credits, monthly limit, budget stop) is skipped this long — /accounts

# video_provider = "auto"     # AI clips (video op=generate): "deepinfra" | "gemini" | "auto" (first with a key)
# video_model = ""            # e.g. "Lightricks/LTX-2.3-Fast", "google/veo-3.1-fast", "gemini-omni-1.2-flash"
# tts = "auto"                # voice-over in made videos: auto (local piper/say/espeak) | openai | deepinfra | none
# tts_voice = ""              # e.g. a piper voice name, "marin" (openai), "af_bella" (deepinfra Kokoro)

# Agent mode: the main model plans and hands focused jobs to subagents (explore, edit, run, research, media).
# agent_mode = "orchestrate"  # "orchestrate" (default) | "solo" = the main model does everything itself; /mode switches
# subagent_profile = ""       # model for subagents ("" = the main model); a cheaper one saves money
# subagent_profiles = { explore = "glm-flash", edit = "anthropic-sonnet" }   # per role; roles not listed use subagent_profile
# max_subagents = 4           # subagents running at once; more wait for a slot

# compact_profile = "anthropic-sonnet"   # who writes compaction summaries: a fast cloud model takes seconds, a slow local one many minutes

# Per-tool models: a small, fast model reads big outputs for the main one (digest_min_chars is the size that triggers it).
# The main model can ask for the raw text with full=true. Tools that write (write, edit, bash) always use the main model;
# for planning set planner_profile below.
# [tool_models]
# read = "small-local"
# grep = "small-local"
# web_fetch = "small-local"
# search = "strong-local"       # alias for web_search
# digest_min_chars = 3000       # (in [settings]) smaller outputs are never summarised
# digest_timeout = 90           # (in [settings]) seconds a tool model gets; slower than that and the raw output is used

# Big tasks: a strong model plans, a cheaper (e.g. local) model does the work. See /delegate.
# cloud_fallback_profile = "glm-flash"   # cloud tasks only (plans, advice, compaction summaries): used when the planner/summary model fails or is limited
# planner_profile = "kimi"      # model that writes the plan ("" = fallback_profile, else the current model)
# workers = "auto"             # steps run at once when independent: "auto" = every core but one, or a number (1 = one at a time)
# test_commands = []            # extra regexes marking a command as a test run, e.g. ["^./ci/run-suite"] (pytest, jest, go test, cargo test... are recognised already)
# worker_fallback_profile = ""  # used for a step while the worker is busy (e.g. a slow local model serving another session)
# executor_profile = ""         # model that does each task ("" = the current model)
# auto_delegate = "ask"         # "off" | "ask" (offer to delegate big requests) | "auto"
# delegate_approval = true      # show the plan and wait for a yes before running it
# delegate_retries = 2          # fix attempts per task before escalating it to the planner model
# escalate_mode = "auto"        # when the working model is struggling the planner model takes over for a few steps: "auto" | "off"
# consult_mode = "auto"         # ask the planner model for advice when stuck: "auto" | "tool" (only if the model asks) | "off"
# delegate_review = "auto"      # the planner reviews the finished diff and fixes problems: "auto" | "always" | "off"
# error_reports = "account"     # send hexiel's own errors (scrubbed of paths and secrets) for tracking: "account" (signed in to Hexiel Remote) | "all" (anyone, to the public queue at hexiel.tech/support) | "off"
# remote_control = "off"        # every open hexiel window connects to remote.hexiel.tech by itself: "auto" | "off" (type /remote-control in a window to connect just that one)
# image_provider = "auto"     # image op=generate: "auto" (a running ComfyUI, then the first API key set) | "comfyui" | "openai" | "gemini" | "openrouter" | "deepinfra"
# image_model = ""            # that provider's model id ("" = hexiel's default for it)
# comfyui_url = "http://127.0.0.1:8188"
# comfyui_checkpoint = ""     # "" = the first checkpoint ComfyUI lists
# comfyui_workflow = ""       # your own workflow (ComfyUI "Export (API)" JSON) with {{prompt}} {{negative}} {{seed}} {{width}} {{height}}
# image op=design (best of 4, judged): [tool_models] image_prompt = a fast text model, image_judge = a vision model;
# [image_routes] picks the model per kind: logo = "…" (any provider) or [image_routes.deepinfra] logo = "…";
# also candidates = 4, threshold = 7.0 (a lower best score gets one refinement round)
# redact_secrets = "full"       # mask credentials (API keys, tokens, passwords) in what YOU see — the chat view, the web UI and an exported /share — while the model still reads the real values (so it can read a .env or pass a password to sudo) | "off" = show everything as-is
# Persistent environments (the henv tool: Linux containers and Windows 11 VMs via dockur/windows).
# henv_idle_minutes = 30       # auto-stop running envs idle this long; 0 disables (pinned/busy/connected skipped)
# henv_remote_host = ""        # SSH host (Linux + Docker + /dev/kvm) for Windows VMs from macOS or hosts without KVM, e.g. "josh@build-linux"
# henv_max_disk_gb = 64        # largest disk a Windows VM may request (and its default)
# henv_max_count = 3           # most saved environments at once
# henv_windows_image = "dockurr/windows:6.06"  # pinned Windows VM image (dockur/windows)

[models.glm-flash]
provider = "openai"         # "openai" = any OpenAI-compatible /chat/completions endpoint
base_url = "http://localhost:11434/v1"
model = "glm-5.3-flash:cloud"
context_window = 200000     # tokens before auto-compaction kicks in
max_output_tokens = 16384
# fallbacks = ["kimi"]      # other profiles to try, in order, when this one is unreachable or hits its usage limit

[models.kimi]
provider = "openai"
base_url = "http://localhost:11434/v1"
model = "kimi-k2.7-code:cloud"
context_window = 262144
max_output_tokens = 16384

[models.anthropic]
provider = "anthropic"
model = "claude-opus-5-5"
api_key_env = "ANTHROPIC_API_KEY"
context_window = 200000
max_output_tokens = 16384

[models.anthropic-sonnet]
provider = "anthropic"
model = "claude-sonnet-5-5"
api_key_env = "ANTHROPIC_API_KEY"
context_window = 200000
max_output_tokens = 16384

# ---- more big-model presets (fill in the key env var / base_url you have) ----

[models.openai]
provider = "openai"
base_url = "https://api.openai.com/v1"
model = "gpt-5.2"
api_key_env = "OPENAI_API_KEY"
context_window = 400000
max_output_tokens = 16384

[models.gemini]
provider = "openai"         # Gemini speaks the OpenAI-compatible protocol
base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
model = "gemini-2.5-pro"
api_key_env = "GEMINI_API_KEY"
context_window = 1000000
max_output_tokens = 16384

[models.xai]
provider = "openai"
base_url = "https://api.x.ai/v1"
model = "grok-4"
api_key_env = "XAI_API_KEY"
context_window = 256000
max_output_tokens = 16384

[models.openrouter]
provider = "openai"         # hundreds of models behind one key
base_url = "https://openrouter.ai/api/v1"
model = "anthropic/claude-opus-4.5"
api_key_env = "OPENROUTER_API_KEY"
context_window = 200000
max_output_tokens = 16384

[models.deepseek]
provider = "openai"
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"
context_window = 128000
max_output_tokens = 16384
'''


@dataclass
class ModelConfig:
    name: str
    provider: str
    model: str
    base_url: str = ""
    api_key_env: str = ""
    context_window: int = 200_000
    input_window: int = 0             # optional input-only cap (separate from the total context window); 0 = context_window
    max_output_tokens: int = 16_384
    extra_body: dict = field(default_factory=dict)
    echo_reasoning: bool = False     # send reasoning back as reasoning_content (DeepSeek, Together, Kimi)
    max_tokens_param: str = ""       # "" = auto (max_completion_tokens for OpenAI/Azure, else max_tokens)
    fallbacks: tuple[str, ...] = ()  # profiles tried in order when this model is unreachable or over its limit
    compact_threshold: float = 0.0   # this model's own auto-compact point (share of its window); 0 = use [settings] compact_threshold
    keep_alive: str = "1h"           # local Ollama only: keep the model resident this long after the last use ("-1" forever); a reload after idle costs 30–120s on modest hardware
    num_ctx: int = 0                 # local Ollama only: pin the context size (Ollama's default is small and a changed context throws its prefix cache away); 0 = leave the server default
    billing: str = ""                # the bill it is paid from, for spend tracking: "" = worked out (spend.py), "none" = free
    alt_base_urls: tuple[str, ...] = ()   # other addresses of the same server (e.g. its Tailscale name away from home): the first that answers is used
    vision: str = ""                 # "" = guessed from the model id (vision.py), "yes"/"no" to say; a text-only model gets images described

    def compact_share(self, default: float) -> float:
        """Share of the window that triggers compaction: the profile's own value, else the global default."""
        return self.compact_threshold if 0 < self.compact_threshold <= 1 else default

    def __post_init__(self):
        # accept "name" as well as ["name", "name2"]
        if isinstance(self.fallbacks, str):
            self.fallbacks = (self.fallbacks,)
        elif isinstance(self.fallbacks, list):
            self.fallbacks = tuple(self.fallbacks)
        if isinstance(self.alt_base_urls, str):
            self.alt_base_urls = (self.alt_base_urls,)
        elif isinstance(self.alt_base_urls, list):
            self.alt_base_urls = tuple(self.alt_base_urls)


@dataclass
class Settings:
    auto_approve: bool = False        # run edits and commands without asking (see guard_commits)
    guard_commits: bool = False       # with auto_approve: still ask before anything that commits/pushes (git, svn)
    compact_threshold: float = 0.82
    compact_buffer: str = ""          # optional room kept free before compaction: "20%" or tokens; "" = use compact_threshold
    compaction_engine: str = "auto"   # "auto" = deterministic Python first then AI summary if still needed; "python" = never call a model; "ai" = summary only
    background_compaction: bool = True  # precompute a summary in the background near the threshold so compaction does not wait
    compact_profile: str = ""         # model that writes compaction summaries ("" = the current model); a fast cloud model avoids long waits
    request_timeout: int = 900
    search_backend: str = "duckduckgo"
    searxng_url: str = ""
    auto_resume: bool = True          # wait out rate limits and continue automatically
    mcp_defer: str = "auto"           # MCP tool schemas: "auto" = leave them out of the prompt and let the model find tools with mcp_search once they pass mcp_defer_tokens; "on" = always; "off" = send every schema every request
    mask_old_results: str = "off"     # "on" = replace old, large tool results with a one-line stub (hexiel --audit shows the saving); "off" = keep everything
    auto_update: str = "on"           # "on" = install new releases and restart into them while idle; "off" = only say so
    mask_keep: int = 10               # mask_old_results: requests a result stays in full before it can be masked
    mcp_defer_tokens: int = 3000      # mcp_defer = "auto": defer MCP tools once their schemas together are about this many tokens
    keep_going: bool = True           # do not end a turn while the todo list this session wrote still has open steps
    auto_resume_max_wait: int = 21600 # longest wait (s) before giving up / falling back
    fallback_profile: str = ""        # switch here when a limit won't reset soon (e.g. a local model)
    cloud_cooldown_minutes: float = 60  # a cloud account found unusable (bad key, no credits, monthly limit, budget) is skipped this long
    notify: bool = True               # desktop notification when approval is needed / long turns finish
    auto_commit: bool = False         # git-commit the files hexiel changed after each finished turn
    subagent_profile: str = ""        # model profile for `task` subagents ("" = the current model)
    agent_mode: str = "orchestrate"   # "orchestrate" = the main model plans and hands focused jobs to role subagents (orchestrate.py); "solo" = it does everything itself
    subagent_profiles: dict = field(default_factory=dict)   # role -> model profile for `task` subagents, e.g. { explore = "haiku", edit = "sonnet" }; a role not listed uses subagent_profile
    max_subagents: int = 4            # subagents running at once per chat; more wait for a free slot
    toolsets: object = "auto"         # optional tool groups: "auto" | "all" | ["data", …]
    diagnostics: str = "auto"         # "auto" surfaces pyright/tsc/vet/cargo diagnostics after edits; "off" = syntax checks only
    formatter: str = "auto"           # "auto" formats a written/edited file with the installed ruff/prettier/gofmt/rustfmt; "off" = leave as written
    sandbox: str = "off"              # "off" | "safe" (macOS seatbelt / Linux bubblewrap) | "container" (docker/podman, needs sandbox_image)
    sandbox_image: str = ""           # sandbox = "container": the image shell commands run in (e.g. "python:3.12-slim")
    henv_idle_minutes: int = 30       # auto-stop henv environments idle this long; 0 disables
    henv_max_disk_gb: int = 64        # largest disk a Windows VM may request (and the default)
    henv_max_count: int = 3           # most saved henv environments
    henv_remote_host: str = ""        # ssh host (Linux + KVM + Docker) for Windows VMs from macOS / no-KVM hosts
    henv_windows_image: str = "dockurr/windows:6.06"  # pinned Windows VM image (dockur/windows)
    planner_profile: str = ""         # /delegate: model that writes the plan ("" = fallback_profile, else the current model)
    executor_profile: str = ""        # /delegate: model that does each task ("" = the current model)
    workers: object = "auto"          # /delegate: steps run at once when independent — "auto" = every core but one, or a number
    auto_wake: bool = True            # a finished background test run/task wakes the model with its result
    test_commands: tuple = ()         # extra regexes marking a shell command as a test run (progress bar + auto-wake)
    worker_fallback_profile: str = "" # /delegate: used for a step while the worker model is busy ("" = always wait for the worker)
    router_profile: str = ""          # a small cloud model that sorts each typed message (chat/small/work/big) — "" = no router
    overflow_profile: str = ""        # while the main model is busy, chat-sized requests run here ("" = queue as usual)
    overflow_daily_tokens: int = 0    # daily cap on the router model's tokens (routing, chat answers, overflow); 0 = no cap
    auto_delegate: str = "off"        # size up each request: "off" | "ask" (offer to delegate big ones) | "auto"
    delegate_approval: bool = True    # show the plan and wait for a yes before running it
    delegate_retries: int = 2         # fix attempts per task before escalating it to the planner model
    escalate_mode: str = "auto"       # when the working model is struggling, let the planner model take over for a few steps: "auto" | "off"
    consult_mode: str = "auto"        # ask the planner model for advice: "auto" (the model may ask, and hexiel asks when it is stuck) | "tool" (only when the model asks) | "off"
    error_reports: str = "account"    # send hexiel's own errors to remote.hexiel.tech for tracking: "account" (when signed in to Hexiel Remote) | "all" (also anonymously, to the public queue) | "off"
    remote_control: str = "off"       # "auto": every open window connects to Hexiel Remote by itself (when signed in) | "off": only where you type /remote-control
    redact_secrets: str = "full"      # mask credentials in what the person sees (chat view, /share), not in what the model reads: "full" | "off"
    cloud_fallback_profile: str = ""  # cloud tasks only (plans, advice, compaction summaries): used when the cloud model fails or is limited
    tool_models: dict = field(default_factory=dict)   # [tool_models]: tool -> profile that condenses its big output (see digest.py)
    digest_min_chars: int = 3000      # tool output shorter than this is never condensed by a tool model
    digest_timeout: int = 90          # seconds a tool model gets to condense one output before hexiel uses the raw text
    spend: dict = field(default_factory=dict)         # [spend]: limits, billing cycles and prices per account (see spend.py)
    delegate_review: str = "auto"     # after a delegated run the planner model reviews the diff: "auto" (when it is a different model than the worker) | "always" | "off"
    knowledge_auto: str = "auto"      # attach matching passages from the knowledge library to each message, for the topics the project uses: "auto" | "off"
    knowledge_auto_chars: int = 1500  # at most this many characters of passages per message (~350 tokens)
    image_provider: str = "auto"      # image op=generate: "auto" | "comfyui" | "openai" | "gemini" | "openrouter" | "deepinfra"
    image_model: str = ""             # model id for image_provider ("" = hexiel's default for that provider, imagegen.DEFAULTS)
    comfyui_url: str = "http://127.0.0.1:8188"
    comfyui_checkpoint: str = ""      # "" = the first checkpoint ComfyUI lists
    comfyui_workflow: str = ""        # path to an API-format workflow JSON with {{prompt}} etc. ("" = the built-in txt2img)
    image_routes: dict = field(default_factory=dict)  # [image_routes]: image op=design model per kind (imagedesign.ROUTES)
    auto_context: str = "auto"        # a local project brief on a session's first message, and the matching slice of installed programs per message: "auto" | "off"
    video_provider: str = "auto"      # video op=generate: "auto" (first provider with a key) | "deepinfra" | "gemini"
    video_model: str = ""             # video op=generate model ("" = the provider's default, see videogen.MODELS)
    tts: str = "auto"                 # voice-over for video op=create: auto (local) | piper | espeak | say | sapi | pyttsx3 | openai | deepinfra
    tts_voice: str = ""               # that engine's voice: a piper .onnx path or name, an espeak language, an OpenAI/Kokoro voice


@dataclass
class Config:
    default_model: str
    models: dict[str, ModelConfig]
    settings: Settings
    mcp: dict = field(default_factory=dict)       # raw [mcp] table (servers)
    permissions: dict = field(default_factory=dict)   # raw [permissions] allow/ask/deny

    def model(self, name: str | None = None) -> ModelConfig:
        key = name or self.default_model
        if key not in self.models:
            raise KeyError(f"unknown model profile '{key}' (have: {', '.join(self.models)})")
        return self.models[key]


def _log_starter_creation() -> None:
    """Diagnostic trail: if a starter config ever appears over a missing file, record which process did it."""
    try:
        log = home_data_dir() / "config-creations.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        parent = ""
        try:
            parent = Path(f"/proc/{os.getppid()}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")[:300]
        except OSError:
            pass
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} ppid={os.getppid()} "
                     f"argv={' '.join(sys.argv)[:300]!r} cwd={os.getcwd()!r} parent={parent!r}\n")
    except OSError:
        pass


def _create_starter_config() -> None:
    """Write the starter config ONLY when no config exists — never replace an existing file.
    Uses an atomic hard-link (or O_EXCL fallback) so two processes starting at once cannot clobber
    one another either."""
    tmp = CONFIG_FILE.with_name(f".{CONFIG_FILE.name}.{os.getpid()}.tmp")
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(DEFAULT_CONFIG, encoding="utf-8")
        try:
            os.link(tmp, CONFIG_FILE)
            _log_starter_creation()
            return
        except FileExistsError:
            return
        except OSError:
            pass                                  # filesystem without hard links: exclusive create below
        try:
            fd = os.open(CONFIG_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(DEFAULT_CONFIG)
        _log_starter_creation()
    except OSError:
        pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load_config(model_override: str | None = None) -> Config:
    if not CONFIG_FILE.exists():
        _create_starter_config()

    raw: dict = {}
    if CONFIG_FILE.exists():
        try:
            raw = tomllib.loads(CONFIG_FILE.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise SystemExit(f"bad config {CONFIG_FILE}: {exc}")

    models: dict[str, ModelConfig] = {}
    allowed = sorted(f.name for f in dataclasses.fields(ModelConfig) if f.name != "name")
    for name, body in raw.get("models", {}).items():
        if not isinstance(body, dict):
            raise SystemExit(f"bad config {CONFIG_FILE}: [models.{name}] must be a table, e.g. [models.{name}] on its own line")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise SystemExit(f"bad config {CONFIG_FILE}: [models.{name}] has unknown setting(s): {', '.join(unknown)} "
                             f"(allowed: {', '.join(allowed)})")
        missing = [k for k in ("provider", "model") if k not in body]
        if missing:
            raise SystemExit(f"bad config {CONFIG_FILE}: [models.{name}] needs {' and '.join(missing)}")
        models[name] = ModelConfig(name=name, **body)

    settings_raw = raw.get("settings", {})
    try:
        settings = _settings_from(settings_raw)
    except (ValueError, TypeError) as exc:
        raise SystemExit(f"bad config {CONFIG_FILE}: a [settings] value has the wrong type or format ({exc})")

    default_model = model_override or raw.get("default", next(iter(models), "default"))
    if default_model not in models:
        have = ", ".join(models) or "none yet"
        if model_override:    # callers that pass ad-hoc profile names catch this and fall back to the defaults
            raise ValueError(f"--model {default_model!r} is not one of your [models.*] profiles (you have: {have})")
        raise SystemExit(f"bad config {CONFIG_FILE}: default = {default_model!r} is not one of your [models.*] profiles "
                         f"(you have: {have}). Add a [models.NAME] table — see https://hexiel.tech/config/")
    if isinstance(raw.get("spend"), dict):
        settings.spend = raw["spend"]
    if isinstance(raw.get("image_routes"), dict):
        settings.image_routes = raw["image_routes"]
    tm = raw.get("tool_models", {})
    if isinstance(tm, dict):
        settings.tool_models = {str(k): (v if isinstance(v, (dict, list)) else str(v)) for k, v in tm.items()}
    return Config(default_model=default_model, models=models, settings=settings,
                  mcp=raw.get("mcp", {}), permissions=raw.get("permissions", {}))


APPROVE_MODES = ("off", "except-commits", "all")


def parse_auto_approve(value) -> str:
    """auto_approve = false | "except-commits" | true  ->  "off" | "except-commits" | "all"."""
    if value is None or value is False:
        return "off"
    if value is True:
        return "all"
    if isinstance(value, str):
        v = value.strip().lower().replace("_", "-").replace(" ", "-")
        if v in ("off", "false", "no", "0", "ask"):
            return "off"
        if v in ("except-commits", "no-commits", "except-commit", "safe"):
            return "except-commits"
        if v in ("all", "true", "yes", "on", "1", "everything"):
            return "all"
    raise ValueError('auto_approve must be false, true or "except-commits"')


def approve_mode(auto: bool, guard: bool) -> str:
    return "off" if not auto else ("except-commits" if guard else "all")


def _settings_from(settings_raw: dict) -> "Settings":
    mode = parse_auto_approve(settings_raw.get("auto_approve", False))
    return Settings(
        auto_approve=mode != "off",
        guard_commits=mode == "except-commits",
        redact_secrets="off" if str(settings_raw.get("redact_secrets", "full")).strip().lower() == "off" else "full",  # pragma: allowlist secret
        compact_threshold=float(settings_raw.get("compact_threshold", 0.82)),
        compact_buffer=str(settings_raw.get("compact_buffer", "") or "").strip(),
        compaction_engine=(str(settings_raw.get("compaction_engine", "auto")).lower()
                           if str(settings_raw.get("compaction_engine", "auto")).lower() in ("auto", "python", "ai") else "auto"),
        background_compaction=bool(settings_raw.get("background_compaction", True)),
        compact_profile=str(settings_raw.get("compact_profile", "")),
        cloud_fallback_profile=str(settings_raw.get("cloud_fallback_profile", "")),
        digest_min_chars=max(500, int(settings_raw.get("digest_min_chars", 3000))),
        digest_timeout=max(5, int(settings_raw.get("digest_timeout", 90))),
        request_timeout=int(settings_raw.get("request_timeout", 900)),
        search_backend=str(settings_raw.get("search_backend", "duckduckgo")),
        searxng_url=str(settings_raw.get("searxng_url", "")),
        auto_resume=bool(settings_raw.get("auto_resume", True)),
        mcp_defer=str(settings_raw.get("mcp_defer", "auto")),
        mcp_defer_tokens=int(settings_raw.get("mcp_defer_tokens", 3000)),
        mask_old_results="on" if str(settings_raw.get("mask_old_results", "off")).lower() in ("on", "true", "yes", "1") else "off",
        mask_keep=max(3, int(settings_raw.get("mask_keep", 10))),
        auto_update="off" if str(settings_raw.get("auto_update", "on")).lower() in ("off", "false", "no", "0") else "on",
        keep_going=bool(settings_raw.get("keep_going", True)),
        auto_resume_max_wait=int(settings_raw.get("auto_resume_max_wait", 21600)),
        fallback_profile=str(settings_raw.get("fallback_profile", "")),
        cloud_cooldown_minutes=max(1.0, float(settings_raw.get("cloud_cooldown_minutes", 60) or 60)),
        notify=bool(settings_raw.get("notify", True)),
        auto_commit=bool(settings_raw.get("auto_commit", False)),
        subagent_profile=str(settings_raw.get("subagent_profile", "")),
        agent_mode="solo" if str(settings_raw.get("agent_mode", "orchestrate")).strip().lower() == "solo" else "orchestrate",
        subagent_profiles={str(k).strip().lower(): str(v) for k, v in (settings_raw.get("subagent_profiles") or {}).items()
                           if v} if isinstance(settings_raw.get("subagent_profiles"), dict) else {},
        max_subagents=max(1, int(settings_raw.get("max_subagents", 4))),
        toolsets=settings_raw.get("toolsets", "auto"),
        diagnostics="off" if str(settings_raw.get("diagnostics", "auto")).lower() == "off" else "auto",
        formatter="off" if str(settings_raw.get("formatter", "auto")).lower() == "off" else "auto",
        sandbox=(str(settings_raw.get("sandbox", "off")).lower()
                 if str(settings_raw.get("sandbox", "off")).lower() in ("off", "safe", "container") else "off"),
        sandbox_image=str(settings_raw.get("sandbox_image", "")),
        henv_idle_minutes=max(0, int(settings_raw.get("henv_idle_minutes", 30))),
        henv_max_disk_gb=max(16, int(settings_raw.get("henv_max_disk_gb", 64))),
        henv_max_count=max(1, int(settings_raw.get("henv_max_count", 3))),
        henv_remote_host=str(settings_raw.get("henv_remote_host", "") or "").strip(),
        henv_windows_image=str(settings_raw.get("henv_windows_image", "") or "dockurr/windows:6.06").strip(),
        planner_profile=str(settings_raw.get("planner_profile", "")),
        executor_profile=str(settings_raw.get("executor_profile", "")),
        workers=(lambda v: max(1, int(v)) if str(v).isdigit() else "auto")(settings_raw.get("workers", "auto")),
        worker_fallback_profile=str(settings_raw.get("worker_fallback_profile", "")),
        auto_wake=bool(settings_raw.get("auto_wake", True)),
        test_commands=tuple(str(p) for p in (settings_raw.get("test_commands") or []) if isinstance(p, str)),
        router_profile=str(settings_raw.get("router_profile", "")),
        overflow_profile=str(settings_raw.get("overflow_profile", "")),
        overflow_daily_tokens=max(0, int(settings_raw.get("overflow_daily_tokens", 0))),
        auto_delegate=(str(settings_raw.get("auto_delegate", "off")).lower()
                       if str(settings_raw.get("auto_delegate", "off")).lower() in ("off", "ask", "auto") else "off"),
        delegate_approval=bool(settings_raw.get("delegate_approval", True)),
        delegate_retries=max(0, int(settings_raw.get("delegate_retries", 2))),
        escalate_mode="off" if str(settings_raw.get("escalate_mode", "auto")).lower() == "off" else "auto",
        consult_mode=(str(settings_raw.get("consult_mode", "auto")).lower()
                      if str(settings_raw.get("consult_mode", "auto")).lower() in ("off", "tool", "auto") else "auto"),
        error_reports=(str(settings_raw.get("error_reports", "account")).lower()
                       if str(settings_raw.get("error_reports", "account")).lower() in ("account", "all", "off") else "account"),
        remote_control="auto" if str(settings_raw.get("remote_control", "off")).lower() in ("auto", "on", "true") else "off",
        delegate_review=(str(settings_raw.get("delegate_review", "auto")).lower()
                         if str(settings_raw.get("delegate_review", "auto")).lower() in ("off", "auto", "always") else "auto"),
        knowledge_auto="off" if str(settings_raw.get("knowledge_auto", "auto")).lower() in ("off", "false", "0") else "auto",
        knowledge_auto_chars=max(300, int(settings_raw.get("knowledge_auto_chars", 1500))),
        image_provider=str(settings_raw.get("image_provider", "auto") or "auto").strip().lower(),
        image_model=str(settings_raw.get("image_model", "") or ""),
        comfyui_url=str(settings_raw.get("comfyui_url", "") or "http://127.0.0.1:8188"),
        comfyui_checkpoint=str(settings_raw.get("comfyui_checkpoint", "") or ""),
        comfyui_workflow=str(settings_raw.get("comfyui_workflow", "") or ""),
        auto_context="off" if str(settings_raw.get("auto_context", "auto")).lower() in ("off", "false", "0") else "auto",
        video_provider=str(settings_raw.get("video_provider", "auto") or "auto").lower(),
        video_model=str(settings_raw.get("video_model", "")),
        tts=str(settings_raw.get("tts", "auto") or "auto"),
        tts_voice=str(settings_raw.get("tts_voice", "")),
    )
