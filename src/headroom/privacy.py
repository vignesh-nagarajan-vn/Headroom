"""Privacy: which paths are private, which files are never read, and the secret redactor."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

BLOCKED_NAMES = (".env*", "*.pem", "*.key", "id_*", "*credentials*", "*secret*")

MASK = "[REDACTED]"

_PATTERNS = [
    # PEM private key blocks
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
               re.S),
    # provider and platform tokens with well-known prefixes
    re.compile(r"\b(?:sk|pk|rk)-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(?:gsk|csk|nvapi|hf|glpat|xox[abprs])[_-][A-Za-z0-9_\-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    # JWTs and bearer headers
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(?<=\bbearer )[A-Za-z0-9._~+/\-]{20,}=*"),
]

# .env-style lines: KEY=value where the name looks secret, or the value looks like a credential.
_ENV_LINE = re.compile(r"(?m)^(\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*[=:]\s*)"
                       r"(['\"]?)([^\s'\"#]+)\3")
_SECRET_NAME = re.compile(r"(?i)(key|token|secret|passw|pwd|credential|auth|private|dsn|conn)")
_LOOKS_RANDOM = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_\-+/=.]{24,}$")


def redact(text: str) -> tuple[str, int]:
    """Mask obvious secrets. Returns the masked text and how many were masked."""
    count = 0

    def sub(_: re.Match) -> str:
        nonlocal count
        count += 1
        return MASK

    for pat in _PATTERNS:
        text = pat.sub(sub, text)

    def env(m: re.Match) -> str:
        nonlocal count
        name, value = m.group(2), m.group(4)
        end = m.string.find("\n", m.start())
        if MASK in m.string[m.start():end if end >= 0 else None]:
            return m.group(0)  # already masked by a pattern above
        if not (_SECRET_NAME.search(name) or _LOOKS_RANDOM.match(value)):
            return m.group(0)
        # code, not a literal: `key = os.environ["KEY"]`, `token = load()`
        if any(ch in value for ch in "([{$") or value.isdigit():
            return m.group(0)
        if value.lower() in ("true", "false", "none", "null"):
            return m.group(0)
        count += 1
        return f"{m.group(1)}{m.group(3)}{MASK}{m.group(3)}"

    text = _ENV_LINE.sub(env, text)
    return text, count


def blocked_file(path: Path) -> bool:
    """Files digest never reads: env files, keys, credentials, anything named secret."""
    name = path.name.lower()
    return any(fnmatch.fnmatch(name, pat) for pat in BLOCKED_NAMES)


def under(path: Path, roots: list[Path]) -> bool:
    return any(path == r or path.is_relative_to(r) for r in roots)
