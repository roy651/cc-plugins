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
- **Replies that wake the session**: while the header says "Claude is listening", a reply you send on the page
  wakes the session with nothing typed in the chat. A card owned by a second session says whether that session is
  listening.
- **Parked cards with a due time**: a parked card shows under its title what it waits on and when it is due, in
  your zone, and says when it is overdue. At the due time the session wakes by itself to run its check or ask you.
- **Parked cards carry no open ask**: `board.py check` names a parked card that still has an open or answered item.
- **Structure in replies**: Claude's transcript lines and answers, and your own replies, show paragraphs, bullet
  and numbered lists, `inline code`, and fenced blocks as code boxes with a Copy button.
- **Findings that stay current**: the server stamps when a card's Updates and findings were last written, and
  `board.py check` names a card whose transcript ran 5 or more of Claude's lines past them.
- **Cards in a steady order**: by state (your move, running, blocked, idle, parked, done), news first within a
  state, parked cards by due time. When the order changes while you read, the card you look at stays in place.
- **Alerts**: a chime when a new item needs you while the tab is not in front.
- **An archive** for finished streams, and **a log**: every card's transcript in one timeline, one short line each,
  folded until you open it, and off in the cog if you do not use it.
- **A settings menu** (the cog in the header): change the title or the countdowns, choose whether Claude echoes
  each of your replies in the chat ("Echo my replies in the chat", off by default), and pick a light, dark or
  system theme for your own view.
- **Colour palettes**: Slate, Paper, Ocean or Contrast, each with a light and a dark set, chosen in the cog per viewer.
- **A time zone per viewer** in the cog: UTC by default, this device's zone, or any name such as `Europe/Berlin`.
- **Times in card text** written as `HH:MM UTC` show in your zone, with the written time on hover.
- **Session meters** in the header: the session's context window, 5 hour quota and 7 day quota, as your status line
  shows them, if you add one line to your status line script (see below).

## How it works

The page is served from your machine by a small server, one per project, on 127.0.0.1 only. Every card, item and
transcript line is a file under `.claude/board/data/` in the project folder. The server is the only writer, so
what you type and what Claude writes never overwrite each other. Claude reads and writes through `board.py`, a
command line over the server. After `/board`, Claude runs `board.py wait` in the background: it ends, and wakes
the session, when a reply waits or a parked card comes due on one of that session's cards. Each session waits
under its own name: the server refuses a second waiter under a name that already listens.

You never start or stop the server. `/board` starts it and opens the page once. It ends by itself after 30
minutes with no page open and no waiter. A new server keeps the last one's address, so an open page reconnects by
itself. After a plugin update, the next `board.py` command of the updated plugin restarts a server older than it, and the page
reconnects the same way. It refuses requests from any other web page on your machine.

## Requirements

- Claude Code.
- `python3` (standard library only) and a browser on the same machine.

## Install

```
claude plugin marketplace add roy651/cc-plugins
claude plugin install river-board@cc-plugins
```

Then run `/reload-plugins` in an open session, or start a new one. The command is still `/board` (full form
`/river-board:board`).

## Use

- Ask for it: "open a board for this work", or `/board open`.
- Answer on the page. While the header says "Claude is listening", your reply wakes the session. Otherwise say
  "read the board" in the chat.
- `/board <text>` opens a new work stream with that text as its first note.
- `/board title <name>` changes the board's title. A new board takes the project folder's name.
- `/board countdowns daily update 20, smoke 22` shows up to four countdowns in the header, to those UTC hours. A
  new board has none. The cog's "Countdowns" entry makes the same change from the page.
- `/board snapshot` writes `.claude/board/open.md` and `.claude/board/archived.md` for reading, and a full
  `.claude/board/snapshot.json` that `/board restore` can load. The data files stay the source of truth.
- `/board restore <path to snapshot.json>` loads a snapshot into an empty board. It refuses a board that already
  has cards or items.

`.claude/board.json` in the project folder marks the board as local and keeps its title and the home session's
name, so a later session finds the same board. In a new session, `/board` says what waits for you and starts
waiting for your replies.

A board published on claude.ai by version 0.7 or older is moved here on `/board` when you agree: Claude takes a
fresh snapshot of it and loads it into the local board. The old page is left as it is.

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
| `skills/board/board.html` | The page: a generic renderer, served as it is |
| `skills/board/board_server.py` | The local server: serves the page, keeps the documents as files, sends live updates |
| `skills/board/board.py` | The session's command line: reads, writes, the waiter, status, new cards, checks, snapshot, restore |
| `skills/board/snapshot.py` | Writes the md files, and the snapshot of a claude.ai board when one is moved here |
| `commands/board.md` | The `/board` command |
| `tests/test_board.py` | Tests for the server and `board.py`: `python3 -m unittest discover -s tests` |

## Limits

- The page cannot be previewed by Claude, so layout problems are reported by you.
- The page opens only on the machine that runs the session. Access from a phone or another device is not part of
  this version.
- Desktop notifications from the page depend on the browser allowing them. The chime does not.
