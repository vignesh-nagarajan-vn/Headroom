# Headroom design

Headroom is a small local service that gives Claude Code a pool of free compute for side work. This page explains the choices behind it and what each one costs.

## MCP tools, not a proxy

The obvious way to "add free models to Claude Code" is a proxy in front of it that swaps in cheaper models. Headroom doesn't do that, for two reasons.

First, Claude Code's subscription traffic stays untouched. Headroom never sees, proxies or reuses my Claude login, so there is nothing about it that a change on Anthropic's side can break, and no question of whether it's allowed.

Second, the choice of what to offload stays with the model that has the context. A proxy has to guess which requests are safe to downgrade from the outside. Claude, calling tools on purpose, knows that "summarize this 40 MB log for one error" is mechanical and that "decide how to restructure this module" is not. The `headroom-delegate` skill spells out that split, and Claude checks what comes back.

The cost is that nothing is offloaded unless Claude decides to. That's the intended trade: a pool that only takes work it can do well.

## Text in, text out, not free coding agents

Each tool sends a prompt and gets text back. Headroom doesn't run coding agents on the free models. Free tiers allow tens to hundreds of requests a day (Groq's free plan is 100 a day per model, OpenRouter's free models 50), and an agent loop spends 10 to 50 requests on one task. A day's quota would buy a handful of agent runs of uncertain quality. Spent on single-shot calls, the same quota buys hundreds of summaries, extractions and first-pass reviews.

## Why `digest` reads local files

The savings come from Claude not reading the input. If Claude reads a 200K-token log and pastes it into a tool call, it has already paid for the expensive part, and the pool only saves the answer. `digest` takes absolute paths and globs instead, and Headroom reads the files on this laptop itself. Claude spends about a hundred tokens on the call and a few hundred reading the answer.

Rules on what `digest` may read:

- Paths must be absolute and under the configured `allowed_roots`, checked after resolving symlinks.
- Files named like secrets (`.env*`, `*.pem`, `*.key`, `id_*`, `*credentials*`, `*secret*`) are never read, wherever they are. They show up as skipped with the reason.
- A hard cap on total bytes per call (2 MB by default). Binary files are skipped.
- Anything under a configured private path makes the whole request private.

Inputs that don't fit one request are map-reduced. Files are packed into chunks on line boundaries, each labeled with its file name and starting line. Each chunk is boiled down to notes on the question (map), and the question is answered from the notes (reduce). If the notes are still too big, it repeats, up to three levels. Chunk size follows the first usable target in the class: its context window, its tokens-per-minute limit, and a 100K ceiling, since small models read a huge context poorly even when they accept it.

## Routing, quota and cooldowns

Every provider is reached through the OpenAI-compatible chat completions API, so there is one HTTP client and a provider is a few lines of config: base URL, key name, models with context sizes, and limits.

Task classes (`quick`, `bulk`, `long`, `code`) are ordered lists of `provider:model` targets. The router walks the list and takes the first target that:

1. is enabled (config, or a dashboard override),
2. is allowed for the request's privacy level,
3. fits the input plus room for the answer in its context window,
4. has a key,
5. isn't cooling down and has quota left for the estimated tokens (characters / 4).

Quota comes from three places. Limits in the config (requests and tokens per minute and per day, at the provider or model level), local counters from Headroom's own request log in SQLite, and live `x-ratelimit-*` headers where a provider sends them. Per-minute limits use a rolling 60-second window. Daily limits reset at a configured time: UTC midnight by default, midnight Pacific for Gemini. A live header saying zero requests or too few tokens remain blocks the target until its reset time.

A 429 puts that model in cooldown for its `Retry-After`, or with exponential backoff (15 s doubling to 15 minutes) when there is none or when it keeps failing. One 5xx is treated as a blip, two in a row as a cooldown. Cooldowns are per model because free models get overloaded one at a time. An unreachable provider, like Lyra when it's off, cools down as a whole and shows as "unreachable". A failure falls through to the next target. When nothing is left, a sync call returns "pool exhausted, resets at ..." and a queued job goes back to the queue with that time as its earliest start. A sync call waits out a per-minute gap of up to 75 seconds rather than failing.

Requests that a provider refused (429) or never received don't count against its quota.

## Privacy and the redactor

Every request is `open` or `private`. Each provider has `private_ok`, true only for Lyra by default. Free tiers are not private. Google's AI Studio terms say free-tier inputs are used to improve its products and human reviewers may read them. Some of OpenRouter's free-model hosts say they retain prompts and outputs. A private request with Lyra off fails clearly instead of falling back.

Before anything leaves for a provider without `private_ok`, a redactor masks obvious secrets: private key blocks, keys and tokens with well-known prefixes (`sk-`, `gsk_`, `ghp_`, `AKIA`, `AIza`, `nvapi-`), JWTs, bearer headers, and `.env`-style lines whose name looks secret (`*_KEY`, `*_TOKEN`, `PASSWORD`) or whose value looks random. It leaves code alone (`api_key = os.environ["KEY"]`). The redactor is a backstop, not a guarantee, so the skill also tells Claude never to send secrets.

There is one account per provider. Rotating several keys on one provider to multiply its free limits breaks those providers' terms, and Headroom has no support for it.

## Calibrating the 5-hour window

Claude Pro's usage limit is a 5-hour window, and Anthropic doesn't publish it as a number. Headroom estimates "% used" from Claude Code's local transcripts:

1. Every assistant entry carries `message.usage` (input, output, 5-minute and 1-hour cache writes, cache reads), the model and a timestamp. Repeated lines for one message are deduplicated by message id plus request id.
2. Usage is grouped into 5-hour blocks, each starting at the first message after the previous block ends.
3. When Claude Code hits the limit, it writes an entry with `apiError: "usage_limit_reached"` and `rate_limit_info.resetsAt`, the exact reset time. That pins the real block boundaries.
4. Usage is weighted by price. Opus spends the limit faster than Haiku, and cache reads barely count, so each block's usage is its cost at API rates.
5. The limit estimate is the median block cost at the five most recent samples. Samples come from limit messages, from the dashboard's "I just hit my limit" button, and from status line readings.

On my transcripts, ten limit hits since mid-November calibrate to $19 to $38 of API-equivalent usage per window, most between $31 and $38. That spread is the estimate's honest error bar. The limit isn't purely a cost budget, and Anthropic can change it.

Claude Code's status line JSON includes `rate_limits.five_hour.used_percentage` and `resets_at` for Pro and Max subscribers, once the session has made its first API call. The `statusline` command passes those to the server, and while they're fresh they replace the estimate, labeled "from status line". Each reading above 25% also becomes a calibration sample (block cost divided by the reported fraction).

Transcripts are read incrementally: Headroom remembers a byte offset per file and only parses complete new lines. The first scan of my 2.5 GB of transcripts takes about 40 seconds. Later scans take a fraction of a second, and files untouched for 40 days are skipped on the first pass. Sample costs are computed from the data each time rather than stored, so a scan that is still catching up can't freeze a wrong limit.

## The value formula and its limits

**Pro value:** this month's Claude Code usage priced at API list rates, against the $20 plan prorated to today. On a heavy month it is far above 1x, which says the subscription is a good deal, not that the usage was free.

**Headroom value:** for each finished pool call, priced at a baseline model (Sonnet by default):

```
value = pool_input × input_price + pool_output × output_price
      − call_tokens × output_price − (result_tokens + overhead) × input_price
```

`pool_input` and `pool_output` are what the pool read and wrote, which Claude would otherwise have read and written. `call_tokens` is what Claude wrote into the tool call, and `result_tokens` what it read back. `overhead` (400 tokens by default) covers tool framing. The multiplier is (Claude's API-equivalent usage + Headroom value) / Claude's usage for the month.

Its limits, stated plainly:

- It assumes Claude would have done the same work with the same tokens. Claude might have read less, or done it better.
- Token counts come from provider usage fields, and from characters / 4 where a provider sends none.
- Pricing at Sonnet undercounts if the session runs Opus. That's on purpose: it keeps the number from flattering Headroom.
- An `ask` with a big pasted context can come out negative, because Claude already paid to write the input. The dashboard shows that rather than hiding it, and the skill steers large inputs to `digest`.

## One process, SQLite, a static dashboard

Headroom is one Python process: the MCP server, the job workers, the transcript scanner, the JSON API and the dashboard. It runs at logon through a per-user Task Scheduler entry that launches `pythonw.exe` with no time limit, so no console window opens and Task Scheduler doesn't stop it after its default 72 hours.

SQLite holds the request log (which doubles as the quota counters), tool calls, jobs, Claude usage and routing overrides. Jobs survive restarts: a job that was running goes back to the queue, and a `map` job keeps the items it already finished. Finished jobs are deleted after the retention period.

That database is the long-term record, and it stays private. It lives in Headroom's home folder (`%APPDATA%\Headroom\headroom.db` on Windows), outside the repo, so Git never sees it and nothing in it can be pushed. Every pool request is written as it finishes and kept for good: timestamp, tool, task class, provider, model, tokens, latency, status and error. The request log holds no prompt or answer text; a job holds its own until it is deleted. Any SQLite client can open the file.

The dashboard is one HTML file with inline CSS and vanilla JS. There is no build step, framework or CDN, so it works offline. Its font, Overpass, is modeled on US highway signage to match the clearance-sign theme; the two woff2 files ship in the package under the SIL Open Font License. It polls the API every five seconds. Routing changes from the dashboard are stored as overrides in SQLite. The TOML file is never rewritten, so comments and formatting survive, and "reset to config" just deletes the overrides.

Security is sized for a localhost service. The server binds `127.0.0.1` only. Requests whose `Host` header isn't `127.0.0.1` or `localhost` are refused (DNS rebinding), and state-changing requests from another origin are refused too. `/mcp` and every state-changing API call need the bearer token that `init` generates. Claude Code reads it from `HEADROOM_TOKEN`, and the dashboard page is served with it embedded, which only same-origin pages can read.

The status line command imports only the standard library, so it starts quickly. It asks the server with a 300 ms timeout and prints `Headroom off` if the server is down.

## Lyra is just one provider

Lyra runs a LiteLLM gateway with per-person keys, and its own Claude Code plugin, `lyrac`, for Lyra-specific work: repo clones, sandboxed code runs, notes search. Headroom doesn't touch any of that. It reaches Lyra the same way it reaches Groq, as an OpenAI-compatible endpoint (`http://lyra:4000/v1`, models `lyra-main` and `lyra-bulk`), with my owner key. It's the slowest provider and the only unlimited one, and the only one trusted with private input. When it's off or unreachable, it cools down like any other provider and the rest of the pool carries on.

Lyra ships disabled until it's built in January 2027. In the meantime, private requests fail clearly rather than leak to a free tier.

## Deliberately left out

- **Agents in worktrees.** Free quotas are too small for agent loops (see above), and edits to files stay with Claude.
- **Multi-account pooling.** One account per provider. Multiplying free limits with extra accounts breaks the providers' terms.
- **Proxying Claude itself.** Headroom never sits between Claude Code and Anthropic.
- **Streaming and tool use on the free models.** Every call is a single request with a text or JSON answer, which keeps the one client small and every provider interchangeable.
- **Paid fallbacks.** If the free pool is exhausted, the answer is to wait or let Claude do it, not to spend money.
