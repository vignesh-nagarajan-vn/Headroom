# Headroom

Headroom stretches my $20/month Claude Pro plan. Claude Code runs the main session and hands side work, like digging through big logs or writing first drafts, to a pool of free models: the free tiers of Gemini, Groq, OpenRouter and NVIDIA, plus [Lyra](https://github.com/vignesh-nagarajan-vn/Lyra-Server), the home GPU server I'm building. Jobs already queued keep running when my 5-hour limit pauses Claude.

![Headroom dashboard showing the Claude window, pool savings, provider quotas and recent requests](docs/dashboard.png)

*The dashboard with sample data. The pool calls and savings shown are not real usage.*

<details>
<summary><b>Problems I Faced, and What I Did</b></summary>

**The free tiers had moved.** I planned on seven free providers. I checked each one's docs on 2026-12-16. GitHub Models was retired in July 2026, Mistral's free mode no longer includes API access, Cerebras only gives 30 days of trial credits, Groq's free plan is down to 100 requests a day per model, and Google no longer publishes free limits for its text models. I dropped GitHub Models, Mistral and Cerebras, and dated every limit in the example config. The limits Google doesn't publish are marked as a cautious start to correct from the AI Studio page.

**Anthropic doesn't publish the Pro limit.** I wanted "% of the 5-hour window used" with no number to divide by. Claude Code's transcripts turned out to record every limit hit with the exact reset time, which pins down the real window boundaries. Headroom prices each window's usage at API rates and takes the median at recent hits as the limit. On my data, ten hits since November land between $19 and $38, seven of them at $31 to $38. When Claude Code's status line reports the real percentage, the dashboard shows that instead of the estimate.

**A calibration bug from reading 2.5 GB of transcripts.** The first scan takes about 40 seconds. My first version stored each limit hit's cost the moment it was read, so hits read before the rest of their window froze in a limit of $3.86 and the dashboard showed the window at 104%. I caught it on the dashboard and changed it to compute those costs from the data every time, with a test that scans a window in two parts.

**Free models retire without notice.** The first live `check` got HTTP 410 for all three NVIDIA models in my preset: gpt-oss-120b, Llama 3.3 70B and GLM-5.3 had reached end of life. I swapped in models from NVIDIA's free endpoint list and made `check` test every configured model, not one per provider. These reasoning models can spend their whole budget thinking and return nothing, so an empty answer now counts as a failure and the router moves on.

**Windows Application Control blocks uv's `.exe` shims.** `pytest.exe` wouldn't start on my laptop, so every command goes through `python -m`, and autostart launches the venv's `pythonw.exe` directly.

**The plugin was installed but every connection was refused.** For two days Claude sessions loaded the plugin, yet the pool got no work. Claude's desktop app had been open since before I set Headroom's token, and Windows only gives new environment variables to programs started afterwards, so every connection was refused with a 401 that nothing on my side logged. A reboot fixed it by accident. The server now logs each refusal with the fix. The first real call after that failed too: one overloaded Gemini model had put all of Gemini on hold, so cooldowns are now per model.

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

Claude decides what to hand off, so the main session always runs on Claude. `digest` has Headroom read big files itself, `map` runs one prompt over a list, `ask` and `submit` cover short and long jobs. The router picks the first provider with quota left. Free tiers only get a copy with secrets masked, and private work waits for Lyra.

## Install

Runs on Windows 11, macOS or Linux with [uv](https://docs.astral.sh/uv/) and Python 3.12. The [setup guide](docs/setup.md) covers each.

```
git clone https://github.com/vignesh-nagarajan-vn/Headroom
cd Headroom
uv sync                                     # install into .venv
uv run python -m headroom init              # config, secrets file and token; prints the setx line
```

Run the `setx` line it prints, then quit Claude fully and reopen it, or Headroom will refuse its connection. Add your free API keys to `secrets.env` in the folder `init` printed (`%APPDATA%\Headroom` on Windows), then:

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
