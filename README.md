# Headroom

Headroom stretches my $20/month Claude Pro plan. Claude Code keeps running the main session, and Headroom gives it a pool of free compute to hand side work to: [Lyra](https://github.com/vignesh-nagarajan-vn/Lyra-Server), the home GPU server I'm building, plus the free tiers of a few model APIs. Claude decides what to offload, Headroom sends each request to a provider with free quota left, and a dashboard shows how far the pool stretches the plan, in dollars. When my 5-hour limit runs out, the main session pauses as usual, but jobs already queued in Headroom keep running, so their results are waiting when the limit resets. It's the same idea as my [claude-workflow-skills](https://github.com/vignesh-nagarajan-vn/claude-workflow-skills): don't spend Claude's tokens on work that doesn't need Claude.

- **Naming:** headroom is the space left under a limit.
- **Criteria:** $0 on top of what I already pay; Claude stays the driver; light (one process, one config, five dependencies); private code stays private; visible (dashboard and status line).
- **Status:** built and tested against a mock provider (62 tests, no network or keys needed). No free provider has been called live yet, because I haven't set up any keys. Lyra joins as a provider once it's built in January 2027.

<details>
<summary><b>Problems I Faced, and What I Did</b></summary>

**The free tiers had moved.** I planned on seven free providers. I checked each against its own docs on 2026-12-16. GitHub Models was retired in July 2026, Mistral's free mode no longer includes API access, Cerebras only gives 30 days of trial credits, Groq's free plan is down to 100 requests a day per model, and Google no longer publishes free limits for its text models. I dropped GitHub Models and Mistral, shipped Cerebras switched off, and dated every limit in the example config. The limits Google doesn't publish are marked as a cautious start to correct from the AI Studio page.

**Anthropic doesn't publish the Pro limit.** I wanted "% of the 5-hour window used" with no number to divide by. Claude Code's transcripts turned out to record every limit hit with the exact reset time, which pins down the real window boundaries. Headroom prices each window's usage at API rates and takes the median at recent hits as the limit. On my data, ten hits since November land between $19 and $38, seven of them at $31 to $38. When Claude Code's status line reports real percentages, those win.

**A calibration bug from reading 2.5 GB of transcripts.** The first scan takes about 40 seconds. My first version stored each limit hit's cost the moment it was read, so hits read before the rest of their window froze in a limit of $3.86 and the dashboard showed the window at 104%. I caught it on the dashboard and changed it to compute those costs from the data every time, with a test that scans a window in two parts.

**Windows Application Control blocks uv's `.exe` shims.** `pytest.exe` wouldn't start on my laptop, so every command goes through `python -m`, and autostart launches the venv's `pythonw.exe` directly.

</details>

<details>
<summary><b>How It Stacks Up Against the Criteria</b></summary>

<p></p>

| Criterion | Goal | What I did |
|---|---|---|
| Free | $0 on top of Pro | Only free tiers and my own server. Cerebras, which is trial credits only, ships switched off. One account per provider, so no terms are broken. |
| Claude drives | Claude keeps the main session and chooses what to offload | Headroom is a set of MCP tools Claude calls on purpose. It never sits between Claude Code and Anthropic. |
| Light | One process, one config, few dependencies | One Python process, one TOML file, one SQLite database. `mcp`, `httpx`, `starlette`, `uvicorn` and `jsonschema`. The dashboard is one static HTML file. |
| Private | Private code never reaches a free tier | Requests are open or private, and only Lyra is trusted with private ones. Configured private paths force it. Secrets are redacted before any cloud call, and `digest` never reads key or env files. |
| Visible | I can see what it's doing and what it's worth | A dashboard with the Claude window, quota per provider, dollar value and a request log, plus a one-line status line in Claude Code. |

</details>

## How It Works

```mermaid
flowchart LR
    CC["Claude Code<br/>headroom plugin: tools, skill, status line"]
    subgraph H["Headroom (127.0.0.1:8420, one process)"]
        T["MCP tools<br/>ask, digest, map, submit, pool"]
        J["Job queue<br/>SQLite"]
        R["Router<br/>task classes, privacy, redactor"]
        Q["Quota<br/>limits, rate-limit headers, cooldowns"]
        U["Usage and value<br/>Claude transcripts"]
        D["Dashboard and API"]
    end
    L["Lyra<br/>LiteLLM gateway, trusted"]
    F["Free tiers<br/>Gemini, Groq, OpenRouter, NVIDIA"]
    CC <--> T
    T --> J
    T --> R
    J --> R
    R <--> Q
    R --> L
    R --> F
    U --> D
    Q --> D
```

- **Tools:** `ask` for short answers, `digest` for questions about local files Headroom reads itself, `map` for one prompt over many items, `submit` for longer jobs, `status`/`result`/`cancel` to follow them, and `pool` for what's available.
- **Routing:** each task class (`quick`, `bulk`, `long`, `code`) lists targets in order. The router takes the first one with quota left that fits the input and its privacy level. A 429 or repeated 5xx cools a provider down, and the request falls through.
- **Privacy:** every provider is called through one OpenAI-compatible client. Only `private_ok` providers (Lyra) see private requests. The rest get a copy with keys, tokens and private key blocks masked.
- **Value:** Claude Code's transcripts give its usage at API prices. A pool call is worth what Claude would have spent doing the work itself, minus the tool call and result, priced at Sonnet. Both are labeled estimates.

## Why not OmniRoute

OmniRoute is built to put any coding tool onto hundreds of providers, including in place of Claude itself. I want Claude to stay the driver and only hand off side work, so Headroom is a small MCP pool Claude calls on purpose: a few providers, one process, and accounting tuned to a $20 Pro plan and my own GPU server. LiteLLM isn't the answer either, since Lyra already runs it as its gateway, and Headroom treats that gateway as one provider instead of replacing it.

## Install

Needs Windows 11, macOS or Linux with [uv](https://docs.astral.sh/uv/) and Python 3.12.

```
git clone https://github.com/vignesh-nagarajan-vn/Headroom
cd Headroom
uv sync                                     # install into .venv
uv run python -m headroom init              # config, secrets file and token; prints the setx line
```

Add your free API keys to `secrets.env` in the folder `init` printed (`%APPDATA%\Headroom` on Windows), then:

```
uv run python -m headroom autostart on      # start at logon with no console window (Windows)
uv run python -m headroom check             # validate the config and ping each provider
```

In Claude Code:

```
/plugin marketplace add vignesh-nagarajan-vn/Headroom
/plugin install headroom@headroom
```

The dashboard is at http://127.0.0.1:8420.

## Docs

The design choices and their trade-offs are in [docs/design.md](docs/design.md).

## Repo Roadmap

```
Headroom/
├── README.md               this page: what Headroom is, how it works, how to install it
├── CLAUDE.md               working notes for Claude Code: rules, decisions, open work, file map
├── headroom.example.toml   the config: providers with checked free limits, task classes, prices
├── .claude-plugin/         plugin marketplace, so Claude Code can install headroom from this repo
├── plugin/                 the plugin: MCP connection and the headroom-delegate skill
├── docs/                   design notes
├── src/headroom/           the server: tools, router, quota, jobs, usage, value, dashboard
└── tests/                  tests against a mock provider and a scrubbed real transcript
```
