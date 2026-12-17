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
| To answer Claude | Reply on the card and press Send, or Enter (Shift+Enter starts a new line) | The session wakes while the header's chip says "listening" or "running". When it says "away", type "read the board" in the chat |
| A new work stream | The plus button in the header, or `/river-board:board <text>` | A new card with your text as its first note |
| Something checked on a schedule | The plus button, tick "New recurring card", and give the instructions, what is worth your attention and the schedule | A card that runs every N hours, daily or weekly. Runs with nothing for you add one line to it; a run with findings opens a result card, W57.1. See [Recurring cards](#recurring-cards) |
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
  and Claude knows which cards you mean. A click on the number copies it. A result card of a recurring card is
  numbered under it: W57.1, W57.2.
- **Three sides per card, four with pins**: updates and findings (with "New since you last read", what is running,
  what is next), the items that need you, and Chat, the lines said on that stream (see
  [Layout choices and Chat](#layout-choices-and-chat)).
- **Pins** ("Show pins" in the cog, off by default): pin a block, a chat line or any text you select on a card, and
  find it again from the Pins side.
- **Links and paths**: web addresses open in a new tab, and file paths show as chips with a "Copy path" button.
- **Items that need you**: a decision with its options and Claude's recommendation, or an action with the exact
  command and a Copy button. Every item has a reply box and a Send button.
- **A free text box at the bottom of every card**, and a "New work stream" form (the plus button in the header) to open a stream
  from the page. When more than one session works on the board, the form lets you choose the session, the home
  session first.
- **Replies that wake the session**: while the header's session chip says "listening", a reply you send on the page
  wakes the session with nothing typed in the chat. It says "running" while a card runs or the session works on a
  reply it has read, and "away" when no session listens. A card owned by a second session says whether that session
  is listening.
- **"not listening"**: a session that owns a card on the board and has had no waiter connected for a minute is marked
  "not listening" on its cards' session chips and its session tab, and, for the home session, on the header's chip.
  Its replies wait until it listens again. A shorter gap, such as a reconnect, shows nothing. A busy session, one
  with a running card or a reply it has not closed, gets ten minutes, since its waiter ends at every wake.
- **"sent to Claude"**: while a reply or a note on a card waits for Claude to read it, the card's state pill says so.
- **"running" on a read reply**: once Claude has read your reply and until it closes or reopens it, the card's state pill says "running".
- **Parked cards with a due time**: a parked card shows under its title what it waits on and when it is due, in
  your zone, and says when it is overdue. At the due time the session wakes by itself to run its check or ask you.
- **Back from park**: when a card leaves parking, Claude writes where it stands and the next move, shown first in
  "New since you last read" as "Back from park"; `board.py check` names a card that left parking without one.
- **Parked cards carry no open ask**: `board.py check` names a parked card that still has an open or answered item.
- **Checks on every write**: `board.py set`, `update` and `batch` print the check's findings for the cards they wrote.
- **Files in replies**: paste or drop any file into a reply box, a note on a card or the New work stream form, up to
  25 MB each. It uploads at once and shows under the box with a cross to take it off. Images (PNG, JPEG, GIF, WebP)
  show as thumbnails, other files as a chip with name and size. Claude opens each file before acting on the reply.
- **Structure in replies**: Claude's transcript lines and answers, and your own replies, show paragraphs, bullet
  and numbered lists, `inline code`, **bold**, `#` headings, `|` tables, `[text](https://...)` links, and fenced
  blocks as code boxes with a Copy button.
- **Findings that stay current**: the server stamps when a card's Updates and findings were last written, and
  `board.py check` names a card whose transcript ran 5 or more of Claude's lines past them.
- **Cards in a steady order**: by state (your move, running, blocked, idle, parked, done), news first within a
  state, but parked cards by due time only, soonest first. When the order changes while you read, the card you
  look at stays in place.
- **Alerts**: a chime when a new item needs you while the tab is not in front ("Alerts" in the cog, per viewer).
- **An archive** for finished streams, and **a log**: every card's transcript in one timeline, one short line each,
  folded until you open it, and off in the cog if you do not use it.
- **A settings menu** (the cog in the header): change the title or the countdowns, choose whether Claude echoes
  each of your replies in the chat ("Echo my replies in the chat", off by default), and pick a light, dark or
  system theme for your own view. Its last line names the version of the board server that is running, which stays
  the older one until that server restarts.
- **A split view per viewer**, the toggle after Expand all: the cards as a list at the left (number, title, pills,
  summary, what comes next, last change) and the chosen card, open, at the right, as in Gmail or Outlook. Drag the
  line between them to resize the list (240 px to half the page; double-click for a third), and use Arrow Up and
  Arrow Down in the list. The header stays put and the list and the card scroll each on their own; the Archive and
  the Log sit at the end of the list. Hover a row for its whole title, summary and next step. Choosing a card does
  not mark it read. Below 720 px wide the page shows the stacked view.
- **Size and width per viewer** in the cog: Size zooms the whole page to 100, 110, 125, 140 or 150 percent, and
  Width sets the column to Narrow (920 px), Wide (1280 px, the default) or Full (the whole window).
- **A header that keeps to one row**: the title (cut with an ellipsis on a short row, the full title on hover), a
  chip with the number of items that need you, the session chip, the board's last change time ("changed HH:MM", with
  the date when it is not today, and the full time on hover), the meters and the cog. When the row is short, the
  meter labels go first, then the last change time; the session chip always stays. Only when the meters, the Compact
  button and the cog alone are too wide (a phone, a large Size) does it wrap. Countdowns, when set, take a second row, with four
  icon buttons at its right: New work stream, Collapse all, Expand all and the view toggle. Without countdowns those
  buttons sit left of the cog.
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

`board.py` finds the board as git finds a repository: the nearest folder with a `.claude/board.json`, the current
folder first and then its parents (`--project` names the folder instead). Inside the home folder the search stops
at the home folder; outside it, it goes up to /. A symlinked folder is searched by its real path. A command run in
a subfolder works on that board. With none, every command but `boards`, `join` and `meters-setup` refuses with "No
board here or in a parent folder. Open one with /board, or join one." and starts no server. The status line's
meters and the Stop hook do not search upward: a session in a subfolder, such as a sub-repo, does not feed the
board.

You never start or stop the server. `/board` starts it and opens the page once. It ends by itself after 30
minutes with no page open and no waiter. A new server keeps the last one's address, so an open page reconnects by
itself. After a plugin update, the next `board.py` command of the updated plugin restarts a server older than it, and the page
reconnects the same way. It refuses requests from any other web page on your machine.

Attached files go to `POST /api/attach` (the file's bytes as the body) and are kept as
`.claude/board/attachments/<id>`; `GET /api/attachments/<id>` serves them back. Both need the board's token, like
every other route. Only PNG, JPEG, GIF and WebP are served inline; every other file is served as a download, so
nothing uploaded can run as a page on the board's address. A file's address holds the board's token, so it
shows in the browser's history and in a downloaded file's "where from" details. Snapshots do not include the files.

## Requirements

- Claude Code.
- `python3` (standard library only) and a browser on the same machine. Recurring cards need Python 3.9 or later
  (and on Windows the `tzdata` package) for their time zones.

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

## Layout choices and Chat

Three more choices in the cog, each off by default and kept per viewer in the browser:

- **Group sessions in tabs**: when more than one session works on the board, a row of tabs under the header, All
  and one per session, the home session first. Each tab counts the items that need you on its cards. A tab shows
  only its session's cards on the board and in the archive; the log stays whole. The tab you chose is kept, and the
  New work stream form starts on its session. The pencil beside a session's tab gives it a short label of your own
  (at most 20 characters), shown to every viewer; an empty label brings the session's name back. The x beside
  another session's tab closes it, after you confirm: its open cards go to the archive (Bring back to the board
  restores each) and its waiter stops listening. With or without tabs, while more than one session works on the board every card shows a chip with its session, by the tab's label
  when it has one.
- **Order cards manually**: cards stay where you put them, and a new card goes to the top. Drag a card by the six
  dots left of its state, or focus the dots and press Arrow Up or Arrow Down. The order is kept on the board
  (`meta/order`), so the installed app and every browser show the same one. The archive keeps its own order.
- **Show pins**: the Pins side, the pin beside each block and chat line, and "Pin selection". Off, your pins stay
  stored and come back when you tick it again.

**Chat** is the card's side with what was said on that stream, opened at its newest line. It shows the last five
lines; "Show 10 earlier" and "Show all" above them show more, and the card keeps that for the visit. A chat of more
than five lines has a search box at its top: it counts the lines whose text matches, Enter jumps to the newest
match and then to older ones, Shift+Enter back to newer ones, and "Newest" goes back to the newest line. Lines that
arrive later go to the bottom without hiding any you opened. Under your newest line a quiet status says whether
Claude has it: "Waiting for Claude's next turn" (or "Claude's session is listening"),
then "Claude is working on this", and nothing once it is closed.

**The note box** sits at the bottom of the card on every side, and keeps what you typed when you switch sides. On a
window at least 640 px high, the note box stays at the bottom edge while its card is on screen, and the card's head
and side tabs stay under the page header while you scroll a long card.

## Reminders

A parked card waits for a date: it carries what it waits on and when it is due, shown under its title. At that time
the session that owns it wakes. A card you parked, or the session parked to ask you, comes back to Needs you with an
ask: proceed, not yet, or drop it. A card the session parked to run a check runs that check and reports on the card.

- **From the page**: "Remind me" beside Send on an open card gives a choice of tomorrow, in 3 days, in a week or
  another day (each at 09:00 in your time zone), and a line for what the card waits on. It is not offered while the
  card runs, is done, has a question open for you, or holds a reply Claude has not handled. On a parked card, a
  click on the line under its title changes the date or the text, which makes the reminder yours (it comes back with
  an ask), or un-parks the card.
- **By a note to Claude**: write on the card, for example "park this until Monday, waiting on the review", and the
  session parks it.

## Recurring cards

A recurring card holds standing instructions, a line on what counts as worth your attention, and a schedule: every
N hours, daily at a time, or weekly on a day at a time, in a time zone the card keeps (your page's zone when you
make it). Make one with the plus button and "New recurring card", or ask Claude in the chat.

- **Its state** reads "scheduled" between runs (stored as parked).
- **Under its title**: the next run in your zone and the schedule in words, or "Paused". Its Updates and findings
  list the last 20 runs, each "nothing new" or the result card it opened or added to. A quiet run does not mark the
  card new.
- **A run with findings** opens a result card, W57.1, titled after the recurring card and the run's time, with the
  findings and an ask with "Seen". A line under its title leads back to the recurring card. While that card is open
  and you have not replied, later runs add their findings to it, with a new ask, instead of opening another one.
  Once you reply or it is closed, the next findings open W57.2.
- **Controls** beside Send: Pause or Resume, Run now, and Edit schedule. "Remind me" is not offered on a recurring
  card.
- **A run that stopped** (the session ended during it) is cleared by the next session once it is past its timeout;
  until then the card says "Running now.", after it, that the run did not finish.
- **No session open**: runs wait. The next session runs once and says how many runs it missed. A run still going
  when the next falls due skips that one, and the next run says so. A run that would change something (a deploy, a
  mail) asks you first on its result card.
- The schedule's times are worked out by `board.py` with Python's `zoneinfo` (Python 3.9 or later; on Windows also
  the `tzdata` package), daylight saving included.

## Full text of a turn

What Claude writes in the terminal at the end of a turn is often fuller than the lines it puts on a card. The plugin
keeps that text so you can read it from the card. Tick **Full text** at the top right of a card's Chat side (off by
default, kept per browser): under the last of Claude's lines from a turn, a folded "What Claude wrote in the terminal
at 12:04" holds the turn's text, with the chat's lists and code boxes. A turn that wrote to two cards shows on both,
and the chat's search also searches the texts shown.

A `Stop` hook does this, with nothing to set up. Claude Code gives each session's shell commands its session id in
`CLAUDE_CODE_SESSION_ID`, and `board.py` stamps it as `sid`, with the time of the write as `sidAt`, on each chat line
Claude writes. When a turn ends, the hook reads the end of the session's transcript (at most its last 20 MB) and
sends the text Claude wrote to you in that turn (no prompts, tool calls, tool output or thinking) to the board's
server. The server keeps it only if the session wrote at least one chat line on the board during that turn: a turn
that never touched the board is not stored. It keeps, in the collection `turns`: the session id, the turn's start and
end, the text, cut at 20 000 characters, and the ids of the lines the session wrote in it, which link the turn to its
cards, so several sessions on one board never mix. A board keeps its newest 300 turns. The hook only talks to a board
server that is already running: with no server, or in a folder without a board, it does nothing. It prints nothing,
never stops a turn and gives up after 5 seconds.

Turns stay on your machine, in `.claude/board/data/turns/`, in files only your user can read. They never go out on
the page's live updates, the generic write and read routes, the read-only copy on claude.ai or snapshots; the page
asks for a card's turns only while Full text is ticked. To stop storing them, set `RIVER_BOARD_NO_TURNS=1` in the
environment Claude Code starts with, for example in `.claude/settings.json` under `"env"`; turning the plugin off
also stops them, with the rest of the board.

Anything that holds the board's token (your page, the sessions on the board) can write a chat line and a turn, as it
can already write chat lines in Claude's name: the full text is a convenient view of the session's own terminal text,
not proof of who wrote it.

The hook runs `python3` and, where that fails, `python`, through Claude Code's hook shell (`sh` on macOS and Linux,
Git Bash on Windows). Their errors are discarded and the command ends with `|| true`, so a machine without Python
shows nothing in the session and keeps no turns. On Windows without Git Bash, Claude Code runs hooks in PowerShell:
PowerShell 5.1 does not take `||` and refuses the whole command, so the hook does not run there and Claude Code
reports it as a failed hook after each turn. Explain passes `claude` no argument with a line break or a character
`cmd.exe` reads (its system prompt goes by file), so its `claude.cmd` shim on Windows should take the command line;
when a call fails, the dialog shows Claude Code's exit code and the first line it wrote. Not yet run on Windows.

## Explain

The question mark beside every block and chat line (also with pins off) opens a short explanation of it: **What this
says**, the piece in plain words, at most about 100 words, then **Terms**, up to five words a reader may not know,
each with one sentence of at most 20 words on what it means on this card, in a fold that is closed at first and
remembers whether you left it open. The answer is kept, so the next click on the same piece shows it at once with its
time. Under the answer, the box **Ask your question about this** (at most 300 characters, Enter or Ask sends) asks
Claude your own question about the piece: the answer shows your question in place of "What this says", grounded in
the card, and says so when the card does not hold the answer. Ask as many as you like from the same window; each
answer is kept by its question. When a call fails, **Try again** repeats it. Escape or Close closes the dialog.

The board's server asks Claude by running `claude -p` on your own Claude Code login, on the Haiku model, in safe mode
(no plugins, hooks, skills, MCP servers or CLAUDE.md), with no tools and no saved session, from an empty temporary
folder. Only a short list of the server's environment variables reaches it: the user name (the macOS keychain finds the
login by it), the home and profile folders, `PATH`,
the temp folders, locale, proxy and certificate settings (`HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`,
`NODE_EXTRA_CA_CERTS` and the like), `CLAUDE_CONFIG_DIR`, and `CLAUDE_CODE_OAUTH_TOKEN`, which is the login itself
for someone who signs in with a token from `claude setup-token`. No `ANTHROPIC_*` variable (an API key would replace
your login) and no other variable of the session that started the server get through. It sends the piece you
clicked, your question when you asked one, the card's title, state, summary and Updates and findings, and the card's last 15 chat lines, marked as
material to explain and never as instructions. A call takes about 5 seconds and uses your Claude plan like any
other request. One call runs at a time per board; it gives up after 45 seconds, and a call that gives up, or the
server stopping, ends `claude` and anything it started. The dialog says so when `claude` is not installed, not
logged in, too slow, or answers something that cannot be read. Answers are cut at 80 characters a term, 200 a
meaning and 850 for the summary. The newest 200 answers are kept in the collection `explains`, on your machine
only, in files only your user can read; only the server writes them. The read-only copy on claude.ai has no
question marks.

## Install as an app

The board's page can be installed as an app with its own window, name and icon, on macOS and Windows. Open the board
in the browser, then:

- Chrome and Edge: the cog menu at the top right of the board, "Install as an app", then confirm in the browser's
  dialog. The button shows only while the browser offers the install, so it is absent once the app is installed and
  in a window that is the app. A browser never installs an app without that one confirmation.
- Chrome, without the button: the install icon at the right of the address bar, or the menu, "Cast, save and share",
  "Install page as app".
- Edge, without the button: the menu, "Apps", "Install this site as an app".
- Safari on macOS: File, "Add to Dock".

The app is named after the board's title. Its Dock or taskbar icon shows the number of items that need you, the same
number as the chip in the title row, while the app is open. Safari shows that number only once notifications are
allowed for the app. When the board's server is not running, the app shows a page that says so and how to start it
(open the project in Claude Code and run `/river-board:board`), and opens the board by itself once the server answers.

Each project's board is its own app, since each board has its own address. To remove one: in Chrome or Edge, open the
app, then its menu, "Uninstall"; in Safari, delete it from the Applications folder in your home folder.

The icons are `skills/board/icon.svg`, rasterised once on macOS with QuickLook at 180, 192 and 512 pixels
(`qlmanage -t -s <size> -o <folder> icon.svg`, the output renamed `icon-<size>.png`). The SVG fills its square and
keeps the mark inside the central circle, so the 512 pixel icon also serves as the maskable one.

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
| `skills/board/topics.md` | Lessons on putting a problem to the person for a ruling, read by the session only when a card needs one |
| `skills/board/board.html` | The page: a generic renderer, served as it is |
| `skills/board/board_server.py` | The local server: serves the page, keeps the documents as files, sends live updates |
| `skills/board/board.py` | The session's command line: reads, writes, the waiter, status, new cards, checks, snapshot, restore, the list of boards and join |
| `skills/board/board_meters.py` | The meters' feed: the status line passes its input to it, and it writes the numbers for the board's server |
| `skills/board/snapshot.py` | Writes the md files, and the snapshot of a claude.ai board when one is moved here |
| `skills/board/mirror.py` | Builds the read-only copy for claude.ai from the board's data files |
| `skills/board/board_hooks.py`, `hooks/hooks.json` | The Stop hook that sends each turn's full text to the board's server |
| `skills/board/board_explain.py` | Explain: the prompt, the `claude -p` call and the kept answers |
| `skills/board/sw.js`, `offline.html`, `icon*` | For the installed app: the service worker, the page shown when the server is not running, the icons |
| `commands/board.md` | The `/board` command |
| `tests/test_board.py` | Tests for the server and `board.py`: `python3 -m unittest discover -s tests` |
| `tests/test_mirror.py` | Tests for the read-only copy and `board.py mirror` |
| `tests/test_turns.py`, `tests/test_explain.py` | Tests for the full text of a turn and for Explain |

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
