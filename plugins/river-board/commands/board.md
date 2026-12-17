---
description: Open this project's management board, read the replies waiting on it, change its title or countdowns, snapshot it or restore it from a snapshot
argument-hint: "[open | read | title <name> | countdowns <line> | snapshot | restore <snapshot.json> | <a note for a new work stream>]"
---

Load the `board` skill and follow it.

- With no argument or `read`: if `board.py status` finds a board (`.claude/board.json` here or in a parent folder),
  read the replies waiting on that board and act on them as the skill says. In a session that has not used the board yet, run the skill's "Resume a board" first: it
  starts the board's server, opens the page when none is open, and starts the waiter. If the pointer names a board
  on claude.ai (a `url` and no `mode`), offer the skill's "Move a claude.ai board here". If no board exists, offer
  to open one and list the work streams you would put on it, or, when `board.py boards` lists other boards, to join
  one of them, as the skill's "Open a board" says.
- With `open`: open a board for this project if none exists, seeded with the session's current work streams.
- With `title <name>`: change the board's title as the skill's "Change the title" says.
- With `countdowns <line>`, for example `countdowns daily update 20, smoke 22`: set the header's countdowns as the
  skill's "Countdowns" says. With no line it removes them.
- With `snapshot`: write the snapshot files as the skill's "Snapshot" says.
- With `restore <path to snapshot.json>`: load that snapshot into an empty board as the skill's "Restore from a
  snapshot" says. Never as a routine sync.
- With any other text: add a work stream to the board with that text as its first note, then plan it.

A `W<n>` in any argument names the card with that number, and `W<n>.<k>` the result card numbered under it, as
the skill's "Card numbers" says.

Arguments: $ARGUMENTS
