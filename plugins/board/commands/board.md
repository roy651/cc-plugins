---
description: Open this project's management board, read the replies waiting on it, change its title or countdowns, snapshot it or restore it from a snapshot
argument-hint: "[open | read | title <name> | countdowns <line> | snapshot | restore <snapshot.json> | <board link> | <a note for a new work stream>]"
---

Load the `board` skill and follow it.

- With no argument or `read`: if `.claude/board.json` exists, read the replies waiting on that board and act on
  them as the skill says. In a session that has not used the board yet, run the skill's "Resume a board" first. If
  no board exists, offer to open one and list the work streams you would put on it.
- With `open`: open a board for this project if none exists, seeded with the session's current work streams.
- With `title <name>`: change the board's title as the skill's "Change the title" says.
- With `countdowns <line>`, for example `countdowns daily update 20, smoke 22`: set the header's countdowns as the
  skill's "Countdowns" says. With no line it removes them.
- With `snapshot`: write the snapshot files as the skill's "Snapshot" says.
- With `restore <path to snapshot.json>`: load that snapshot into an empty board as the skill's "Restore from a
  snapshot" says. Never as a routine sync.
- With a claude.ai artifact link: this is the board's link, pasted so the watch can arm replies. If it matches
  `.claude/board.json`, run "Resume a board". If it differs from the pointer's link, ask the person which board to
  use and change nothing until they answer. If no pointer exists, ask before adopting it as this project's board.
- With any other text: add a work stream to the board with that text as its first note, then plan it.

A `W<n>` in any argument names the card with that number, as the skill's "Card numbers" says.

Arguments: $ARGUMENTS
