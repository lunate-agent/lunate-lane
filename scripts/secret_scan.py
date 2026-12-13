"""Shapes of secrets that must never leave the lane host: in a posted report, a pushed diff, a title or a body.

No lane imports, so `open_pr` (also run as a script) and `harness` can both use it.
"""

from __future__ import annotations

import os
import re

# Shapes of things that must never be posted. Checked in order; the first match names the kind.
SECRET_SHAPES = (
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("API key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("OpenCode key", re.compile(r"\boc_[A-Za-z0-9_-]{8,}")),  # the model key's prefix: a fragment is enough
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("credential assignment", re.compile(
        r"(?i)\b[\w-]*(?:api[_-]?key|token|secret|passw(?:or)?d)[\w-]*[\"']?\s*[:=]\s*[\"']?[^\s\"']{12,}")),
)
LOOSE = frozenset({"credential assignment"})
_OPAQUE = re.compile(r"[A-Za-z0-9+/_=-]{32,}")
OPAQUE_LENGTH = 32
_TOKEN = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_=-.")  # a run, and a path's dots
_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")
_NAME_WITH_EXTENSION = re.compile(r".*[^.]\.[A-Za-z0-9]+")


def _mixed(run: str) -> bool:
    """Upper case, lower case and digits all present — key-shaped. Hex (commit SHAs) and words are not."""
    return any(c.isupper() for c in run) and any(c.islower() for c in run) and any(c.isdigit() for c in run)


def _opaque(run: str) -> bool:
    """A long run that mixes upper case, lower case and digits."""
    return _mixed(run)


def _token(text: str, start: int, end: int) -> str:
    """The whole path-shaped token around text[start:end]: the match widened over run characters and dots (the
    match stops at a dot, so `…/README.md` is matched without `.md`), without a sentence's trailing dots."""
    while start > 0 and text[start - 1] in _TOKEN:
        start -= 1
    while end < len(text) and text[end] in _TOKEN:
        end += 1
    return text[start:end].rstrip(".")


def _in_worktree(token: str, root) -> bool:
    """Condition 1 of lunate-lane#100: the token names an existing file inside `root` (relative to it, or
    absolute)."""
    if root is None or not token:
        return False
    real_root = os.path.realpath(str(root))
    candidate = os.path.realpath(token if os.path.isabs(token) else os.path.join(real_root, token))
    try:
        inside = os.path.commonpath([real_root, candidate]) == real_root
    except ValueError:
        return False
    return inside and candidate != real_root and os.path.isfile(candidate)


def _plain_path(token: str) -> bool:
    """Condition 2 of lunate-lane#100: every `/`-separated segment a plain path name (no `+`, no `=`, none empty),
    the last one with a file extension — and no segment on its own a long mixed run, so a random key given a
    folder and an extension (`keys/<40 random>.pem`) is still one."""
    segments = token.split("/")
    if not all(_SEGMENT.fullmatch(seg) for seg in segments) or not _NAME_WITH_EXTENSION.fullmatch(segments[-1]):
        return False
    return not any(_mixed(run) for seg in segments for run in re.findall(r"[A-Za-z0-9_-]+", seg)
                   if len(run) >= OPAQUE_LENGTH)


def _key_like(text: str, match: re.Match, root=None) -> bool:
    """An `_OPAQUE` match that is key-shaped and not a path (lunate-lane#100: worker-1140's report was withheld for
    quoting `eval/swebench/runs/…/README.md`). A path is exempt only when its whole token names a file in the
    worktree `root`, or is a plain path with an extension; a `/` alone is no evidence — AWS secret keys and base64
    carry `/` and `+`."""
    if not _opaque(match.group(0)):
        return False
    token = _token(text, match.start(), match.end())
    return not (_in_worktree(token, root) or _plain_path(token))


def secret_kind(text: str, known: tuple = (), strict: bool = False, root=None) -> str | None:
    """The kind of token- or key-shaped thing in `text`, or None. Never returns the match itself.

    `strict` keeps to the shapes that are secrets by construction (and the known values): the credential-
    assignment and opaque-string heuristics would fire on ordinary code (`cancellationToken = …`, lockfile
    hashes), and a push scan that parks a card must not. `root`: the worktree a path in `text` is read against.
    """
    for value in known:
        if value and value in text:
            return "configured credential"
    for kind, pattern in SECRET_SHAPES:
        if strict and kind in LOOSE:
            continue
        if pattern.search(text):
            return kind
    if not strict and any(_key_like(text, match, root) for match in _OPAQUE.finditer(text)):
        return "opaque key-like string"
    return None


def redact(text: str, known: tuple = (), root=None) -> tuple[str, tuple]:
    """`text` with each secret-shaped span replaced by `[redacted: <kind>]`, and the kinds found, in order of first
    appearance. Same shapes as `secret_kind` (not strict): known values first, then each shape, then opaque runs.
    If anything secret-shaped is still found afterwards — a shape the replacement split oddly — the whole text is
    withheld instead: a posted report never carries a partial secret. `root`: the worktree a quoted path is read
    against (`_key_like`)."""
    kinds: list = []

    def mark(kind: str) -> str:
        if kind not in kinds:
            kinds.append(kind)
        return f"[redacted: {kind}]"

    for value in known:
        if value and value in text:
            text = text.replace(value, mark("configured credential"))
    for kind, pattern in SECRET_SHAPES:
        text = pattern.sub(lambda m, kind=kind: mark(kind), text)
    original = text
    text = _OPAQUE.sub(lambda m: mark("opaque key-like string") if _key_like(original, m, root) else m.group(0), text)
    left = secret_kind(text, known, root=root)
    if left:
        return f"[redacted: the whole message — something shaped like a {left} remained]", tuple(kinds) or (left,)
    return text, tuple(kinds)


FRAGMENT = 12  # a run of the configured credential this long is redacted on its own: a stream can split the value


def redact_record(text: str, known: tuple = ()) -> str:
    """`text` with every known value — whole, and any FRAGMENT-long run of it — and every strict secret shape
    (the ones that are secrets by construction, `secret_kind(strict=True)`) replaced by `[redacted: <kind>]`.

    For what the lane writes to disk as a record (a session transcript, Pi's session files): a line at a time,
    before it is written. It never withholds a whole line and leaves ordinary text alone (no assignment or opaque
    heuristics), and the replacement holds no quote or backslash, so a JSON line stays JSON."""
    for value in known:
        if not value:
            continue
        text = text.replace(value, "[redacted: configured credential]")
        if len(value) > FRAGMENT:
            for start in range(len(value) - FRAGMENT + 1):
                piece = value[start:start + FRAGMENT]
                if piece in text:
                    text = text.replace(piece, "[redacted: configured credential]")
    for kind, pattern in SECRET_SHAPES:
        if kind not in LOOSE:
            text = pattern.sub(f"[redacted: {kind}]", text)
    return text
