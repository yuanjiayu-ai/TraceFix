"""Read narrow source windows and validate edits against the original snapshot."""

import difflib
import re
from pathlib import Path

READ_LIMIT = 2
REQUEST = re.compile(r"READ ([^\n]+?) :: ([^\n]{1,200})")
RANGE = re.compile(r"LINES: (\d{1,7})-(\d{1,7})\nREPLACE:\n(.*)", re.DOTALL)


def source_window(root, name, anchor):
    if not root or not name or "\x00" in name:
        raise ValueError("Missing source path")
    base, path = Path(root).resolve(), Path(name)
    target = base / path
    if (
        path.is_absolute()
        or path.suffix != ".py"
        or any(
            part.startswith(".") or part in {"tests", "test", "__pycache__"}
            for part in path.parts
        )
        or path.name.startswith("test_")
        or target.resolve() != target
        or not target.is_file()
        or target.stat().st_size > 2_000_000
    ):
        raise ValueError(
            "Select an existing repository Python source file outside tests"
        )
    lines = target.read_text(encoding="utf-8").splitlines()
    anchor = anchor.strip()
    if not anchor or not lines:
        raise ValueError("Empty anchor or file")
    if re.fullmatch(r"[0-9]{1,7}", anchor):
        pos = int(anchor) - 1
        if not 0 <= pos < len(lines):
            raise ValueError(f"Line outside 1-{len(lines)}")
    else:
        clean = [line.strip() for line in lines]
        symbol = re.compile(r"(?:async )?(?:def|class) " + re.escape(anchor) + r"\b")
        hits = [i for i, line in enumerate(clean) if symbol.match(line)]
        hits = hits or [i for i, line in enumerate(clean) if anchor == line]
        hits = hits or [i for i, line in enumerate(clean) if anchor in line]
        if not hits:
            near = difflib.get_close_matches(anchor, clean, n=1, cutoff=0.45)
            if not near:
                raise ValueError("Anchor not found. Try another symbol or line number.")
            hits = [clean.index(near[0])]
        pos = hits[0]
    lo, hi = max(0, pos - 25), min(len(lines), pos + 65)
    while sum(len(line) + 10 for line in lines[lo:hi]) > 9000:
        if hi - lo <= 1:
            raise ValueError("Source line too long")
        if hi - 1 - pos > pos - lo:
            hi -= 1
        else:
            lo += 1
    return {
        "file_path": path.as_posix(),
        "name": "read_file",
        "start_line": lo + 1,
        "end_line": hi,
        "source": "\n".join(lines[lo:hi]),
        "numbered": True,
    }


def checked_edits(name, original, edits, chunks):
    lines = original.splitlines(keepends=True)
    previous = len(lines) + 1
    for start, end, replacement in sorted(edits, reverse=True):
        if not 1 <= start <= end < previous:
            raise ValueError(f"{name}: invalid or overlapping line ranges")
        snapshot = next(
            (
                c
                for c in chunks
                if c.get("numbered")
                and c["file_path"] == name
                and c["start_line"] <= start
                and end <= c["end_line"]
            ),
            None,
        )
        if not snapshot:
            raise ValueError(f"{name}: READ the target lines before editing")
        offset = start - snapshot["start_line"]
        expected = snapshot["source"].split("\n")[offset : offset + end - start + 1]
        if [s.removesuffix("\n") for s in lines[start - 1 : end]] != expected:
            raise ValueError(f"{name}: source changed; read again")
        lines[start - 1 : end] = replacement.splitlines(keepends=True)
        previous = start
    return "".join(lines)
