# River Board

River Board: every stream of work, one place to steer.

A live management board for a Claude Code session that runs several work streams at once.

Long sessions with parallel work produce long chat reports, and the answers to them become long replies. The
board moves that exchange to a page you keep open beside the session. Claude writes the state of every work
stream to it. You answer on it, per item.

## Quick install

| Step | Where | What to type |
|---|---|---|
| 1. Add the marketplace | a shell | `claude plugin marketplace add roy651/cc-plugins` |
| 2. Install the plugin | a shell | `claude plugin install river-board@cc-plugins` |
| 3. Load it | a session that was already running | `/reload-plugins` (a new session needs nothing) |

To update to a new version later, in this order:

| Step | Where | What to type |
|---|---|---|
| 1. Get the version | a session | `/plugin`, the Marketplaces tab, `cc-plugins`, "Update marketplace" |
| | or a shell | `claude plugin marketplace update cc-plugins`, then `claude plugin update river-board@cc-plugins` |
| 2. Load it | a session that was already running | `/reload-plugins` (closing the `/plugin` panel after an update does this by itself) |
| 3. Restart the board | the session | `/river-board:board` (the server restarts on the new version, the open page reconnects) |

## Quick start

| You want | What to do | What happens |
|---|---|---|
| A board for this project | In a session in the project folder, type `/river-board:board` | The session offers the work streams it would put on the board, opens the page in the browser and becomes the home session |
| To answer Claude | Reply on the card and press Send | The session wakes while the header's chip says "listening" or "running". When it says "away", type "read the board" in the chat |
| A new work stream | The plus button in the header, or `/river-board:board <text>` | A new card with your text as its first note |
| A second session on the same project | Start it with a name of its own ("work on the board as <name>"), then type `/river-board:board` | It joins the board and offers to add its own work streams |
| A session in another folder on the same board | In that folder, type `/river-board:board` and choose the board to join | It lists your other boards, asks whether to open a new board here or join one, and on join works on that board under its own name |
| The board again in a later session | `/river-board:board` | It says what waits for you and starts listening |
| To read the board on your phone (optional) | Tick "Publish a read-only copy to claude.ai" in the cog | The home session publishes a private copy of the open cards on claude.ai, and a red "published" chip beside the title links to it. See [Read-only copy on claude.ai](#read-only-copy-on-claudeai) |
| Meters in the header (optional, once per person) | Run `board.py meters-setup` yourself, in your own terminal | See [Session meters](#session-meters) |

## What you get

- **One card per work stream**, with a status, a stable title and a one-line tagline that says what is new, what
  blocks, or whose move it is. Cards that need you come first, cards with news second.
- **Rename a card**: the pencil after a card's title lets you change the title on the page. Its number stays.
- **Card numbers**: every card has a number, W1, W2 and so on, given once and never reused. Say "merge W3 into W7"
  and Claude knows which cards you mean. A click on the number copies it.
- **Four sides per card**: updates and findings (with "New since you last read", what is running, what is next),
  the items that need you, the raw transcript of that stream (its last five lines, with "Show all"), and your pins.
- **Pins**: pin a block, a transcript line or any text you select on a card, and find it again from the Pins side.
- **Links and paths**: web addresses open in a new tab, and file paths show as chips with a "Copy path" button.
- **Items that need you**: a decision with its options and Claude's recommendation, or an action with the exact
  command and a Copy button. Every item has a reply box and a Send button.
- **A free text box on every card**, and a "New work stream" form (the plus button in the header) to open a stream
  from the page. When more than one session works on the board, the form lets you choose the session, the home
  session first.
- **Replies that wake the session**: while the header's session chip says "listening", a reply you send on the page
  wakes the session with nothing typed in the chat. It says "running" while a card runs or the session works on a
  reply it has read, and "away" when no session listens. A card owned by a second session says whether that session
  is listening.
- **"sent to Claude"**: while a reply or a note on a card waits for Claude to read it, the card's state pill says so.
- **"running" on a read reply**: once Claude has read your reply and until it closes or reopens it, the card's state pill says "running".
- **Parked cards with a due time**: a parked card shows under its title what it waits on and when it is due, in
  your zone, and says when it is overdue. At the due time the session wakes by itself to run its check or ask you.
- **Back from park**: when a card leaves parking, Claude writes where it stands and the next move, shown first in
  "New since you last read" as "Back from park"; `board.py check` names a card that left parking without one.
- **Parked cards carry no open ask**: `board.py check` names a parked card that still has an open or answered item.
- **Checks on every write**: `board.py set`, `update` and `batch` print the check's findings for the cards they wrote.
- **Structure in replies**: Claude's transcript lines and answers, and your own replies, show paragraphs, bullet
  and numbered lists, `inline code`, and fenced blocks as code boxes with a Copy button.
- **Findings that stay current**: the server stamps when a card's Updates and findings were last written, and
  `board.py check` names a card whose transcript ran 5 or more of Claude's lines past them.
- **Cards in a steady order**: by state (your move, running, blocked, idle, parked, done), news first within a
  state, parked cards by due time. When the order changes while you read, the card you look at stays in place.
- **Alerts**: a chime when a new item needs you while the tab is not in front ("Alerts" in the cog, per viewer).
- **An archive** for finished streams, and **a log**: every card's transcript in one timeline, one short line each,
  folded until you open it, and off in the cog if you do not use it.
- **A settings menu** (the cog in the header): change the title or the countdowns, choose whether Claude echoes
  each of your replies in the chat ("Echo my replies in the chat", off by default), and pick a light, dark or
  system theme for your own view.
- **Size and width per viewer** in the cog: Size zooms the whole page to 100, 110, 125, 140 or 150 percent, and
  Width sets the column to Narrow (920 px), Wide (1280 px, the default) or Full (the whole window).
- **A header that keeps to one row**: the title (cut with an ellipsis on a short row, the full title on hover), a
  chip with the number of items that need you, the session chip, the board's last change time ("changed HH:MM", with
  the date when it is not today, and the full time on hover), the meters and the cog. When the row is short, the
  meter labels go first, then the last change time; the session chip always stays. Only when the meters, the Compact
  button and the cog alone are too wide (a phone, a large Size) does it wrap. Countdowns, when set, take a second row, with three
  icon buttons at its right: New work stream, Collapse all and Expand all. Without countdowns those buttons sit left
  of the cog.
- **Colour palettes**: Slate, Paper, Ocean or Contrast, each with a light and a dark set, chosen in the cog per viewer.
- **A time zone per viewer** in the cog: UTC by default, this device's zone, or any name such as `Europe/Berlin`.
- **Times in card text** written as `HH:MM UTC` show in your zone, with the written time on hover.
- **Session meters** in the header: the session's context window, 5 hour quota (blue) and 7 day quota (pink), as your
  status line shows them, after you run one setup command once (see below). Until then the header says "Meters off"
  and its tooltip gives the command.
- **A header that stays in view**: the title row, and the countdown row when there is one, stays at the top while
  you scroll ("Keep the header in view" in the cog, on by default, off on a narrow window).
- **A Compact button** left of the context meter, yellow from 40 percent and red from 70: it asks Claude to save the
  project's state (handoff, memory, cards) first. It never types anything. When it shows "Ready: type /compact", a
  popup on the button says: In the terminal where this Claude session runs, type /compact and press Enter. "Hold: see
  note" means Claude found a gap, and the popup's note says which. Ready and Hold lapse back to "Compact" when the
  context moves or a card changes. With no session listening it shows "Not listening", the popup says why, and it
  asks nothing. The button keeps one width whatever it shows.
- **A read-only copy on claude.ai** (optional, off by default): tick "Publish a read-only copy to claude.ai" in the
  cog, and the home session publishes a private page with the open cards and their asks, to read on your phone. A
  red "published" chip beside the title links to it. See [Read-only copy on claude.ai](#read-only-copy-on-claudeai).

## How it works

The page is served from your machine by a small server, one per project, on 127.0.0.1 only. Every card, item and
transcript line is a file under `.claude/board/data/` in the project folder. The server is the only writer, so
what you type and what Claude writes never overwrite each other. Claude reads and writes through `board.py`, a
command line over the server. After `/board`, Claude runs `board.py wait` in the background: it ends, and wakes
the session, when a reply waits or a parked card comes due on one of that session's cards. Each session waits
under its own name: the server refuses a second waiter under a name that already listens.

A session in another folder can work on the same board. Every server lists its board in
`~/.claude/river-board/boards/` (folder, title and home session, no address or token). When `/board` runs in a
folder with no board and other boards exist, the session lists them and asks whether to open a new board here or
join one. On join, `board.py join` writes `.claude/board.json` in that folder with `"mode": "joined"`, the board's
folder and the session's name, and every `board.py` command there works on the joined board. The data stays in the
home folder. The choice is kept in the folder: delete its `.claude/board.json` to choose again.

You never start or stop the server. `/board` starts it and opens the page once. It ends by itself after 30
minutes with no page open and no waiter. A new server keeps the last one's address, so an open page reconnects by
itself. After a plugin update, the next `board.py` command of the updated plugin restarts a server older than it, and the page
reconnects the same way. It refuses requests from any other web page on your machine.

## Requirements

- Claude Code.
- `python3` (standard library only) and a browser on the same machine.

## Install

See [Quick install](#quick-install). The command is still `/board` (full form `/river-board:board`).

## Use

- Ask for it: "open a board for this work", or `/board open`.
- Answer on the page. While the header's session chip says "listening", your reply wakes the session. When it says
  "away", say "read the board" in the chat.
- `/board <text>` opens a new work stream with that text as its first note.
- `/board title <name>` changes the board's title. A new board takes the project folder's name.
- `/board countdowns daily update 20, smoke 22` shows up to four countdowns in the header's second row, to those
  UTC hours. A new board has none. The cog's "Countdowns" entry makes the same change from the page.
- `/board snapshot` writes `.claude/board/open.md` and `.claude/board/archived.md` for reading, and a full
  `.claude/board/snapshot.json` that `/board restore` can load. The data files stay the source of truth.
- `/board restore <path to snapshot.json>` loads a snapshot into an empty board. It refuses a board that already
  has cards or items.

`.claude/board.json` in the project folder marks the board as local and keeps its title and the home session's
name, so a later session finds the same board. In a new session, `/board` says what waits for you and starts
waiting for your replies.

A board published on claude.ai by version 0.7 or older is moved here on `/board` when you agree: Claude takes a
fresh snapshot of it and loads it into the local board. The old page is left as it is.

## Read-only copy on claude.ai

Tick "Publish a read-only copy to claude.ai" in the cog to read the board away from your Mac. The home session runs
`board.py mirror`, which writes `.claude/board/mirror/index.html`, and publishes that file as a private artifact on
your claude.ai account: the open cards with their state, news, next step and findings, and every open item with its
recommendation and its options as a lettered list, as of the time it was written. While the box is ticked, the session
publishes again after each turn that changed the board's content. The page has no buttons: to answer, type to the
Claude session, for example `W35 A` (or `W36 2 A` on a card with several asks), and the session records your answer
on the board.

The header shows a muted "publishing" chip until the first publish, then a red "published" chip that opens the copy.
Clear the box and the session publishes one last page that says the copy was switched off, with no card text. The
artifact is not deleted. The local board stays the only store. Only the home session publishes, and only when its
session has a publishing tool; otherwise the chip reads "not published" and its tooltip says why.

## Session meters

Claude Code gives the context window and the quotas only to your status line command. Run this once, from any
folder (the page's "Meters off" tooltip shows the exact path):

```
python3 <plugin folder>/skills/board/board.py meters-setup
```

What it changes, after it shows you the change and asks `Proceed? [y/N]` (`--yes` skips the question):

- It writes `~/.claude/river-board/board_meters.py` and `~/.claude/river-board/statusline.py`, and makes a backup
  `~/.claude/settings.json.before-river-board-<time>` first.
- In `~/.claude/settings.json` it sets `statusLine` to `python3 ~/.claude/river-board/statusline.py`. If you already
  have a status line, it keeps its other keys and saves your command in `~/.claude/river-board/wrapped.json`. The
  new script runs your command with the same input and prints its output unchanged. Without one, it prints a plain
  line: model, `ctx`, `5h`, `7d`.
- At every draw, in a project with a board (`.claude/board.json`), it writes the numbers to
  `.claude/board/meters/<session id>.json`. The board's server reads them. No `jq` is needed.

The wrapped command runs through `/bin/sh`, so a status line written as inline zsh- or bash-only syntax should be
moved into a script file first (a script path with a shebang works unchanged).

`board.py meters-setup --undo` puts your previous status line back (or removes `statusLine` if you had none) and
removes `wrapped.json`. The scripts and the backups stay.

A project's own `.claude/settings.json` or `.claude/settings.local.json` with a `statusLine` wins over yours, so
the board is not fed in that project. The setup prints a note when the current folder has one.

If you added the jq line of an older version to your status line script (it contains `.claude/board/meters`), you
can delete it after the setup. The board reads its file too until you do.

The quotas come from the newest draw of any session in the project, the context window from the home session's
own draws (else from the most recent session's, which its tooltip then says). Each meter's tooltip says how old its
numbers are, and the page greys a meter out after 30 minutes.

## Files

| File | What it is |
|---|---|
| `skills/board/SKILL.md` | The protocol Claude follows: the data model, how to write a card, how to read replies |
| `skills/board/board.html` | The page: a generic renderer, served as it is |
| `skills/board/board_server.py` | The local server: serves the page, keeps the documents as files, sends live updates |
| `skills/board/board.py` | The session's command line: reads, writes, the waiter, status, new cards, checks, snapshot, restore, the list of boards and join |
| `skills/board/board_meters.py` | The meters' feed: the status line passes its input to it, and it writes the numbers for the board's server |
| `skills/board/snapshot.py` | Writes the md files, and the snapshot of a claude.ai board when one is moved here |
| `skills/board/mirror.py` | Builds the read-only copy for claude.ai from the board's data files |
| `commands/board.md` | The `/board` command |
| `tests/test_board.py` | Tests for the server and `board.py`: `python3 -m unittest discover -s tests` |
| `tests/test_mirror.py` | Tests for the read-only copy and `board.py mirror` |

## Limits

- The page cannot be previewed by Claude, so layout problems are reported by you.
- The page opens only on the machine that runs the session. From a phone or another device you can only read the
  optional read-only copy on claude.ai, and answer by typing to the session.
- The read-only copy refreshes only at the end of the home session's turns. Cards a joined session writes, and changes
  made in the cog, reach it at the home session's next turn. The "published" chip's tooltip gives the copy's time.
- Desktop notifications from the page depend on the browser allowing them. The chime does not.
- Joining a board from another folder works only for the same user on the same machine. The list shows every board
  of this user, and nothing is joined without your yes.
- The meters stay per session: the header shows the home session's context window, not a joined session's.
