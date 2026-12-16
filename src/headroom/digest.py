"""digest: read local files on this laptop, answer a narrow question about them.

Claude never reads the files; the pool does. Inputs that don't fit one request are split into
chunks, each chunk is boiled down to notes on the question (map), and the notes are answered
from (reduce), recursively if the notes themselves are too big.
"""

from __future__ import annotations

import asyncio
import glob
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .privacy import blocked_file, under
from .providers import estimate_tokens
from .router import Answer, Router

MAP_SYSTEM = ("You read one part of a larger set of files to help answer a question. Write "
              "terse notes with everything in this part that bears on the question: facts, "
              "names, line numbers, numbers, quotes. If nothing does, reply NONE.")
REDUCE_SYSTEM = ("Answer the question from the notes below, which were taken from parts of a "
                 "set of files. Be concise and specific. Say so if the notes don't answer it.")
DIRECT_SYSTEM = ("Answer the question about the files below. Be concise and specific: cite "
                 "file names and line numbers where useful. Say so if the files don't answer it.")
MAX_PARALLEL = 4
MAX_DEPTH = 3


class DigestError(ValueError):
    pass


@dataclass
class Gathered:
    files: list[tuple[Path, str]] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    bytes_read: int = 0
    private: bool = False


def gather(cfg: Config, patterns: list[str], max_bytes: int | None = None) -> Gathered:
    """Expand absolute paths and globs, apply the root, secrets and size rules, read text."""
    if not cfg.allowed_roots:
        raise DigestError("no [digest] allowed_roots configured")
    cap = max_bytes or cfg.digest_max_bytes
    out = Gathered()
    seen: set[Path] = set()
    for pat in patterns:
        if not Path(pat).expanduser().is_absolute():
            raise DigestError(f"paths must be absolute: {pat!r}")
        matches = sorted(glob.glob(str(Path(pat).expanduser()), recursive=True))
        if not matches:
            out.skipped.append({"path": pat, "reason": "no match"})
        for m in matches:
            path = Path(m).resolve()
            if path in seen or path.is_dir():
                continue
            seen.add(path)
            if not under(path, cfg.allowed_roots):
                out.skipped.append({"path": str(path), "reason": "outside allowed_roots"})
                continue
            if blocked_file(path):
                out.skipped.append({"path": str(path), "reason": "secrets file, never read"})
                continue
            size = path.stat().st_size
            if out.bytes_read + size > cap:
                out.skipped.append({"path": str(path), "reason": f"over the {cap}-byte cap"})
                continue
            raw = path.read_bytes()
            if b"\x00" in raw[:8192]:
                out.skipped.append({"path": str(path), "reason": "binary"})
                continue
            out.bytes_read += len(raw)
            out.files.append((path, raw.decode("utf-8", errors="replace")))
            if under(path, cfg.private_paths):
                out.private = True
    if not out.files:
        reasons = "; ".join(f"{s['path']}: {s['reason']}" for s in out.skipped[:5])
        raise DigestError(f"no readable files ({reasons})")
    return out


def chunk(files: list[tuple[Path, str]], budget_tokens: int) -> list[str]:
    """Pack files into chunks of about budget_tokens, splitting big files on line breaks.
    Each piece keeps its file name and starting line number."""
    limit = max(1000, budget_tokens * 4)  # chars
    pieces: list[str] = []
    for path, text in files:
        lines = text.splitlines(keepends=True) or [""]
        start, buf = 1, []
        size = 0
        for i, line in enumerate(lines, 1):
            while len(line) > limit:  # one enormous line
                pieces.append(f"=== {path} (line {i}, part) ===\n{line[:limit]}")
                line = line[limit:]
            if size + len(line) > limit and buf:
                pieces.append(f"=== {path} (from line {start}) ===\n{''.join(buf)}")
                start, buf, size = i, [], 0
            buf.append(line)
            size += len(line)
        if buf:
            label = f"{path}" if start == 1 else f"{path} (from line {start})"
            pieces.append(f"=== {label} ===\n{''.join(buf)}")
    chunks: list[str] = []
    for piece in pieces:
        if chunks and len(chunks[-1]) + len(piece) + 2 <= limit:
            chunks[-1] += "\n\n" + piece
        else:
            chunks.append(piece)
    return chunks


@dataclass
class DigestResult:
    answer: Answer
    chunks: int
    input_tokens: int
    output_tokens: int
    request_ids: list[int]
    targets: list[str]


def chunk_docs(docs: list[str], budget_tokens: int) -> list[str]:
    """Chunk labelled documents ("=== name ===" first line), splitting big ones by line."""
    files = []
    for d in docs:
        header, _, body = d.partition("\n")
        files.append((Path(header.strip("= ").strip()), body))
    return chunk(files, budget_tokens)


async def answer_question(router: Router, docs: list[str], question: str, *, schema: dict | None,
                          privacy: str, task_class: str, tool: str, call_id: int | None,
                          wait: float = 0) -> DigestResult:
    """One request if everything fits, else map-reduce (recursively, a few levels at most)."""
    budget = router.capacity(task_class, privacy, overhead=estimate_tokens(question) + 600)
    totals: dict = {"in": 0, "out": 0, "ids": [], "targets": set()}

    async def call(prompt: str, system: str, **kw) -> Answer:
        a = await router.complete(prompt, system=system, task_class=task_class, privacy=privacy,
                                  tool=tool, call_id=call_id, wait=wait, **kw)
        totals["in"] += a.input_tokens
        totals["out"] += a.output_tokens
        totals["ids"] += a.request_ids
        totals["targets"].add(f"{a.provider}:{a.model}")
        return a

    first_chunks, level = 1, 0
    text = "\n\n".join(docs)
    while budget > 0 and estimate_tokens(text) > budget:
        if level >= MAX_DEPTH:
            raise DigestError("input is still too large after summarizing; narrow the paths")
        parts = chunk_docs(docs, budget)
        if level == 0:
            first_chunks = len(parts)
        sem = asyncio.Semaphore(MAX_PARALLEL)

        async def note(part: str, sem=sem) -> str:
            async with sem:
                a = await call(f"Question: {question}\n\n{part}", MAP_SYSTEM, max_tokens=1500)
                return a.text.strip()

        notes = await asyncio.gather(*(note(p) for p in parts))
        text = "\n\n---\n\n".join(n for n in notes if n and n.upper() != "NONE") or "NONE"
        docs = [f"=== notes ===\n{text}"]
        level += 1

    final = await call(f"Question: {question}\n\n{text}",
                       REDUCE_SYSTEM if level else DIRECT_SYSTEM, schema=schema)
    return DigestResult(final, first_chunks, totals["in"], totals["out"], totals["ids"],
                        sorted(totals["targets"]))
