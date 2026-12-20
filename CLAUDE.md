# CLAUDE.md

Agent context for Headroom. Read first every session. Last verified: 2026-12-18.

## Rules

- Commits: a subject of about 50 to 72 characters, plus a body of 1 to 3 lines when it helps. Each commit passes `ruff check` and `pytest`, updates any docs it makes stale, and is pushed to `main`.
- No Claude attribution anywhere: no `Co-Authored-By` trailer, no "Generated with" line, in commits or files. `.claude/settings.local.json` (untracked) turns it off. Check `git log -1 --format=%B` before every push.
- No clutter. Every file must earn its place: no LICENSE, CI, CONTRIBUTING, badges, example scripts or empty folders.
- No secrets, ever. The repo is public. Keys live in the secrets file in the user config dir. Only `headroom.example.toml` is committed.
- Prose (README, docs, this file, the skill, commit messages): no em dashes, no AI-tell words, no hedge stacking, no bullet bloat. Run prose-guard's linter on every Markdown file before committing it.
- README's "Problems I Faced" holds only real problems, written for future employers.
- Verify, don't recall. Provider URLs, model IDs, free limits and Claude prices change often. Check them against the provider's docs and update the `# checked YYYY-MM-DD` comment beside them.
- Windows first. Every documented command is `uv run python -m ...`: Application Control on this laptop blocks the `.exe` shims in `.venv\Scripts` (`pytest.exe`, `headroom.exe`). Paths go through `pathlib`.

## Goal

Stretch Vignesh's $20/month Claude Pro plan. Claude Code runs the main session; Headroom is a local service that gives it a pool of free compute (Lyra plus free-tier APIs) to hand side work to, through MCP tools. Claude decides what to offload; Headroom routes it, tracks every provider's free quota, and shows in a dashboard how far the pool extends the plan, in dollars. Queued jobs keep running while Claude is paused at its limit.

Headroom never sits between Claude Code and Anthropic: no proxy, no interception, no reuse of the Claude login.

## Architecture

One Python package, one process, one config, one SQLite database. Design and trade-offs: [docs/design.md](docs/design.md).

- Server binds `127.0.0.1:8420`: MCP at `/mcp`, dashboard at `/`, JSON API under `/api`. Host must be `127.0.0.1` or `localhost`; cross-origin state-changing requests are refused; `/mcp` and state-changing `/api` calls need the bearer token (`HEADROOM_TOKEN`).
- Home: `%APPDATA%\Headroom` (`~/.config/headroom` elsewhere, `HEADROOM_HOME` wins) holds the config, secrets, SQLite database and log.
- Providers are config only: one OpenAI-compatible client. The router walks a task class's targets (`quick`, `bulk`, `long`, `code`) and takes the first that is enabled, private-ok if needed, fits the context, has a key, isn't cooling down and has quota.
- The `requests` table is both the dashboard log and the quota counters. `calls` records what each tool call cost Claude, for the value math.
- Most pool models reason: an empty answer is a failure (logged 422) and falls through. `check` pings every model, since free models retire without notice (NVIDIA's gpt-oss, Llama 3.3 and GLM-5.3 did).
- Claude usage comes from `~/.claude/projects/**/*.jsonl` (or `CLAUDE_CONFIG_DIR`), read incrementally by byte offset.
- Cooldowns are per model; only an unreachable host cools the whole provider.
- Claude must be fully quit and reopened after `HEADROOM_TOKEN` is set, or `/mcp` refuses it (`refused POST /mcp` in `headroom.log`).

## Commands

```
uv sync
uv run python -m pytest -q
uv run ruff check .
uv run python -m headroom init      # config, secrets.env, token
uv run python -m headroom serve
uv run python -m headroom check     # validate config, ping every model of each provider
uv run python -m headroom autostart on|off
```

Tests need no network or keys: providers are an `httpx.MockTransport` (`tests/conftest.py`), transcripts a scrubbed real sample. For a throwaway server, set `HEADROOM_HOME` to a scratch folder and run `init --statusline no` there.

## Decisions

- MCP tools Claude calls on purpose, not a proxy. Single-shot text calls, not agents on free models: free tiers allow 50 to a few hundred requests a day.
- `digest` reads files itself so Claude never pays to read them. Paths absolute and under `allowed_roots`; secrets-named files never read; byte cap; map-reduce above the target's context, tokens-per-minute or 100K.
- Only `private_ok` providers (Lyra) see private requests. Everything else gets a redacted copy. One account per provider, documented in the example config.
- Window "% used" = block cost at API prices / median block cost at the last five limit samples, one sample per block (the newest), so repeated button presses can't outvote real limit hits. Limit messages (`usage_limit_reached` with `resetsAt`) pin block boundaries. Status line `rate_limits` win while fresh. Sample costs are computed live, never stored.
- Value is priced at Sonnet 5.5 to stay conservative. Prices include 1-hour cache writes, since transcripts split them out.
- Dashboard routing changes are SQLite overrides; the TOML is never rewritten.
- Autostart is a per-user Task Scheduler entry from XML: no admin, no 72-hour limit, runs on battery.
- Presets checked 2026-12-16: GitHub Models (retired 2026-07-30) and Mistral (free mode has no API) left out; Cerebras left out (trial credits only); Gemini text limits unpublished, so the config has cautious guesses; NVIDIA's 40 rpm is from its forum.

## Open work

- Keys for Gemini, Groq, OpenRouter and NVIDIA are set (2026-12-16) and `check` passes. Correct Gemini's limits from https://aistudio.google.com/rate-limit.
- Enable Lyra when it's built (January 2027); confirm model names and context on its gateway.
- Check that the status line JSON on this Claude Code version carries `rate_limits` once a session is running.

## Repo map

Every tracked file. Update this tree when files are added, moved or removed.

```
Headroom/
├── README.md                    public overview
├── CLAUDE.md                    this file
├── .gitignore
├── headroom.example.toml        config template: providers, classes, prices (checked dates)
├── pyproject.toml               deps: mcp, httpx, starlette, uvicorn, jsonschema (+ tzdata on Windows)
├── uv.lock
├── .claude-plugin/
│   └── marketplace.json         plugin marketplace; must stay at the root
├── plugin/
│   ├── .claude-plugin/plugin.json
│   ├── .mcp.json                HTTP MCP at 127.0.0.1:8420 with ${HEADROOM_TOKEN}
│   ├── hooks/hooks.json         SessionStart reminder to offload by default
│   └── skills/headroom-delegate/SKILL.md
├── docs/
│   ├── dashboard.png            README screenshot, sample data
│   ├── design.md                design choices and trade-offs
│   └── setup.md                 running Headroom on someone else's machine
├── src/headroom/
│   ├── __init__.py
│   ├── __main__.py              routes `statusline` before importing anything heavy
│   ├── cli.py                   init, serve, check, autostart
│   ├── config.py                headroom.toml + secrets.env, home dir, daily resets
│   ├── providers.py             the one OpenAI-compatible client, ProviderError
│   ├── quota.py                 limits, rolling windows, live headers, cooldowns
│   ├── privacy.py               redactor, blocked file names, path checks
│   ├── router.py                target selection, fallback, structured output, pool state
│   ├── store.py                 SQLite schema and helpers
│   ├── digest.py                file gathering, chunking, map-reduce
│   ├── jobs.py                  persistent job queue and worker loop
│   ├── tools.py                 the eight tools and per-call accounting
│   ├── usage.py                 transcript scanner, 5-hour blocks, calibration
│   ├── value.py                 API pricing, Pro value, Headroom value
│   ├── server.py                Starlette app, MCP server, Guard middleware, serve()
│   ├── api.py                   dashboard JSON API and routing overrides
│   ├── statusline.py            stdlib-only status line command
│   ├── dashboard.html           the dashboard: inline CSS and JS, no build
│   └── fonts/                   Overpass and Overpass Mono woff2, OFL.txt (served at /fonts)
└── tests/
    ├── conftest.py              example config fixture, MockProvider
    ├── fixtures/transcript.jsonl  scrubbed real transcript ending in a limit hit
    ├── test_config_cli.py
    ├── test_router.py
    ├── test_tools_server.py
    ├── test_usage_value.py
    ├── test_api.py
    └── test_integration.py      status line, skill tool names, plugin files, autostart XML
```
