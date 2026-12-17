"""The session's side of the board: reads and writes through the board's local server, waits for replies, and does
the board's clerk work without a model.

Usage: python3 board.py [--project <folder>] <command> ...

  start                         start the server when it is not running, and open the page when no page is open
  get <collection> <id>         one document as {"id", "data", "version"}
  list <collection>             every document of a collection, one per line
  query <collection> [field=value ...]
                                the documents whose fields equal the values (a value is read as JSON when it can be)
  set <collection> <id> (--data <json> | --file <path>) [--if-version <n>]
  update <collection> <id> (--data <json> | --file <path>) [--if-version <n>]
                                an update merges nested objects; --if-version refuses the write when the document moved on
  batch <writes.json>           a list of {"op": "set" | "update" | "delete", "collection", "doc_id", "data" or
                                "file_path", "if_version"}, written all or nothing
  wait --session <name>         ends when a reply waits, a parked card falls due, or a recurring card's run is past
                                its timeout, on a card that session owns, and prints them
  status [--session <name>]     open and answered items per owned card, parked cards with their due time, stale
                                cards, cards without a number
  new-card <id> <title> [--owner <name>] [--parent <id>]
                                makes a card with the next card number; with --parent, a result card numbered under
                                that card (W<n>.<k>), owned by the parent's session unless --owner says otherwise
  next-due <id>                 for a recurring card: {"stream", "due" (the next run strictly after now, ISO UTC),
                                "missed" (runs that fell between the card's due and now), "duringRun" (runs that fell
                                due since the run marked running started), "running" (null, "alive" or "dead": a run
                                marked running past its timeout)}
  check [--session <name>]      the checks of the skill's "Before a report" that need no judgement
  snapshot                      writes open.md, archived.md and snapshot.json into .claude/board/
  mirror [--off]                writes the read-only copy for claude.ai to .claude/board/mirror/index.html and prints
                                {"path", "hash", "changed", "cards", "asks"}; --off writes the switched-off page.
                                It never publishes and never writes meta/mirror
  restore <snapshot.json>       loads a snapshot into a board that has no cards and no items
  meters-setup [--undo] [--yes] run once by the person: makes the status line feed the board's meters (see
                                "Session meters" in the skill); --undo puts the previous status line back
  boards                        the other boards of this user on this machine, one JSON line each
  join <folder> --session <name>
                                makes this folder work on the board of <folder>, as the session <name>

The project folder is the one --project names, else the nearest folder that holds .claude/board.json, the current
folder first and then its parents (as git finds a repository). Inside the home folder the search stops at the home
folder; outside it, it goes up to /. A symlinked folder is searched by its real path. With no such folder, every
command but meters-setup, boards and join refuses, and starts no server and creates nothing. boards, join and
meters-setup work on the current folder, or the one --project names. In a folder that joined another folder's board,
every command but meters-setup works on that board. Every command but meters-setup, boards, join and mirror starts
the server when it is not running, and restarts it when it runs an older version of the plugin. mirror reads the data
files.
"""

import argparse
import http.client
import json
import os
import shutil
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import board_platform
import mirror
import snapshot
from board_server import ATTACHMENT_NAME, parkable, plugin_version, registry_dir

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python before 3.9
    ZoneInfo = None

HERE = Path(__file__).resolve().parent
STREAM_TIMEOUT = 30       # seconds without a line from the server, pings included, before the waiter reconnects
DUE_MARGIN = 0.1          # seconds the waiter reads past a due time, so the card counts as due when the read ends
NAME_TAKEN_SECONDS = 15   # a dead session's waiter holds its name until the server's next ping, up to 10 s
STOP_SECONDS = 5
STALE_AFTER = timedelta(hours=24)
BLOCK_LINES_MAX = 30
P_BLOCK_CHARS_MAX = 400         # a p block longer than this reads as a wall of text: the write and check name it
UNBROKEN_TEXT_CHARS_MAX = 600   # an item's answer or a transcript line longer than this with no line break, the same
LINES_BEHIND_MAX = 5      # Claude's transcript lines after the last write of a card's blocks before check reports it
# A `resume` line written in the same batch that takes a card out of parking carries the session's time, which comes
# before the server's `unparkedAt` stamp. A line up to this long before the stamp still counts.
RESUME_MARGIN = timedelta(minutes=5)
STATUS_LINES_MAX = 40
COMPACT_MAX_AGE = timedelta(minutes=30)  # a compact request older than this is not acted on
# A recurring card's run still marked running after twice its period, kept between these bounds, counts as dead.
RUN_TIMEOUT_MIN = timedelta(hours=1)
RUN_TIMEOUT_MAX = timedelta(hours=6)
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]  # repeat.day 0 to 6
NO_BOARD = "No board here or in a parent folder. Open one with /board, or join one."


# The server.

def board_dir(project):
    return project / ".claude" / "board"


def read_server_file(project):
    try:
        return json.loads((board_dir(project) / "server.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def request(server, method, path, body=None, timeout=30):
    connection = http.client.HTTPConnection("127.0.0.1", server["port"], timeout=timeout)
    headers = {"X-Board-Token": server["token"], "Content-Type": "application/json"}
    connection.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
    response = connection.getresponse()
    answer = json.loads(response.read() or b"{}")
    connection.close()
    return response.status, answer


def ping(server):
    """The server's answer to a ping, or None when it does not answer."""
    try:
        status, answer = request(server, "GET", "/api/ping", timeout=2)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return answer if status == 200 else None


def version_tuple(text):
    try:
        return tuple(int(part) for part in text.split("."))
    except (AttributeError, ValueError):
        return None


def older_than_plugin(ping_answer):
    """True when the running server's version is below this plugin's. A ping with no version comes from a server
    older than versions in the ping. An unreadable version on either side counts as not older."""
    mine = version_tuple(plugin_version())
    if mine is None:
        return False
    if "version" not in ping_answer:
        return True
    theirs = version_tuple(ping_answer["version"])
    return theirs is not None and theirs < mine


def lock_free(project):
    with open(board_dir(project) / "server.lock", "a") as lock:
        if not board_platform.lock_exclusive(lock):
            return False
        board_platform.unlock(lock)
        return True


def ask_to_stop(server):
    """Asks the server to stop between two writes. True when it took the request, or when nothing listens any more
    (the connection is refused, or closed before the answer: another command stopped it first). False when the server
    answering on that address is another process. None when it does not know the request (a server older than
    0.20.0) or does not answer in time."""
    try:
        status, _ = request(server, "POST", "/api/stop", {"pid": server["pid"]}, timeout=5)
    except (ConnectionRefusedError, ConnectionResetError):
        return True  # RemoteDisconnected, a closed connection before the answer, is a ConnectionResetError
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return {200: True, 409: False}.get(status)


def stop_server(project, server):
    """Stops a server that has just answered the ping, and waits until it no longer answers and its lock is free.
    Another command may replace the server in the meantime: a server that answers and is not older ends the wait.
    A server that does not know the stop request is ended from outside: with SIGTERM on POSIX, which it handles
    between two writes, and with taskkill on Windows."""
    if ask_to_stop(server) is None:
        board_platform.terminate(server["pid"])
    for _ in range(STOP_SECONDS * 10):
        time.sleep(0.1)
        answer = ping(server)
        if answer is not None and not older_than_plugin(answer):
            return
        if answer is None and lock_free(project):
            return
    sys.exit("The old board server (pid " + str(server["pid"]) + ") did not stop within " + str(STOP_SECONDS) + " seconds. Stop it and run the command again.")


def connect(project):
    """The running server's port and token. Starts the server when none answers, and replaces a running server
    older than this plugin."""
    server = read_server_file(project)
    running = ping(server) if server else None
    if running is not None and not older_than_plugin(running):
        return server
    if running is not None:
        stop_server(project, server)
    board_dir(project).mkdir(parents=True, exist_ok=True)
    log = open(board_dir(project) / "server.log", "a")
    board_platform.spawn_detached([sys.executable, str(HERE / "board_server.py"), "--project", str(project)], log)
    for _ in range(50):
        time.sleep(0.1)
        server = read_server_file(project)
        started = ping(server) if server else None
        if started is not None:
            if running is not None:
                print("Restarted the board server: version " + str(running.get("version", "0.8.0 or older")) + " to " + str(started.get("version", "0.8.0 or older")) + ".", file=sys.stderr)
            return server
    sys.exit("The board server did not start. See " + str(board_dir(project) / "server.log"))


def checked(status, answer):
    if status != 200:
        sys.exit("Refused (" + str(status) + "): " + str(answer.get("error")))
    return answer


def get_doc(server, collection, doc_id):
    status, answer = request(server, "GET", "/api/docs/" + collection + "/" + quote(doc_id, safe=""))
    return None if status == 404 else checked(status, answer)


def list_docs(server, collection):
    return checked(*request(server, "GET", "/api/docs/" + collection))["docs"]


def write(server, writes):
    return checked(*request(server, "POST", "/api/write", {"writes": writes}))["results"]


def news_lines(server, writes):
    """A transcript line for each card whose `news` these writes change without saying it in the transcript.

    "New since you last read" falls back to a card's `news` when no transcript line came with the update. `news`
    is one field, overwritten by the next update, so without a line of its own that text would be gone once read.
    """
    spoken = {w["data"].get("stream") for w in writes
              if w.get("collection") == "talk" and w.get("op") == "set" and (w.get("data") or {}).get("who") == "claude"}
    lines = []
    for index, entry in enumerate(writes):
        data = entry.get("data") or {}
        news = data.get("news")
        stream = entry.get("doc_id")
        if entry.get("collection") != "streams" or entry.get("op") not in ("set", "update") or not news or stream in spoken:
            continue
        current = get_doc(server, "streams", stream)
        if current is not None and current["data"].get("news") == news:
            continue
        at = data.get("updatedAt") or iso(utc_now())
        doc_id = "news-" + stream[:12] + "-" + "".join(c for c in at if c.isdigit()) + "-" + str(index)
        lines.append({"op": "set", "collection": "talk", "doc_id": doc_id,
                      "data": {"stream": stream, "who": "claude", "kind": "update", "at": at, "text": news}})
        spoken.add(stream)
    return lines


def stamp_session(writes):
    """Stamps each of Claude's transcript lines these writes add with `sid`, the Claude Code session id that Claude
    Code puts in CLAUDE_CODE_SESSION_ID for the session's shell commands, and `sidAt`, the time of this write. The
    plugin's Stop hook keeps a turn's full text only for a session that wrote a line during the turn, found by these
    two fields. Without the variable the writes stay as they are."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    written = utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")
    for entry in writes if sid else []:
        data = entry.get("data")
        if entry.get("collection") == "talk" and entry.get("op") in ("set", "add") and isinstance(data, dict) and data.get("who") == "claude":
            data["sid"], data["sidAt"] = sid, written
    return writes


def read_board(server):
    """Every collection as a list of documents, each its fields with the id added."""
    return {name: [dict(doc["data"], id=doc["id"]) for doc in list_docs(server, name)] for name in snapshot.COLLECTIONS}


def pointer(project):
    """The folder's .claude/board.json, or {} when there is none or it is not a JSON object."""
    try:
        found = json.loads((project / ".claude" / "board.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def board_folder(project):
    """The folder whose board the commands work on, and the session status and check default to. A folder whose
    pointer has mode "joined" works on the board of the folder it names, as the session it names."""
    here = pointer(project)
    if here.get("mode") != "joined":
        return project, here.get("session")
    joined = here.get("board")
    joined_mode = pointer(Path(joined)).get("mode") if isinstance(joined, str) else None
    if joined_mode == "joined":
        sys.exit("The board this folder joined (" + joined + ") is itself joined to another board. Write the home board's folder as \"board\" in .claude/board.json here.")
    if joined_mode != "local":
        sys.exit("The board this folder joined (" + str(joined) + ") is gone. Delete .claude/board.json here to open a new board.")
    return Path(joined).resolve(), here.get("session")


# Other boards of this user, and joining one.

def same_folder(one, other):
    """True for one folder under two spellings, such as two letter cases on a case-insensitive disk."""
    try:
        return os.path.samefile(one, other)
    except OSError:
        return one == other


def is_running(server):
    """True when a server file names a port and a token, and its server answers the ping."""
    usable = isinstance(server, dict) and isinstance(server.get("port"), int) and isinstance(server.get("token"), str)
    return usable and ping(server) is not None


def list_boards(project):
    """Prints the registered boards other than this folder's, one JSON line each, with title and home session read
    fresh from their pointers. An entry whose folder has no local board any more is removed. A folder registered
    under two spellings is printed once, the first by sorted path. Starts no server."""
    folder = registry_dir()
    entries = []
    for path in folder.glob("*.json") if folder.is_dir() else []:
        try:
            entries.append((Path(json.loads(path.read_text(encoding="utf-8"))["project"]).resolve(), path))
        except (OSError, ValueError, KeyError, TypeError):
            continue  # unreadable: left as it is
    found = []
    for other, path in sorted(entries, key=lambda entry: str(entry[0])):
        if same_folder(other, project) or any(same_folder(other, Path(entry["project"])) for entry in found):
            continue
        other_pointer = pointer(other)
        if other_pointer.get("mode") != "local":
            path.unlink(missing_ok=True)
            continue
        found.append({"project": str(other), "title": other_pointer.get("title"), "session": other_pointer.get("session"),
                      "running": is_running(read_server_file(other))})
    for entry in found:
        print(json.dumps(entry, ensure_ascii=False))


def join(project, folder_text, session):
    """Writes this folder's pointer to the board of another folder. Starts no server."""
    here = project / ".claude" / "board.json"
    if here.exists():
        sys.exit("This folder has a .claude/board.json already. Nothing was changed.")
    joined = Path(folder_text).expanduser().resolve()
    if joined == project:
        sys.exit("A folder cannot join its own board. Nothing was changed.")
    joined_pointer = pointer(joined)
    if joined_pointer.get("mode") != "local":
        sys.exit(str(joined) + " has no local board to join. Nothing was changed.")
    session = session.strip()
    if not session:
        sys.exit("Give this session a name with --session. Nothing was changed.")
    if session == joined_pointer.get("session"):
        sys.exit(session + " is the home session of that board. Choose another name. Nothing was changed.")
    here.parent.mkdir(parents=True, exist_ok=True)
    here.write_text(json.dumps({"mode": "joined", "board": str(joined), "session": session}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Joined the board '" + str(joined_pointer.get("title") or "") + "' of " + str(joined) + " as the session " + session + ".")


# Cards, items and ownership, as the skill defines them.

def owns(card, session, home):
    """A card with no owner belongs to the home session."""
    return (card.get("owner") or home) == session


def unseen(item):
    """A reply Claude has not read yet: Claude stamps seenAt when it reads one. Times are compared as times, since
    the page writes milliseconds and the session does not."""
    if item.get("status") != "answered":
        return False
    seen, replied = parse_time(item.get("seenAt")), parse_time(item.get("repliedAt"))
    return seen is None or (replied is not None and replied > seen)


def waits_for_due(card):
    """A parked card in play with a due time the session has not handled yet: at the wake-up it writes the due text it
    handles as dueHandled."""
    if card.get("state") != "parked" or card.get("archived"):
        return False
    return parse_time(card.get("due")) is not None and card.get("dueHandled") != card.get("due")


def is_overdue(card, now):
    return waits_for_due(card) and parse_time(card["due"]) <= now


def has_number(card):
    return isinstance(card.get("no"), int) and not isinstance(card.get("no"), bool)


def card_label(card):
    """W<no>, or W<no>.<sub> for a result card numbered under its recurring card. Empty for a card without a number."""
    if not has_number(card):
        return ""
    sub = card.get("sub")
    return "W" + str(card["no"]) + ("." + str(sub) if isinstance(sub, int) and not isinstance(sub, bool) else "")


def number_key(card):
    """Sorts cards by number, a recurring card before its result cards, and cards without a number last."""
    return (not has_number(card), card["no"] if has_number(card) else 0, whole_number(card.get("sub")))


def card_name(card):
    return (card_label(card) + " " if has_number(card) else "") + str(card.get("title") or card["id"])


def meta_board(board):
    return next((m for m in board["meta"] if m["id"] == "board"), {})


def parse_time(text):
    """An ISO time as a UTC datetime, or None. A time without a zone counts as UTC."""
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def utc_now():
    return datetime.now(timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# Recurring cards. A card with `repeat` runs on a schedule: every N hours (elapsed hours), or daily or weekly at a wall
# time in a named zone. Only this code turns a schedule into a due time; the page never does.

class ScheduleError(Exception):
    """A schedule that cannot be turned into a time: no zoneinfo, an unknown zone, or a bad shape."""


def schedule_zone(repeat):
    if ZoneInfo is None:
        raise ScheduleError("This Python has no zoneinfo (it came with Python 3.9), so a schedule cannot be turned into a time. Run board.py with Python 3.9 or later.")
    name = repeat.get("tz")
    try:
        return ZoneInfo(name)
    except Exception:
        raise ScheduleError("The schedule's zone " + json.dumps(name) + " is not a zone this machine knows. On Windows, install the tzdata package; else write an IANA name such as Europe/London.")


def wall_time(day, at, zone):
    """The UTC moment of a wall time HH:MM on a day in a zone. A wall time that occurs twice (clocks going back) is the
    first one. A wall time that does not exist (clocks going forward) moves to the first moment after it, the end of
    the gap."""
    hour, minute = (int(part) for part in at.split(":"))
    wall = datetime(day.year, day.month, day.day, hour, minute)
    moment = wall.replace(tzinfo=zone).astimezone(timezone.utc)  # fold 0: the first of two, or past the gap
    if moment.astimezone(zone).replace(tzinfo=None) == wall:
        return moment
    # In a gap, fold 1 reads the wall time with the offset after the change, which lands before the gap. The gap's
    # end is the first whole minute from there whose wall time is past the one asked for.
    moment = wall.replace(tzinfo=zone, fold=1).astimezone(timezone.utc)
    while moment.astimezone(zone).replace(tzinfo=None) <= wall:
        moment += timedelta(minutes=1)
    return moment


def next_run(repeat, after, anchor=None):
    """The first run of the schedule strictly after `after`, as a UTC datetime. An hours schedule counts whole periods
    from `anchor` (the card's previous due) so its runs do not drift, or from `after` when there is no anchor."""
    zone = schedule_zone(repeat)
    every = repeat.get("every")
    if every == "hours":
        step = timedelta(hours=repeat["hours"])
        if anchor is None:
            return after + step
        return anchor + step * ((after - anchor) // step + 1)
    if every not in ("daily", "weekly"):
        raise ScheduleError("repeat.every is " + json.dumps(every) + ", not hours, daily or weekly.")
    today = after.astimezone(zone).date()
    for offset in range(9):
        day = today + timedelta(days=offset)
        if every == "weekly" and day.weekday() != repeat["day"]:
            continue
        moment = wall_time(day, repeat["at"], zone)
        if moment > after:
            return moment
    raise ScheduleError("No run found in the next week for " + json.dumps(repeat) + ".")


def missed_runs(repeat, due, now, since=None):
    """How many runs of the schedule fell after `since` (the due being handled when not given) and up to now. An hours
    schedule counts its runs from `due`."""
    count, moment = 0, since or due
    while True:
        moment = next_run(repeat, moment, anchor=due)
        if moment > now:
            return count
        count += 1


def is_recurring(card):
    return isinstance(card.get("repeat"), dict)


def run_timeout(repeat):
    period = {"hours": timedelta(hours=repeat.get("hours") or 1), "daily": timedelta(days=1)}.get(repeat.get("every"), timedelta(days=7))
    return min(max(2 * period, RUN_TIMEOUT_MIN), RUN_TIMEOUT_MAX)


def run_dead_at(card):
    """When the run a recurring card marks as running counts as dead: its start plus the timeout, or the earliest time
    for a start that does not read. None for an archived card or one with no run marked running."""
    if not is_recurring(card) or card.get("archived") or not card["repeat"].get("running"):
        return None
    started = parse_time(card["repeat"].get("runStartedAt"))
    return started + run_timeout(card["repeat"]) if started else datetime.min.replace(tzinfo=timezone.utc)


def run_is_dead(repeat, now):
    """True for a run marked running that started longer ago than its timeout, or at no readable time."""
    if not repeat.get("running"):
        return False
    started = parse_time(repeat.get("runStartedAt"))
    return started is None or now - started > run_timeout(repeat)


def schedule_words(repeat):
    """The schedule as the page says it: "every 6 hours", "daily at 09:00 Europe/London", "weekly on Monday at ..."."""
    every = repeat.get("every")
    if every == "hours":
        hours = repeat.get("hours")
        return "every hour" if hours == 1 else "every " + str(hours) + " hours"
    day = repeat.get("day")
    on = " on " + DAY_NAMES[day] if every == "weekly" and isinstance(day, int) and 0 <= day <= 6 else ""
    return str(every) + on + " at " + str(repeat.get("at")) + " " + str(repeat.get("tz"))


def next_due_report(card, now):
    """What `board.py next-due` prints for a recurring card: the next due strictly after now; the runs missed between
    the card's current due and now; the runs that fell due after the start of the run marked running, by the schedule
    as it is now (never below 0, also after a change of schedule); and the state of that run (null, "alive" or
    "dead")."""
    repeat = card.get("repeat")
    if not isinstance(repeat, dict):
        raise ScheduleError(card_name(card) + " has no repeat: it is not a recurring card.")
    due = parse_time(card.get("due"))
    missed = missed_runs(repeat, due, now) if due is not None and due <= now else 0
    started = parse_time(repeat.get("runStartedAt")) if repeat.get("running") else None
    during = missed_runs(repeat, due, now, since=started) if started is not None and started <= now else 0
    running = None if not repeat.get("running") else "dead" if run_is_dead(repeat, now) else "alive"
    return {"stream": card["id"], "due": iso(next_run(repeat, now, anchor=due)), "missed": missed, "duringRun": during, "running": running}


# The waiter.

def watched_processes():
    """The shell that started the waiter and the process above it, the session. The waiter ends when either is gone.
    On Windows the processes between the waiter and the session stay, so there it watches all of them."""
    if board_platform.windows():
        return board_platform.watched_ancestors(os.getpid())
    parent = os.getppid()
    above = board_platform.parent_of(parent)
    return [parent] + ([above] if above and above > 1 else [])


def alive(processes):
    """True while every watched process runs. On POSIX a parent pid that changed means the shell is gone. On Windows
    os.getppid() keeps the dead parent's pid, so there every watched process is checked the same way."""
    if board_platform.windows():
        return all(board_platform.process_alive(pid) for pid in processes)
    if os.getppid() != processes[0]:
        return False
    return all(board_platform.process_alive(pid) for pid in processes[1:])


def stream_events(response):
    """The server's events as (name, payload). A ping comes as ("ping", None), so the caller checks in regularly."""
    name, data = "message", []
    while True:
        line = response.readline()
        if not line:
            raise ConnectionError("the board server closed the stream")
        line = line.decode("utf-8").rstrip("\n")
        if line.startswith(":"):
            yield "ping", None
        elif line.startswith("event: "):
            name = line[len("event: "):]
        elif line.startswith("data: "):
            data.append(line[len("data: "):])
        elif line == "" and data:
            yield name, json.loads("\n".join(data))
            name, data = "message", []


def waiting_replies(board, session, home):
    cards = {card["id"]: card for card in board["streams"] if owns(card, session, home)}
    found = [(cards[item["stream"]], item) for item in board["items"] if item.get("stream") in cards and unseen(item)]
    return sorted(found, key=lambda pair: str(pair[1].get("repliedAt") or ""))


def wake_time(card):
    """When the waiter wakes for a card: its due time while it waits for one, else when its run counts as dead. A
    session that died during a run leaves the card running for good; this wake lets the next session clear it."""
    if waits_for_due(card):
        return parse_time(card["due"])
    return run_dead_at(card)


def due_cards(board, session, home, now):
    """The owned cards whose due time came, and the recurring cards whose run is past its timeout."""
    found = [card for card in board["streams"] if owns(card, session, home) and wake_time(card) is not None and wake_time(card) <= now]
    return sorted(found, key=wake_time)


def read_timeout(board, session, home):
    """How long the next read of the stream may wait: STREAM_TIMEOUT, or less when a parked card falls due sooner."""
    now = utc_now()
    coming = [wake_time(card) for card in board.get("streams", []) if owns(card, session, home) and wake_time(card) is not None and wake_time(card) > now]
    if not coming:
        return STREAM_TIMEOUT
    return min(STREAM_TIMEOUT, (min(coming) - now).total_seconds() + DUE_MARGIN)


def whole_number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def open_compact_request(board, session, home):
    """meta/compact when it holds a request the home session has not answered: its counter `request` above
    `handled` (absent counts as 0), else None. Only the home session is asked. Counters, not clocks, so the page's
    and the session's clocks never need to agree."""
    compact = next((m for m in board["meta"] if m["id"] == "compact"), {})
    if session != home or whole_number(compact.get("request")) <= whole_number(compact.get("handled")):
        return None
    return compact


def is_old_request(compact):
    """A request older than COMPACT_MAX_AGE, or with no readable requestedAt, is dropped: the person has moved on."""
    requested = parse_time(compact.get("requestedAt"))
    return requested is None or utc_now() - requested > COMPACT_MAX_AGE


def compact_request(board, session, home):
    """An open compact request young enough to act on, else None."""
    compact = open_compact_request(board, session, home)
    return compact if compact and not is_old_request(compact) else None


def mirror_request(board, session, home):
    """meta/mirror when the person ticked or cleared the read-only copy in the cog and the home session has not acted
    on it yet: `wanted` differs from `handledWanted` (absent counts as false), else None. Only the home session is
    asked."""
    copy = next((m for m in board["meta"] if m["id"] == "mirror"), {})
    if session != home or (copy.get("wanted") is True) == (copy.get("handledWanted") is True):
        return None
    return copy


def wake_reasons(board, session, home, versions):
    """(board, replies, due cards, compact request, mirror request, versions) when a reply waits, a parked card is
    due, a compact is requested or the read-only copy was switched on or off, else None."""
    if not all(collection in board for collection in ("meta", "streams", "items")):
        return None
    replies, due = waiting_replies(board, session, home), due_cards(board, session, home, utc_now())
    compact, copy = compact_request(board, session, home), mirror_request(board, session, home)
    return (board, replies, due, compact, copy, versions) if replies or due or compact or copy else None


class NameTaken(Exception):
    """The server refused the stream: a waiter under the same session name already listens."""


class TabClosed(Exception):
    """The person closed this session's tab on the board: the server sent `tabclosed`."""


def wait_once(server, session, home, processes):
    """Follows the event stream. Returns (board, replies, due cards, versions per collection) when replies wait or a
    parked card falls due, or None when the session is gone. Each read is bounded by the next due time, so a card
    falls due with no event from the server."""
    connection = http.client.HTTPConnection("127.0.0.1", server["port"], timeout=STREAM_TIMEOUT)
    # The session's Claude Code id, when its shell has one, tells the server which status line file holds this
    # session's context window.
    claude_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    claude_part = "&claude_session=" + quote(claude_id, safe="") if claude_id else ""
    connection.request("GET", "/events?role=waiter&session=" + quote(session, safe="") + claude_part + "&token=" + quote(server["token"], safe=""))
    sock = connection.sock  # the response reads through this socket, so its timeout bounds each read
    response = connection.getresponse()
    if response.status == 409:
        connection.close()
        raise NameTaken()
    if response.status != 200:
        raise ConnectionError("the board server refused the stream: " + str(response.status))
    board, versions = {}, {}
    events = stream_events(response)
    try:
        while True:
            sock.settimeout(read_timeout(board, session, home))
            try:
                name, payload = next(events)
            except (TimeoutError, socket.timeout):  # one class from Python 3.10, two before
                woken = wake_reasons(board, session, home, versions)
                if woken:
                    return woken
                raise  # no line within STREAM_TIMEOUT: the caller reconnects
            if not alive(processes):
                return None
            if name == "tabclosed":
                raise TabClosed()
            if name == "docs":
                board[payload["collection"]] = [dict(doc["data"], id=doc["id"]) for doc in payload["docs"]]
                versions[payload["collection"]] = {doc["id"]: doc["version"] for doc in payload["docs"]}
            woken = wake_reasons(board, session, home, versions)
            if woken:
                return woken
    finally:
        connection.close()


def wait(given, session):
    """Waits from the folder the command was run in, or the one --project names (`given`). The pointer is looked up
    again at every pass, and a join resolved again: a waiter whose pointer is gone exits with NO_BOARD, and one whose
    home board is gone exits with the reason. Neither starts a server in its folder."""
    processes = watched_processes()
    refused_since = None
    while True:
        project, _ = board_folder(board_project(given))
        home = pointer(project).get("session")
        server = connect(project)
        try:
            result = wait_once(server, session, home, processes)
        except NameTaken:
            refused_since = refused_since or time.monotonic()
            if not alive(processes):
                result = None
            elif time.monotonic() - refused_since > NAME_TAKEN_SECONDS:
                print("A session named " + session + " already listens on this board. Start this session under its own name: work on the board as <name>.")
                sys.exit(3)
            else:
                time.sleep(1)
                continue
        except TabClosed:
            print("The person closed this session's tab on the board: stop listening.")
            sys.exit(4)
        except (OSError, http.client.HTTPException):
            refused_since = None
            if not alive(processes):
                result = None
            else:
                time.sleep(2)  # the server went away: start it again and follow the new stream
                continue
        if result is None:
            print("The session that started this waiter is gone. Nothing to read.")
            sys.exit(2)
        board, replies, due, compact, copy, versions = result
        print_wake(meta_board(board), replies, due, compact, copy, versions, board_dir(project) / "attachments")
        return


def reply_files(item, attachments):
    """The files the person sent with a reply, as {path, name, type}, so the session can open each. An entry whose id
    is not one the server gives is left out, so no path outside the attachments folder is printed."""
    files = item.get("files") if isinstance(item.get("files"), list) else []
    return [{"path": str(attachments / f["id"]), "name": f.get("name"), "type": f.get("type")}
            for f in files if isinstance(f, dict) and isinstance(f.get("id"), str) and ATTACHMENT_NAME.fullmatch(f["id"])]


def print_wake(meta, replies, due, compact, copy, versions, attachments):
    echo = "on" if meta.get("echoReplies") is True else "off"
    counts = []
    if replies:
        counts.append(str(len(replies)) + (" reply waits." if len(replies) == 1 else " replies wait."))
    now = utc_now()
    dead = [card for card in due if run_is_dead(card.get("repeat") or {}, now)]
    parked = len(due) - len(dead)
    if parked:
        counts.append(str(parked) + (" parked card is due." if parked == 1 else " parked cards are due."))
    if dead:
        counts.append(str(len(dead)) + (" recurring card has a run past its timeout." if len(dead) == 1 else " recurring cards have a run past its timeout."))
    if compact:
        counts.append("A compact is requested.")
    if copy:
        counts.append("The mirror is requested." if copy.get("wanted") is True else "The mirror is switched off.")
    print(" ".join(counts) + " echoReplies: " + echo + ".")
    if compact:
        print(json.dumps({"compact": True, "request": compact.get("request"), "requestedAt": compact.get("requestedAt")}))
    for card, item in replies:
        fields = {"card": card_name(card), "stream": card["id"], "item": item["id"], "kind": item.get("kind"),
                  "askedBy": item.get("askedBy"), "title": item.get("title"), "choice": item.get("choice"),
                  "reply": item.get("reply"), "repliedAt": item.get("repliedAt"), "version": versions["items"].get(item["id"])}
        files = reply_files(item, attachments)
        if files:
            fields["files"] = files
        print(json.dumps(fields, ensure_ascii=False))
    for card in due:
        fields = {"card": card_name(card), "stream": card["id"], "waitingOn": card.get("waitingOn"), "due": card.get("due"),
                  "atDue": card.get("atDue"), "version": versions["streams"].get(card["id"])}
        if is_recurring(card):
            fields["repeat"] = card["repeat"]
        if card in dead:
            fields["deadRun"] = True
        print(json.dumps(fields, ensure_ascii=False))


# Clerk work.

def is_stale(card, now):
    """A card still in play whose last update is more than a day old, or has no readable time. A recurring card is
    never stale: between runs it is parked or paused, and waits on no one."""
    if card.get("archived") or card.get("state") in ("done", "parked") or is_recurring(card):
        return False
    updated = parse_time(card.get("updatedAt"))
    return updated is None or now - updated > STALE_AFTER


def status(board, session, home):
    now = utc_now()
    owned = sorted((c for c in board["streams"] if owns(c, session, home)), key=number_key)
    live = [c for c in owned if not c.get("archived")]
    lines = []
    for card in live:
        mine = [i for i in board["items"] if i.get("stream") == card["id"]]
        open_items = [i for i in mine if i.get("status") == "open" and i.get("askedBy") != "you"]
        answered = [i for i in mine if i.get("status") == "answered"]
        stale = is_stale(card, now)
        parked = card.get("state") == "parked"
        if not (open_items or answered or stale or parked or is_recurring(card)):
            continue
        line = card_name(card) + ": " + str(card.get("state") or "no state") + ", " + str(len(open_items)) + " open, " + str(len(answered)) + " answered"
        waiting = sum(1 for i in answered if unseen(i))
        if waiting:
            line += " (" + str(waiting) + " not read yet)"
        if parked and parkable(card):
            line += ", waiting on " + card["waitingOn"] + ", due " + card["due"] + (", OVERDUE" if is_overdue(card, now) else "")
        if is_recurring(card):
            line += ", repeats " + schedule_words(card["repeat"]) + (", paused" if card["repeat"].get("paused") else "")
            line += ", DEAD RUN (started " + str(card["repeat"].get("runStartedAt")) + ", past its timeout)" if run_is_dead(card["repeat"], now) else ""
        if stale:
            line += ", stale since " + str(card.get("updatedAt") or "no time")
        lines.append(line)
    quiet = len(live) - len(lines)
    unnumbered = [c["id"] for c in board["streams"] if not has_number(c)]

    head = ["Board '" + str(meta_board(board).get("title") or "") + "', session " + str(session) + ": " + str(len(live)) + " open cards, " + str(len(owned) - len(live)) + " archived."]
    compact = open_compact_request(board, session, home)
    if compact and is_old_request(compact):
        head.append("An old compact request was dropped (request " + str(compact.get("request")) + ", " + str(compact.get("requestedAt")) + "). Do not act on it.")
    elif compact:
        head.append("A compact is requested (request " + str(compact.get("request")) + ", since " + str(compact.get("requestedAt")) + "). Handle it as the skill's \"Compact request\" says.")
    tail =[str(quiet) + (" other open card has" if quiet == 1 else " other open cards have") + " nothing waiting."] if quiet else []
    if unnumbered:
        tail.append("Cards without a number: " + ", ".join(unnumbered))
    room = STATUS_LINES_MAX - len(head) - len(tail)
    if len(lines) > room:
        lines = lines[:room - 1] + ["... and " + str(len(lines) - room + 1) + " more cards with something waiting."]
    print("\n".join(head + lines + tail))


def block_lines(blocks):
    """About how many lines a card's blocks take on the page."""
    count = 0
    for block in blocks if isinstance(blocks, list) else []:
        kind = block.get("t") if isinstance(block, dict) else None
        if kind == "list":
            count += len(block.get("v") or [])
        elif kind in ("code", "note"):
            count += str(block.get("v", "")).count("\n") + 1
        elif kind == "table":
            count += len(block.get("rows") or block.get("v") or []) + 1
        else:
            count += 1
    return count


def lines_behind(card, talk):
    """How many of Claude's transcript lines on the card came after the server last stamped its blocks (blocksAt), all
    of them when it never did."""
    stamped = parse_time(card.get("blocksAt"))
    mine = [t for t in talk if t.get("stream") == card["id"] and t.get("who") == "claude"]
    if stamped is None:
        return len(mine)
    return sum(1 for t in mine if (parse_time(t.get("at")) or stamped) > stamped)


def has_resume_line(card, talk):
    """True when the card never left parking (no unparkedAt), or has a `resume` transcript line written at or after
    it, with RESUME_MARGIN of slack for a line in the same batch."""
    unparked = parse_time(card.get("unparkedAt"))
    if unparked is None:
        return True
    for line in talk:
        written = parse_time(line.get("at"))
        if line.get("stream") == card["id"] and line.get("kind") == "resume" and written and written >= unparked - RESUME_MARGIN:
            return True
    return False


def check(board, session, home):
    now = utc_now()
    findings = []
    numbers = {}
    for card in sorted(board["streams"], key=number_key):
        if has_number(card):
            numbers.setdefault(card_label(card), []).append(card["id"])
        else:
            findings.append("Card " + card["id"] + " has no number.")
    for label, ids in numbers.items():
        if len(ids) > 1:
            findings.append(label + " is held by more than one card: " + ", ".join(ids) + ".")
    last_no = meta_board(board).get("lastNo")
    highest = max((card["no"] for card in board["streams"] if has_number(card)), default=0)
    if highest > (last_no if isinstance(last_no, int) else 0):
        findings.append("meta/board.lastNo is " + str(last_no) + ", below the highest card number W" + str(highest) + ".")

    for card in board["streams"]:
        if owns(card, session, home):
            findings += card_findings(card, board, now)
            findings += long_block_findings(card, board)

    print("\n".join(findings) if findings else "No findings.")
    print("Still yours: cards older than the last decision in the chat, and asks in a card's next or blocks without an open item.")


def card_findings(card, board, now):
    """What `check` reports about one card, whoever owns it. The write commands print the same lines."""
    findings = []
    mine = [i for i in board["items"] if i.get("stream") == card["id"]]
    pending = [i for i in mine if i.get("status") in ("open", "answered")]
    if pending and (card.get("archived") or card.get("state") == "done"):
        findings.append(card_name(card) + " is done or archived but has " + str(len(pending)) + " open or answered items.")
    if card.get("state") == "you" and not any(i.get("status") == "open" for i in mine):
        findings.append(card_name(card) + " waits on the person but has no open item.")
    if card.get("state") == "parked" and not card.get("archived"):
        if not parkable(card):
            findings.append(card_name(card) + " is parked without waitingOn, due (ISO UTC) and atDue (check or ask).")
        elif is_overdue(card, now):
            findings.append(card_name(card) + " is overdue since " + card["due"] + ", waiting on " + card["waitingOn"] + " (atDue " + card["atDue"] + "). Handle it first.")
        elif card.get("dueHandled") == card["due"] and parse_time(card["due"]) <= now:
            findings.append(card_name(card) + " was woken for its due time " + card["due"] + " but is still parked with it. Give it a new state or a new due.")
        if any(i.get("status") == "open" and i.get("askedBy") != "you" for i in mine):
            findings.append(card_name(card) + " is parked with an open ask. Close it, or take the card out of parking.")
        if any(i.get("status") == "answered" for i in mine):
            findings.append(card_name(card) + " is parked and the person wrote on it. Read it, then take the card out of parking or park it again.")
    if not card.get("archived") and card.get("state") not in ("done", "parked"):
        behind = lines_behind(card, board["talk"])
        if behind >= LINES_BEHIND_MAX:
            findings.append(card_name(card) + ": its Updates and findings were last rewritten at " + str(card.get("blocksAt") or "never stamped") + ", " + str(behind) + " transcript lines ago. Rewrite them as the current state.")
    if not card.get("archived") and block_lines(card.get("blocks")) > BLOCK_LINES_MAX:
        findings.append(card_name(card) + ": Updates and findings runs to about " + str(block_lines(card.get("blocks"))) + " lines. Compact it.")
    # A recurring card leaves parking at every run; its run lines say what happened, so a quiet run writes no line.
    if not is_recurring(card) and not has_resume_line(card, board["talk"]):
        findings.append(card_name(card) + " left parking at " + str(card["unparkedAt"]) + " without a resume line. Add a talk line of kind resume: what it waited on, what happened, where it stands, the next move.")
    if is_recurring(card) and not card.get("archived") and run_is_dead(card["repeat"], now):
        findings.append(card_name(card) + " has a run marked running since " + str(card["repeat"].get("runStartedAt") or "no time") + ", past its timeout of " + str(int(run_timeout(card["repeat"]).total_seconds() // 3600)) + " h. Count it as dead, as the skill's \"Recurring cards\" says: clear repeat.running, add a run line saying it did not finish, and park the card for its next run.")
    updated = parse_time(card.get("updatedAt"))
    if updated and updated > now + timedelta(minutes=5):
        findings.append(card_name(card) + " has updatedAt in the future: " + str(card["updatedAt"]) + ".")
    return findings


def written_cards(writes, results, board):
    """The ids of the cards a write touched: every card written, and the card of every item written, read from the item
    as stored after the write (from the write's own data when the item is gone)."""
    stored_items = {item["id"]: item for item in board["items"]}
    cards = set()
    for entry, result in zip(writes, results):
        if entry.get("collection") == "streams":
            cards.add(result["id"])
        elif entry.get("collection") == "items":
            item = stored_items.get(result["id"]) or entry.get("data") or {}
            cards.add(item.get("stream"))
    return cards


def long_p_blocks(blocks, where):
    """A finding, without its card's name, for each p block in `blocks` longer than P_BLOCK_CHARS_MAX characters.
    `where` says whose blocks they are."""
    findings = []
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, dict) or block.get("t") != "p":
            continue
        length = len(str(block.get("v") or ""))
        if length > P_BLOCK_CHARS_MAX:
            findings.append("a p block of " + str(length) + " characters in " + where + ". Split it into h, p and list blocks.")
    return findings


def unbroken_text(text, what, advice="Add line breaks; '- ' lines show as a list."):
    """A finding, without its card's name, when `text` is longer than UNBROKEN_TEXT_CHARS_MAX characters and has no
    line break."""
    text = str(text or "")
    if len(text) > UNBROKEN_TEXT_CHARS_MAX and "\n" not in text:
        return [what + " runs " + str(len(text)) + " characters with no line break. " + advice]
    return []


def long_text_in_write(entry, result):
    """The long unbroken text one write carries: p blocks in a card's or an item's blocks, an item's answer, a
    transcript line's text. Only the write's own data, so old content is not named again on every write."""
    data = entry.get("data")
    if not isinstance(data, dict):
        return []
    doc_id = str(result.get("id"))
    if entry.get("collection") == "streams":
        return long_p_blocks(data.get("blocks"), "its blocks")
    if entry.get("collection") == "items":
        return long_p_blocks(data.get("blocks"), "item " + doc_id) + unbroken_text(data.get("answer"), "item " + doc_id + "'s answer")
    if entry.get("collection") == "talk":
        if doc_id.startswith("news-"):  # a line news_lines made from the card's `news`
            return unbroken_text(data.get("text"), "its news", "Keep news to one short line; the detail goes in a transcript line.")
        return unbroken_text(data.get("text"), "transcript line " + doc_id)
    return []


def long_block_findings(card, board):
    """What `check` reports on a card's current text: long p blocks in its blocks and in the blocks of its open items."""
    if card.get("archived"):
        return []
    findings = long_p_blocks(card.get("blocks"), "its blocks")
    for item in board["items"]:
        if item.get("stream") == card["id"] and item.get("status") == "open":
            findings += long_p_blocks(item.get("blocks"), "item " + item["id"])
    return [card_name(card) + ": " + finding for finding in findings]


def stored_doc(entry, result, board):
    """The item or transcript line a write left, as stored after the write; the write's own data when it is gone."""
    stored = next((doc for doc in board.get(entry.get("collection"), []) if doc["id"] == result.get("id")), None)
    return stored or entry.get("data") or {}


def written_card_name(entry, result, board):
    """The name of the card a write to streams, items or talk belongs to; an item or a transcript line is read as
    stored after the write. The card's id when no such card exists."""
    if entry.get("collection") == "streams":
        card_id = result["id"]
    else:
        card_id = stored_doc(entry, result, board).get("stream")
    card = next((card for card in board["streams"] if card["id"] == card_id), None)
    return card_name(card) if card else str(card_id)


def print_write_findings(server, writes, results):
    """After a write, prints on stderr what `check` finds on the cards it touched, and the long unbroken text the write
    carries. The write has succeeded already, so a failure here prints nothing and never fails the command."""
    long_text = [(entry, result, finding) for entry, result in zip(writes, results) for finding in long_text_in_write(entry, result)]
    if not long_text and not any(entry.get("collection") in ("streams", "items") for entry in writes):
        return
    try:
        board = read_board(server)
        cards = written_cards(writes, results, board)
        now = utc_now()
        findings = [line for card in board["streams"] if card["id"] in cards for line in card_findings(card, board, now)]
        # The person's own words, recorded as transcript lines, stay as they were written.
        long_text = [(entry, result, finding) for entry, result, finding in long_text
                     if entry.get("collection") != "talk" or stored_doc(entry, result, board).get("who") == "claude"]
        findings += [written_card_name(entry, result, board) + ": " + finding for entry, result, finding in long_text]
    except (Exception, SystemExit):
        return
    if findings:
        sys.stdout.flush()
        print("Check on what you just wrote:\n" + "\n".join(findings), file=sys.stderr)


def new_child_card(server, card_id, title, owner, parent_id):
    """Writes a result card numbered under its parent: the parent's `no`, and as `sub` one more than the highest of
    its children's and of the parent's repeat.lastSub, so a number is never reused. The parent's lastSub is written in
    the same batch, pinned on the parent's version."""
    for _ in range(5):
        parent = get_doc(server, "streams", parent_id)
        if parent is None or not has_number(parent["data"]):
            sys.exit("No card " + parent_id + " with a number to put the new card under.")
        streams = list_docs(server, "streams")
        if any(doc["id"] == card_id for doc in streams):
            sys.exit("A card with the id " + card_id + " exists already.")
        repeat = parent["data"].get("repeat") if isinstance(parent["data"].get("repeat"), dict) else {}
        subs = [whole_number(doc["data"].get("sub")) for doc in streams if doc["data"].get("parent") == parent_id]
        sub = max(subs + [whole_number(repeat.get("lastSub"))]) + 1
        now = utc_now()
        card = {"no": parent["data"]["no"], "sub": sub, "parent": parent_id, "title": title, "state": "idle",
                "order": max((doc["data"].get("order") or 0 for doc in streams), default=0) + 1,
                "updatedAt": iso(now), "updated": iso(now)[5:16].replace("T", " ")}
        owner = owner or parent["data"].get("owner")
        if owner:
            card["owner"] = owner
        writes = [{"op": "update", "collection": "streams", "doc_id": parent_id, "data": {"repeat": {"lastSub": sub}} if repeat else {}, "if_version": parent["version"]},
                  {"op": "set", "collection": "streams", "doc_id": card_id, "data": card}]
        status, answer = request(server, "POST", "/api/write", {"writes": writes})
        if status == 409:
            continue  # another writer changed the parent first: read again
        checked(status, answer)
        print(json.dumps({"id": card_id, "no": card["no"], "sub": sub}))
        return
    sys.exit("The parent card kept changing. Try again.")


def new_card(server, card_id, title, owner, parent_id=None):
    """Takes the next card number and writes the card, in one batch pinned on meta/board's version."""
    if parent_id:
        new_child_card(server, card_id, title, owner, parent_id)
        return
    for _ in range(5):
        meta = get_doc(server, "meta", "board")
        streams = list_docs(server, "streams")
        if any(doc["id"] == card_id for doc in streams):
            sys.exit("A card with the id " + card_id + " exists already.")
        counter = meta["data"].get("lastNo") if meta else 0
        highest = max((doc["data"]["no"] for doc in streams if has_number(doc["data"])), default=0)
        no = max(counter if isinstance(counter, int) else 0, highest) + 1
        now = utc_now()
        card = {"no": no, "title": title, "state": "idle", "order": max((doc["data"].get("order") or 0 for doc in streams), default=0) + 1,
                "updatedAt": iso(now), "updated": iso(now)[5:16].replace("T", " ")}
        if owner:
            card["owner"] = owner
        counter_write = {"op": "update", "collection": "meta", "doc_id": "board", "data": {"lastNo": no}, "if_version": meta["version"]} if meta else {"op": "set", "collection": "meta", "doc_id": "board", "data": {"lastNo": no}}
        status, answer = request(server, "POST", "/api/write", {"writes": [counter_write, {"op": "set", "collection": "streams", "doc_id": card_id, "data": card}]})
        if status == 409:
            continue  # another writer took a number first: read again
        checked(status, answer)
        print(json.dumps({"id": card_id, "no": no}))
        return
    sys.exit("The card counter kept moving. Try again.")


def write_snapshot(server, project):
    board = read_board(server)
    title = str(meta_board(board).get("title") or "Board")
    taken_at = iso(utc_now())
    folder = board_dir(project)
    open_cards = [s for s in board["streams"] if not s.get("archived")]
    archived_cards = [s for s in board["streams"] if s.get("archived")]
    snapshot.write_md(folder / "open.md", title + ": open cards, " + taken_at, open_cards, board["items"], board["talk"])
    snapshot.write_md(folder / "archived.md", title + ": archived cards, " + taken_at, archived_cards, board["items"], board["talk"])
    # The same shape the claude.ai board's snapshot had, so `restore` reads either.
    collections = {name: [{"id": doc["id"], "data": doc["data"]} for doc in list_docs(server, name)] for name in snapshot.COLLECTIONS}
    saved = {"title": title, "takenAt": taken_at, "collections": collections}
    (folder / "snapshot.json").write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    counts = ", ".join(name + " " + str(len(docs)) for name, docs in collections.items())
    print("Wrote open.md (" + str(len(open_cards)) + " cards), archived.md (" + str(len(archived_cards)) + " cards) and snapshot.json (" + counts + ") in " + str(folder) + ".")


def write_mirror(project, off):
    """Writes the read-only copy, or with off the switched-off page, from the data files, and prints one JSON line.
    `changed` compares the hash with meta/mirror.hash, which only the session writes, after it published. A folder
    with no board is refused, so an empty copy is never written for it."""
    data_dir = board_dir(project) / "data"
    if not (project / ".claude" / "board.json").is_file() or not data_dir.is_dir():
        sys.exit("No board in " + str(project) + ": it has no .claude/board.json or no .claude/board/data. Nothing was written.")
    now = utc_now()
    if off:
        page, digest = mirror.build_off(data_dir, now)
        cards = asks = 0
    else:
        page, digest, cards, asks = mirror.build(data_dir, now)
    path = board_dir(project) / "mirror" / "index.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")
    stored = next((m for m in mirror.read_data(data_dir)["meta"] if m["id"] == "mirror"), {}).get("hash")
    print(json.dumps({"path": str(path), "hash": digest, "changed": digest != stored, "cards": cards, "asks": asks}))


def restore(server, snapshot_path):
    collections = snapshot.check_snapshot(snapshot_path, json.loads(snapshot_path.read_text(encoding="utf-8")))
    board = read_board(server)
    if board["streams"] or board["items"]:
        sys.exit("Refusing to restore: the board is not empty (streams " + str(len(board["streams"])) + ", items " + str(len(board["items"])) + "). Restore only into a board that has no cards and no items.")
    writes = [{"op": "set", "collection": name, "doc_id": doc["id"], "data": doc["data"]} for name, docs in collections.items() for doc in docs]
    # Marked as a restore, so the server keeps cards parked before parking needed its fields.
    checked(*request(server, "POST", "/api/write", {"writes": writes, "restore": True}))
    for name in snapshot.COLLECTIONS:
        expected = len(collections.get(name, []))
        print(name + ": " + str(len(list_docs(server, name))) + " documents, snapshot " + str(expected))


# The meters' feed. Claude Code passes the context window and the quotas only to the status line command, so
# meters-setup points the person's status line at a small script that feeds the board and then shows the status line
# they had, unchanged. Everything it writes is under ~/.claude, and it asks before it changes anything.

OUR_COMMAND = "python3 ~/.claude/river-board/statusline.py"
OUR_SCRIPT = "river-board/statusline.py"  # a status line command that names it is ours, however its path is spelled
OLD_LINE_NOTE = ("If a status line script of yours still has the line from an older river-board that writes the meters with jq "
                 "(it contains .claude/board/meters), you can delete it. The board reads that file too until you do.")

STATUS_LINE_SCRIPT = '''"""The status line command that river-board's `board.py meters-setup` installed.

It feeds the board's meters (board_meters.py, beside this file), then runs the status line command that was set
before, kept in wrapped.json, through /bin/sh with the same input, and prints its output unchanged. With none, it
prints one plain line. `board.py meters-setup --undo` puts the previous status line back.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# Set while the wrapped command runs. A wrapped command that calls this script again finds it and ends at once, so
# the script never calls itself without end.
MARKER = "RIVER_BOARD_STATUSLINE"


def field(data, *keys):
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def plain_line(status):
    """The model name, then ctx, 5h and 7d in percent. A part without a number is left out."""
    model = field(status, "model", "display_name")
    parts = [model] if isinstance(model, str) and model else []
    for label, keys in (("ctx", ("context_window",)), ("5h", ("rate_limits", "five_hour")), ("7d", ("rate_limits", "seven_day"))):
        value = field(status, *keys, "used_percentage")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parts.append(label + " " + str(round(value)) + "%")
    return " | ".join(parts)


def main():
    if os.environ.get(MARKER):
        return
    raw = sys.stdin.buffer.read()
    try:
        status = json.loads(raw)
    except ValueError:
        status = None
    try:
        import board_meters
        board_meters.feed(status)
    except Exception:
        pass
    try:
        wrapped = json.loads((HERE / "wrapped.json").read_text(encoding="utf-8")).get("command")
    except (OSError, ValueError, AttributeError):
        wrapped = None
    if isinstance(wrapped, str) and wrapped:
        try:
            result = subprocess.run(wrapped, shell=True, input=raw, stdout=subprocess.PIPE, env=dict(os.environ, **{MARKER: "1"}))
        except Exception:
            sys.exit(1)  # nothing to show, and no traceback under the status line
        sys.stdout.buffer.write(result.stdout)
        sys.stdout.flush()
        sys.exit(result.returncode)
    print(plain_line(status))


if __name__ == "__main__":
    main()
'''


def is_ours(line):
    return isinstance(line, dict) and OUR_SCRIPT in str(line.get("command") or "")


def read_settings(path):
    """The bytes of settings.json (None when there is no file) and its object. Stops on a file that is not a JSON
    object."""
    raw = path.read_bytes() if path.exists() else None
    try:
        settings = json.loads(raw) if raw is not None else {}
    except ValueError:
        settings = None
    if not isinstance(settings, dict):
        sys.exit(str(path) + " is not a valid JSON object. Fix it, then run meters-setup again. Nothing was changed.")
    return raw, settings


def read_wrapped(path):
    """The status line saved in wrapped.json, or None when there is none. Stops on a file that is not JSON."""
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    except ValueError:
        sys.exit(str(path) + " does not read as JSON. Nothing was changed.")


def unwritable(paths):
    """The first of these paths, or of the folders that would hold them, that cannot be written, or None."""
    for path in paths:
        while not path.exists():
            path = path.parent
        if not os.access(path, os.W_OK):
            return path
    return None


def confirmed(yes):
    if yes:
        return True
    try:
        return input("Proceed? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def stop_if_changed(path, raw):
    """settings.json must still hold the bytes the plan was built on, or a change made meanwhile would be lost."""
    if (path.read_bytes() if path.exists() else None) != raw:
        sys.exit(str(path) + " changed while you were answering. Nothing was changed. Run meters-setup again.")


def write_settings(path, settings):
    """Every key kept in its order, 2 space indent, a final newline. Written to a temporary file beside the real file
    (a link is followed) with the real file's mode, then renamed onto it: a link stays a link, and no reader sees half
    a file."""
    real = path.resolve()
    real.parent.mkdir(parents=True, exist_ok=True)
    temporary = real.with_name(real.name + ".river-board.tmp")
    try:
        temporary.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if real.exists():
            shutil.copymode(real, temporary)
        os.replace(temporary, real)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def install_scripts(folder):
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HERE / "board_meters.py", folder / "board_meters.py")
    (folder / "statusline.py").write_text(STATUS_LINE_SCRIPT, encoding="utf-8")


def print_project_note(project, user_settings):
    """A project's own statusLine wins over the user's, so the board is not fed in that project."""
    for name in ("settings.json", "settings.local.json"):
        path = project / ".claude" / name
        if path.resolve() == user_settings.resolve():
            continue
        try:
            line = json.loads(path.read_text(encoding="utf-8")).get("statusLine")
        except (OSError, ValueError, AttributeError):
            continue
        if line is not None and not is_ours(line):
            print("Note: " + str(path) + " sets its own statusLine. It wins over your user settings in this project, so the board's meters are not fed here.")


def meters_setup(project, undo, yes):
    if board_platform.windows():
        sys.exit("The board's meters are not available on Windows in this version. Everything else works without them.")
    claude = Path.home() / ".claude"
    folder, settings_path = claude / "river-board", claude / "settings.json"
    wrapped_path = folder / "wrapped.json"
    raw, settings = read_settings(settings_path)
    current = settings.get("statusLine")
    ours = is_ours(current)
    if undo and not ours:
        print("The board's meters are not set up in " + str(settings_path) + ". Nothing changed.")
        return
    blocked = unwritable([settings_path.resolve(), settings_path.resolve().parent, folder])
    if blocked:
        sys.exit("Cannot write " + str(blocked) + ": it is read-only. Nothing was changed.")
    # Microseconds in the name, so two runs within a second never share a backup.
    backup = settings_path.with_name(settings_path.name + ".before-river-board-" + utc_now().strftime("%Y%m%dT%H%M%S%fZ"))
    backup_line = ["  " + str(backup) + "  (a copy of settings.json as it is now)"] if raw is not None else []

    if undo:
        previous = read_wrapped(wrapped_path)
        dropped = is_ours(previous)
        if dropped:
            previous = None
        print("\n".join(["This changes statusLine in " + str(settings_path),
                         "  from: " + json.dumps(current, ensure_ascii=False),
                         "  to:   " + (json.dumps(previous, ensure_ascii=False) if previous is not None else "none (the key is removed)"),
                         "writes:"] + backup_line + ["and removes " + str(wrapped_path) + ". The scripts in " + str(folder) + " and the backups stay."]))
        if dropped:
            print("wrapped.json names river-board's own status line, which would call itself, so it is not put back.")
        if not confirmed(yes):
            print("Nothing changed.")
            return
        stop_if_changed(settings_path, raw)
        if raw is not None:
            backup.write_bytes(raw)
        if previous is None:
            del settings["statusLine"]
        else:
            settings["statusLine"] = previous
        write_settings(settings_path, settings)
        wrapped_path.unlink(missing_ok=True)
        print("Done. The previous status line is back.")
        return

    if ours:
        install_scripts(folder)
        print("The board's meters are set up already in " + str(settings_path) + ". Refreshed " + str(folder / "board_meters.py") + " and " + str(folder / "statusline.py") + ".")
        if is_ours(read_wrapped(wrapped_path)):
            wrapped_path.unlink()
            print("Dropped " + str(wrapped_path) + ": it named river-board's own status line, which would call itself.")
        print_project_note(project, settings_path)
        return
    if current is not None and not isinstance(current, dict):
        sys.exit("statusLine in " + str(settings_path) + " is not an object. Nothing was changed.")
    new = {"type": "command", "command": OUR_COMMAND} if current is None else dict(current, command=OUR_COMMAND)
    wrapped_line = ["  " + str(wrapped_path) + "  (your status line as it is now, which statusline.py keeps showing)"] if current is not None else []
    print("\n".join(["This changes statusLine in " + str(settings_path),
                     "  from: " + (json.dumps(current, ensure_ascii=False) if current is not None else "none"),
                     "  to:   " + json.dumps(new, ensure_ascii=False),
                     "writes:"] + backup_line + ["  " + str(folder / "board_meters.py"), "  " + str(folder / "statusline.py")] + wrapped_line))
    if not confirmed(yes):
        print("Nothing changed.")
        return
    stop_if_changed(settings_path, raw)
    if raw is not None:
        backup.write_bytes(raw)
    install_scripts(folder)
    if current is not None:
        wrapped_path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        wrapped_path.unlink(missing_ok=True)  # left from an earlier setup whose status line was removed by hand
    settings["statusLine"] = new
    write_settings(settings_path, settings)
    print("Done. The board's meters show after the status line's next draw, in every project with a board. Undo with: meters-setup --undo")
    if current is not None:
        print(OLD_LINE_NOTE)
    print_project_note(project, settings_path)


# The command line.

def data_argument(args):
    if (args.data is None) == (args.file is None):
        sys.exit("Give the data with --data or with --file, not both.")
    data = json.loads(args.data) if args.data is not None else json.loads(Path(args.file).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        sys.exit("The data must be a JSON object.")
    return data


def batch_writes(path):
    writes = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(writes, list):
        sys.exit("A batch file holds a JSON list of writes.")
    for entry in writes:
        if "file_path" in entry:
            entry["data"] = json.loads(Path(entry.pop("file_path")).read_text(encoding="utf-8"))
    return writes


def query_value(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


def parse_arguments():
    parser = argparse.ArgumentParser(description="The session's side of the board.")
    parser.add_argument("--project")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("start")
    get = commands.add_parser("get")
    get.add_argument("collection")
    get.add_argument("doc_id")
    commands.add_parser("list").add_argument("collection")
    query = commands.add_parser("query")
    query.add_argument("collection")
    query.add_argument("conditions", nargs="*")
    for name in ("set", "update"):
        command = commands.add_parser(name)
        command.add_argument("collection")
        command.add_argument("doc_id")
        command.add_argument("--data")
        command.add_argument("--file")
        command.add_argument("--if-version", type=int)
    commands.add_parser("batch").add_argument("file")
    commands.add_parser("wait").add_argument("--session", required=True)
    commands.add_parser("status").add_argument("--session")
    card = commands.add_parser("new-card")
    card.add_argument("doc_id")
    card.add_argument("title")
    card.add_argument("--owner")
    card.add_argument("--parent")
    commands.add_parser("next-due").add_argument("doc_id")
    commands.add_parser("check").add_argument("--session")
    commands.add_parser("snapshot")
    commands.add_parser("mirror").add_argument("--off", action="store_true")
    commands.add_parser("restore").add_argument("file")
    setup = commands.add_parser("meters-setup")
    setup.add_argument("--undo", action="store_true")
    setup.add_argument("--yes", action="store_true")
    commands.add_parser("boards")
    joining = commands.add_parser("join")
    joining.add_argument("folder")
    joining.add_argument("--session", required=True)
    return parser.parse_args()


def find_project(start):
    """The nearest folder that holds .claude/board.json: `start`, else the nearest of its parents, by real path. The
    search stops at the home folder, so a board.json in the home folder's parent or above is never found from inside
    it. Outside the home folder it goes up to /. None when no folder holds one. Only board.py's commands search
    upward: the meters feed and the Stop hook take their folder as it is, so the sessions in the folders below a
    board do not feed it."""
    ceiling = Path.home().resolve().parent
    folder = Path(start).resolve()
    for candidate in [folder, *folder.parents]:
        if candidate == ceiling:
            return None
        if (candidate / ".claude" / "board.json").is_file():
            return candidate
    return None


def board_project(given):
    """The folder with the board's pointer: the folder --project names, else the nearest one from the current folder
    up. Exits with NO_BOARD when that folder has no pointer, before anything is started or written."""
    if given is not None:
        project = Path(given).resolve()
        found = project if (project / ".claude" / "board.json").is_file() else None
    else:
        found = find_project(Path.cwd())
    if found is None:
        sys.exit(NO_BOARD)
    return found


def main():
    board_platform.utf8_console()
    args = parse_arguments()
    # boards, join and meters-setup need no board: they work on the folder itself.
    project = Path(args.project or ".").resolve()
    if args.command == "meters-setup":
        meters_setup(project, args.undo, args.yes)
        return
    if args.command == "boards":
        list_boards(project)
        return
    if args.command == "join":
        join(project, args.folder, args.session)
        return
    if args.command == "wait":
        wait(args.project, args.session)
        return
    project = board_project(args.project)
    project, default_session = board_folder(project)
    if args.command == "mirror":
        write_mirror(project, args.off)
        return
    server = connect(project)
    home = pointer(project).get("session")

    if args.command == "start":
        url = "http://127.0.0.1:" + str(server["port"]) + "/"
        pages = checked(*request(server, "GET", "/api/ping"))["pages"]
        if pages == 0:
            board_platform.open_in_browser(url)
        print(url + (" (opened)" if pages == 0 else " (already open in " + str(pages) + " page" + ("" if pages == 1 else "s") + ")"))
    elif args.command == "get":
        doc = get_doc(server, args.collection, args.doc_id)
        if doc is None:
            sys.exit("No document " + args.collection + "/" + args.doc_id + ".")
        print(json.dumps(doc, ensure_ascii=False))
    elif args.command in ("list", "query"):
        conditions = [c.split("=", 1) for c in getattr(args, "conditions", [])]
        if any(len(c) != 2 for c in conditions):
            sys.exit("Write each condition as field=value.")
        for doc in list_docs(server, args.collection):
            if all(doc["data"].get(field) in (query_value(value), value) for field, value in conditions):
                print(json.dumps(doc, ensure_ascii=False))
    elif args.command in ("set", "update"):
        entry = {"op": args.command, "collection": args.collection, "doc_id": args.doc_id, "data": data_argument(args), "if_version": args.if_version}
        writes = stamp_session([entry] + news_lines(server, [entry]))
        results = write(server, writes)
        print(json.dumps(results[0]))
        print_write_findings(server, writes, results)
    elif args.command == "batch":
        writes = batch_writes(Path(args.file))
        writes = stamp_session(writes + news_lines(server, writes))
        results = write(server, writes)
        for result in results:
            print(json.dumps(result))
        print_write_findings(server, writes, results)
    elif args.command == "status":
        status(read_board(server), args.session or default_session, home)
    elif args.command == "new-card":
        new_card(server, args.doc_id, args.title, args.owner, args.parent)
    elif args.command == "next-due":
        doc = get_doc(server, "streams", args.doc_id)
        if doc is None:
            sys.exit("No card streams/" + args.doc_id + ".")
        try:
            print(json.dumps(next_due_report(dict(doc["data"], id=doc["id"]), utc_now())))
        except ScheduleError as error:
            sys.exit(str(error))
    elif args.command == "check":
        check(read_board(server), args.session or default_session, home)
    elif args.command == "snapshot":
        write_snapshot(server, project)
    elif args.command == "restore":
        restore(server, Path(args.file))


if __name__ == "__main__":
    main()
