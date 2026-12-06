# River Board

River Board: every stream of work, one place to steer.

A live management board for a Claude Code session that runs several work streams at once.

Long sessions with parallel work produce long chat reports, and the answers to them become long replies. The
board moves that exchange to a page you keep open beside the session. Claude writes the state of every work
stream to it. You answer on it, per item.

## What you get

- **One card per work stream**, with a status, a stable title and a one-line tagline that says what is new, what
  blocks, or whose move it is. Cards that need you come first, cards with news second.
- **Card numbers**: every card has a number, W1, W2 and so on, given once and never reused. Say "merge W3 into W7"
  and Claude knows which cards you mean. A click on the number copies it.
- **Four sides per card**: updates and findings (with "New since you last read", what is running, what is next),
  the items that need you, the raw transcript of that stream (its last five lines, with "Show all"), and your pins.
- **Pins**: pin a block, a transcript line or any text you select on a card, and find it again from the Pins side.
- **Links and paths**: web addresses open in a new tab, and file paths show as chips with a "Copy path" button.
- **Items that need you**: a decision with its options and Claude's recommendation, or an action with the exact
  command and a Copy button. Every item has a reply box and a Send button.
- **A free text box on every card**, and a "New work stream" form to open a stream from the page.
- **"Tell Claude to read the board"**: wakes the session to read your replies. The page also tries this by itself
  after you send something.
- **Alerts**: a chime when a new item needs you while the tab is not in front.
- **An archive** for finished streams, and **a log**: every card's transcript in one timeline, one short line each,
  folded until you open it, and off in the cog if you do not use it.
- **A settings menu** (the cog in the header): ask Claude for a snapshot, a new title or new countdowns, and pick a
  light, dark or system theme for your own view.
- **Colour palettes**: Slate, Paper, Ocean or Contrast, each with a light and a dark set, chosen in the cog per viewer.
- **A time zone per viewer** in the cog: UTC by default, this device's zone, or any name such as `Europe/Berlin`.
- **Session meters** in the header: the session's context window, 5 hour quota and 7 day quota, as your status line
  shows them, if you add one line to your status line script (see below).

## How it works

The page is a published Artifact with its own small database. All content lives in that database, so Claude
updates a card with one data write and never republishes the page, and what you type is stored at once and
survives a reload. The page is private to you unless you share it.

## Requirements

- Claude Code with the Artifact tool, including page databases and artifact comments.
- A claude.ai account that can publish artifacts.

Without these the skill says so and keeps the work in chat.

## Install

```
claude plugin marketplace add roy651/cc-plugins
claude plugin install river-board@cc-plugins
```

Then run `/reload-plugins` in an open session, or start a new one. The command is still `/board` (full form
`/river-board:board`).

## Use

- Ask for it: "open a board for this work", or `/board open`.
- Answer on the page. Press "Tell Claude to read the board", or say "read the board" in the chat.
- `/board <text>` opens a new work stream with that text as its first note.
- `/board title <name>` changes the board's title. A new board takes the project folder's name.
- `/board countdowns daily update 20, smoke 22` shows up to four countdowns in the header, to those UTC hours. A
  new board has none, and the cog's "Countdowns" entry asks Claude for the same change.
- `/board snapshot` writes `.claude/board/open.md`, `.claude/board/archived.md` and a full
  `.claude/board/snapshot.json`. The snapshot is a copy for reading. The board stays the source of truth.
- `/board restore <path to snapshot.json>` loads a snapshot into a new, empty board. It refuses a board that already
  has cards or items.

The board's address is kept in `.claude/board.json` in the project folder, so a later session finds the same
board. In a new session, `/board` reads the whole board, says what waits for you and starts watching it. If replies
from the page cannot wake the new session yet, Claude asks you to paste the board's link once.

## Session meters

The page cannot read the session's context window or quotas. Your status line receives them on every draw, so one
line in your status line script copies them to a file in the project, and Claude copies that file to the board with
its next board write. The line assumes the script holds the status line's JSON in `$input` and that `jq` is
installed. It writes only in a project that has a board (`.claude/board.json`), never changes the script's exit
status, and leaves no half-written file:

```bash
{ d=$(jq -r '.workspace.project_dir // .cwd // empty' <<<"$input"); f="$d/.claude/board/meters"; [ -n "$d" ] && [ -f "$d/.claude/board.json" ] && { mkdir -p "$d/.claude/board" && jq -c '{ctx: .context_window.used_percentage, h5: .rate_limits.five_hour.used_percentage, h5reset: (.rate_limits.five_hour.resets_at | if type == "number" then floor | todate else null end), d7: .rate_limits.seven_day.used_percentage, at: (now | floor | todate)}' <<<"$input" > "$f.tmp" && mv "$f.tmp" "$f.json" || rm -f "$f.tmp"; }; } 2>/dev/null || true
```

Two sessions in one project write the same file: the last draw wins, so the meters may show the other session's
numbers. The page shows how old the numbers are and greys them out after 30 minutes. Without the line the header
shows no meters.

## Files

| File | What it is |
|---|---|
| `skills/board/SKILL.md` | The protocol Claude follows: the data model, how to write a card, how to read replies |
| `skills/board/board.html` | The page: a generic renderer, published as it is |
| `skills/board/snapshot.py` | Builds the snapshot files from the board's documents, and plans a restore from one |
| `commands/board.md` | The `/board` command |

## Limits

- The page cannot be previewed by Claude, so layout problems are reported by you.
- A host may refuse the page's own attempts to wake Claude. The button and the chat phrase always work.
- Desktop notifications from the page depend on the browser allowing them for an embedded page. The chime does
  not.
