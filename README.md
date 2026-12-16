# Headroom

Headroom stretches my $20/month Claude Pro plan. Claude Code runs the main session, and Headroom gives it a pool of free compute to hand side work to: [Lyra](https://github.com/vignesh-nagarajan-vn/Lyra-Server), the home GPU server I'm building, plus a few model APIs' free tiers. Claude decides what to offload, Headroom sends each request to a provider with free quota left, and a dashboard shows how far the pool stretches the plan, in dollars. When my 5-hour limit runs out, the main session pauses, but jobs already queued in Headroom keep running, so their results are waiting when the limit resets. It's the same idea as my [claude-workflow-skills](https://github.com/vignesh-nagarajan-vn/claude-workflow-skills): don't spend Claude's tokens on work that doesn't need Claude.

- **Naming:** headroom is the space left under a limit, which is what this buys under Claude's 5-hour cap.
- **Criteria:** $0 on top of what I already pay; Claude stays the driver; light (one process, one config, five dependencies); private code stays private; visible (dashboard and status line).
- **Status:** running on my laptop with live keys for Gemini, Groq, OpenRouter and NVIDIA, plus 63 tests against a mock provider that need no network or keys. Lyra joins as a provider once it's built in January 2027.

<details>
<summary><b>Problems I Faced, and What I Did</b></summary>

**The free tiers had moved.** I planned on seven free providers. I checked each one's docs on 2026-12-16. GitHub Models was retired in July 2026, Mistral's free mode no longer includes API access, Cerebras only gives 30 days of trial credits, Groq's free plan is down to 100 requests a day per model, and Google no longer publishes free limits for its text models. I dropped GitHub Models, Mistral and Cerebras, and dated every limit in the example config. The limits Google doesn't publish are marked as a cautious start to correct from the AI Studio page.

**Anthropic doesn't publish the Pro limit.** I wanted "% of the 5-hour window used" with no number to divide by. Claude Code's transcripts turned out to record every limit hit with the exact reset time, which pins down the real window boundaries. Headroom prices each window's usage at API rates and takes the median at recent hits as the limit. On my data, ten hits since November land between $19 and $38, seven of them at $31 to $38. When Claude Code's status line reports the real percentage, the dashboard shows that instead of the estimate.

**A calibration bug from reading 2.5 GB of transcripts.** The first scan takes about 40 seconds. My first version stored each limit hit's cost the moment it was read, so hits read before the rest of their window froze in a limit of $3.86 and the dashboard showed the window at 104%. I caught it on the dashboard and changed it to compute those costs from the data every time, with a test that scans a window in two parts.

**Free models retire without notice.** The first live `check` got HTTP 410 for all three NVIDIA models in my preset: gpt-oss-120b, Llama 3.3 70B and GLM-5.3 had reached end of life. I swapped in models from NVIDIA's free endpoint list and made `check` test every configured model, not one per provider. These reasoning models can spend their whole budget thinking and return nothing, so an empty answer now counts as a failure and the router moves on.

**Windows Application Control blocks uv's `.exe` shims.** `pytest.exe` wouldn't start on my laptop, so every command goes through `python -m`, and autostart launches the venv's `pythonw.exe` directly.

</details>

<details>
<summary><b>How It Stacks Up Against the Criteria</b></summary>

<p></p>

| Criterion | Goal | What I did |
|---|---|---|
| Free | $0 on top of Pro | Free tiers and my own server, one account each |
| Claude drives | Claude picks the work | MCP tools Claude calls; no proxy, no login reuse |
| Light | Few moving parts | One process, one TOML file, five dependencies |
| Private | No private code leaks | Only Lyra sees private input; secrets redacted |
| Visible | I see what it's doing | A dashboard plus a one-line Claude status line |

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

- **Tools:** `ask` for short answers, `digest` for questions about files Headroom reads itself, `map` for one prompt over a list, `submit` for longer jobs, `status`/`result`/`cancel` to follow them, and `pool` to see what's free.
- **Routing:** each task class (`quick`, `bulk`, `long`, `code`) lists targets in order. The router takes the first with quota left that fits the input and privacy level. A 429 or repeated 5xx cools a provider down.
- **Privacy:** every provider is called through one OpenAI-compatible client. Only `private_ok` providers (Lyra) see private requests. The rest get a copy with keys, tokens and private key blocks masked.
- **Storage:** every request is logged as it finishes to a SQLite database in your user folder, outside the repo, so the history stays on your machine and is never pushed. Prompts aren't logged.
- **Value:** Claude Code's transcripts give its usage at API prices. A pool call is worth what Claude would have spent doing the work itself, minus the tool call and result, priced at Sonnet. Both are labeled estimates.

## Why not OmniRoute

OmniRoute is built to put any coding tool onto hundreds of providers, even replacing Claude. I want Claude to stay the driver and only hand off side work, so Headroom is a small MCP pool Claude calls on purpose: a few providers, one process, and accounting tuned to a $20 Pro plan and my own GPU server. LiteLLM isn't the answer either, since Lyra already runs it as its gateway, and Headroom treats that gateway as just one provider.

## Install

Runs on Windows 11, macOS or Linux with [uv](https://docs.astral.sh/uv/) and Python 3.12. The [setup guide](docs/setup.md) covers each.

```
git clone https://github.com/vignesh-nagarajan-vn/Headroom
cd Headroom
uv sync                                     # install into .venv
uv run python -m headroom init              # config, secrets file and token; prints the setx line
```

Add your free API keys to `secrets.env` in the folder `init` printed (`%APPDATA%\Headroom` on Windows), then:

```
uv run python -m headroom autostart on      # start at logon with no console window (Windows)
uv run python -m headroom check             # validate the config and ping every model
```

Last, inside Claude Code, install the plugin that adds the tools and the skill:

```
/plugin marketplace add vignesh-nagarajan-vn/Headroom
/plugin install headroom@headroom
```

Once the server is running, the dashboard is at http://127.0.0.1:8420 on this machine.

## Docs

- [Design](docs/design.md): the choices behind Headroom, what each one costs, and what was left out.
- [Setup](docs/setup.md): running Headroom on your own machine, from free keys to autostart.

## Repo Roadmap

```
Headroom/
├── README.md               this page: what Headroom is, how it works, how to install it
├── CLAUDE.md               working notes for Claude Code: rules, decisions, open work, file map
├── headroom.example.toml   the config: providers with checked free limits, task classes, prices
├── .claude-plugin/         plugin marketplace, so Claude Code can install headroom from this repo
├── plugin/                 the plugin: MCP connection and the headroom-delegate skill
├── docs/                   design notes and a setup guide for your own machine
├── src/headroom/           the server: tools, router, quota, jobs, usage, value, dashboard
└── tests/                  tests against a mock provider and a scrubbed real transcript
```
