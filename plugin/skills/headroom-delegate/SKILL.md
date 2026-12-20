---
name: headroom-delegate
description: Use BEFORE reading any local file over about 200 lines, a log or a diff to answer a narrow question (call digest instead), before running the same prompt over three or more items (call map), before writing a first draft or summary (call ask or submit), and whenever the 5-hour window passes about 85% used. Offloads the work to Headroom, the user's pool of free models, through the headroom MCP tools, so their Claude usage goes further. Not for decisions, design, file edits or anything that needs this conversation's context.
---

# Delegating to Headroom

Offloading is the default for the work below, not an option to weigh at the end. Check the table before you open a large file or start a repetitive task.

Headroom's models are free, weaker than you, and see nothing but what a tool call gives them. Offload work that costs you many tokens to read or write and is easy to check. Keep the thinking.

## Offload

| Work | Tool |
|---|---|
| A narrow question about big local files, logs or diffs | `digest` with absolute paths or globs. Headroom reads them itself, so never read or paste them first |
| The same prompt over many items | `map`, then `result` |
| First drafts, summaries, first-pass reviews, other mechanical work | `ask` if short, `submit` if long |

Pass a JSON `schema` whenever you will parse the answer. Ask for short output.

## Keep in Claude

Decisions, design, edits to files, anything that needs this conversation's context, and anything the user will be told as fact without checking.

## Check results

Spot-check a few `map` items in full and look for `error` fields. Verify claims about code against the code before acting on them. A pool answer is a lead, not a fact.

## Privacy

Set `privacy: "private"` for private repos or anything sensitive; only trusted providers (Lyra) see those. Never put secrets in a prompt. Headroom redacts obvious ones before cloud calls, but don't rely on it.

## Lyra

If the `lyrac` tools are present, use them for Lyra-specific work (repo clones, sandboxed runs, notes search). Use Headroom for general offload; it already reaches Lyra as one of its providers.

## Near the limit

Call `pool` once per session. When `claude_window.used_pct` passes about 85, queue the remaining mechanical work with `submit` or `map` before you stop: queued jobs keep running while you are paused. Then write a handoff with the `session-handoff` skill if it is installed, listing the job ids to collect.

## When Headroom fails

If it is unreachable, slow or returns "pool exhausted", do the task yourself and tell the user in one line.
