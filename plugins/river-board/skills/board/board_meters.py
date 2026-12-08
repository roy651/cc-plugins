"""Feeds the board's session meters from the status line.

Claude Code runs the status line command at every draw with a JSON on stdin that holds the session's context window
and quotas. `feed(status)` writes them to <project>/.claude/board/meters/<session id>.json, only in a project that
has a board (.claude/board.json). The board's server reads these files for the page.

As a script it reads that JSON on stdin, prints nothing, and always exits 0, so it never breaks the status line.
`board.py meters-setup` installs it with a status line command that calls it.
"""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def field(data, *keys):
    """A nested field, or None when any step is missing or not an object."""
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def iso_utc(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def feed(status):
    """Writes one draw's meters to the project's board. Returns the file written, or None when the project has no
    board or the draw names no session."""
    session = status.get("session_id")
    project = field(status, "workspace", "project_dir") or status.get("cwd")
    if not isinstance(session, str) or not session or not all(c.isalnum() or c in "-_" for c in session):
        return None
    if not isinstance(project, str) or not project or not (Path(project) / ".claude" / "board.json").is_file():
        return None

    reset = number(field(status, "rate_limits", "five_hour", "resets_at"))
    meters = {
        "session": session,
        "ctx": number(field(status, "context_window", "used_percentage")),
        "h5": number(field(status, "rate_limits", "five_hour", "used_percentage")),
        "h5reset": None if reset is None else iso_utc(datetime.fromtimestamp(reset, timezone.utc)),
        "d7": number(field(status, "rate_limits", "seven_day", "used_percentage")),
        "at": iso_utc(datetime.now(timezone.utc)),
    }

    # Written to a temporary file first and renamed, so the server never reads half a file.
    # The temporary file's name holds the process id, so two draws at once never share one.
    folder = Path(project) / ".claude" / "board" / "meters"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (session + ".json")
    temporary = folder / (session + "." + str(os.getpid()) + ".tmp")
    try:
        temporary.write_text(json.dumps(meters), encoding="utf-8")
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return target


def main():
    try:
        feed(json.loads(sys.stdin.read()))
    except Exception:
        pass


if __name__ == "__main__":
    main()
