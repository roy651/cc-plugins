---
description: Open this project's management board, or read the replies waiting on it
argument-hint: "[open | read | <a note for a new work stream>]"
---

Load the `board` skill and follow it.

- With no argument or `read`: if `.claude/board.json` exists, read the replies waiting on that board and act on
  them as the skill says. If no board exists, offer to open one and list the work streams you would put on it.
- With `open`: open a board for this project if none exists, seeded with the session's current work streams.
- With any other text: add a work stream to the board with that text as its first note, then plan it.

Arguments: $ARGUMENTS
