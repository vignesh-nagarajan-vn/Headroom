# Running Headroom on your own machine

Headroom was built around my setup: Claude Pro, Windows 11 and a home GPU server called Lyra. None of that is required. This guide takes you from a fresh clone to Claude Code handing work to your own pool, on Windows, macOS or Linux.

## What you need

- Claude Code, on any plan. The value math defaults to Pro at $20 a month, and you can change that.
- Python 3.12 or newer, [uv](https://docs.astral.sh/uv/) and git.
- A free API key from at least one provider. Two or three make the pool much more useful.

## 1. Install

```
git clone https://github.com/vignesh-nagarajan-vn/Headroom
cd Headroom
uv sync
uv run python -m headroom init
```

`init` creates Headroom's home folder and writes two files there. `headroom.toml` is your config, copied from `headroom.example.toml`. `secrets.env` holds your API keys and a random token that Claude Code uses to talk to Headroom. The home folder is `%APPDATA%\Headroom` on Windows and `~/.config/headroom` elsewhere. Set `HEADROOM_HOME` before running `init` to put it somewhere else.

`init` then offers to add Headroom's status line to Claude Code. It only does so when you have no status line yet, and it backs up `~/.claude/settings.json` first. If you already have one, it prints the setting to add yourself.

Last, it prints a command that sets `HEADROOM_TOKEN` for your user. Run it, then quit Claude fully and reopen it. Programs only see the new variable if they start after it's set, so a new session in an app that was already open still gets refused. On Windows that's `setx`. On macOS and Linux, add the `export` line to your shell profile.

## 2. Add API keys

Each provider's free tier needs its own account and key. Use one account per provider: Headroom tracks a single quota per provider, and pooling extra accounts to multiply free limits breaks those providers' terms.

| Provider | Get a key | Notes |
|---|---|---|
| Google AI Studio (Gemini) | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) | Long context. Free-tier inputs may be read by human reviewers. |
| Groq | [console.groq.com/keys](https://console.groq.com/keys) | Fast. About 100 requests a day per model on the free plan. |
| OpenRouter | [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys) | Only `:free` models are used. 50 requests a day across them. |
| NVIDIA NIM | [build.nvidia.com](https://build.nvidia.com) | Open models. A per-minute limit, no daily cap. |

The limits behind these notes, with the date each was checked, are in `headroom.example.toml`. Free tiers change often, so check them again before relying on them.

Put each key in `secrets.env`, one per line, using the names from the config's `key_env` fields:

```
GEMINI_API_KEY=...
GROQ_API_KEY=...
```

Environment variables with the same names also work and take priority. Then confirm every provider answers:

```
uv run python -m headroom check
```

`check` validates the config and sends a one-token request to every model of each enabled provider. It reports a missing key, a wrong key, a retired model or an unreachable server on each row.

## 3. Fit the config to your machine

Open `headroom.toml` in the home folder. Most of it can stay as it is, but four settings depend on you.

**`[digest] allowed_roots`.** `digest` only reads files under these folders, and the default is `~/Projects`. Point it at wherever your code and logs live. Paths are resolved after following symlinks, and files named like secrets are never read anywhere.

**`[privacy] private_paths`.** Anything under these folders is treated as private, so only a provider with `private_ok = true` may see it. Every free tier is `private_ok = false`, so without a private provider, `digest` on these paths fails instead of sending them out.

**`[value] plan_usd`.** Set it to what you pay: 20 for Pro, 100 or 200 for Max. It only changes the dashboard's "plan has bought" line. `baseline_model` prices Headroom's savings, and Sonnet keeps the estimate conservative.

**The Lyra provider.** It's mine and it ships disabled, so you can leave it alone. If you run your own OpenAI-compatible server, reuse that block for it instead. For Ollama on the same machine:

```toml
[providers.lyra]
base_url = "http://localhost:11434/v1"
key_env = ""            # no key needed for a local server
enabled = true
private_ok = true       # it never leaves your machine
concurrency = 1
timeout = 600
models."qwen3:14b" = { context = 32768 }
```

Set `context` to what your server is actually configured to accept, not the model's maximum. Keeping the name `lyra` means the task classes already route to it. If you rename it, update the `lyra:...` targets under `[classes]` too. Any other OpenAI-compatible API, hosted or local, is added the same way: a base URL, a key name, models with their context sizes and whatever limits apply.

`[classes]` sets which targets each kind of task tries, in order. The dashboard can switch providers off and reorder classes without touching the file. Those changes are stored in Headroom's database, and "Reset to config" drops them.

## 4. Keep the server running

Headroom needs to be running whenever Claude Code is. To run it in a terminal:

```
uv run python -m headroom serve
```

**Windows:** register it to start at logon, with no console window and no admin rights:

```
uv run python -m headroom autostart on
schtasks /Run /TN Headroom
```

**macOS:** create a launchd agent at `~/Library/LaunchAgents/headroom.plist` that runs `uv run python -m headroom serve` with your clone as the working directory, `RunAtLoad` and `KeepAlive` set to true. Load it with `launchctl load ~/Library/LaunchAgents/headroom.plist`.

**Linux:** create a systemd user unit at `~/.config/systemd/user/headroom.service`:

```ini
[Unit]
Description=Headroom

[Service]
WorkingDirectory=%h/path/to/Headroom
ExecStart=%h/.local/bin/uv run python -m headroom serve
Restart=on-failure

[Install]
WantedBy=default.target
```

Then run `systemctl --user enable --now headroom`. Use the clone's real path and `which uv` for the `uv` path.

The server logs to `headroom.log` in the home folder. The dashboard is at http://127.0.0.1:8420.

## 5. Connect Claude Code

In Claude Code:

```
/plugin marketplace add vignesh-nagarajan-vn/Headroom
/plugin install headroom@headroom
```

The plugin adds the MCP connection and the `headroom-delegate` skill, which tells Claude what to offload and what to keep. Run `/mcp` to confirm `headroom` is connected. If it shows an authorization error, Claude was started before `HEADROOM_TOKEN` was set: quit it fully (the desktop app keeps running in the tray) and reopen it. If you changed `port` in the config, also change it in the plugin's `.mcp.json`.

## 6. Day to day

You don't need to tell Claude to use Headroom. The skill has it offload work like summarizing logs, answering questions about large folders, first-pass reviews and batch jobs over many items, and it keeps edits and decisions for itself. Asking directly also works: "digest these logs with Headroom", or "queue this as a Headroom job".

The status line shows the Claude window, the pool and today's value at a glance. The dashboard shows each provider's quota, the request log and where the value estimate comes from.

The 5-hour window estimate calibrates itself from Claude Code's transcripts each time you hit the limit. If it still looks wrong right after a limit hit, press "I just hit my limit" on the dashboard to add a sample. On Pro and Max, Claude Code's status line reports the real percentage, and the dashboard uses it while it's fresh.

When the window passes 85%, the skill has Claude queue longer work with `submit` instead of starting it. Queued jobs keep running while Claude Code is paused, and the results are waiting when the limit resets.

## Troubleshooting

- **The status line says "Headroom off".** The server isn't running. Start it, or check `headroom.log`.
- **Headroom is up, but nothing reaches the pool.** Claude is probably being refused. Look for `refused POST /mcp` in `headroom.log`, then quit Claude fully and reopen it.
- **A tool returns "pool exhausted".** Every target for that task class is out of quota, cooling down or missing a key. The message lists each one and why, and the dashboard's Providers table shows when each resets.
- **`digest` refuses a path.** It must be absolute and under `allowed_roots`.
- **A private request fails.** No `private_ok` provider is enabled. That's deliberate: private input never falls back to a free tier.
- **Windows blocks `.exe` files in `.venv\Scripts`.** Some Application Control policies do. Every command here goes through `uv run python -m`, which avoids them.

## Removing it

```
uv run python -m headroom autostart off
```

Then run `/plugin uninstall headroom@headroom` in Claude Code, delete the home folder, and remove `statusLine` from `~/.claude/settings.json`. `init` left a dated backup of that file beside it.
