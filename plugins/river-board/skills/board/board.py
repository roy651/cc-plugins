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
  wait --session <name>         ends when a reply waits or a parked card falls due on a card that session owns, and
                                prints them
  status [--session <name>]     open and answered items per owned card, parked cards with their due time, stale
                                cards, cards without a number
  new-card <id> <title> [--owner <name>]
                                makes a card with the next card number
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

The project folder defaults to the current folder. In a folder that joined another folder's board, every command
but meters-setup works on that board. Every command but meters-setup, boards, join and mirror starts the server when
it is not running, and restarts it when it runs an older version of the plugin. mirror reads the data files.
"""

import argparse
import fcntl
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import mirror
import snapshot
from board_server import parkable, plugin_version, registry_dir

HERE = Path(__file__).resolve().parent
STREAM_TIMEOUT = 30       # seconds without a line from the server, pings included, before the waiter reconnects
DUE_MARGIN = 0.1          # seconds the waiter reads past a due time, so the card counts as due when the read ends
NAME_TAKEN_SECONDS = 15   # a dead session's waiter holds its name until the server's next ping, up to 10 s
STOP_SECONDS = 5
STALE_AFTER = timedelta(hours=24)
BLOCK_LINES_MAX = 30
LINES_BEHIND_MAX = 5      # Claude's transcript lines after the last write of a card's blocks before check reports it
# A `resume` line written in the same batch that takes a card out of parking carries the session's time, which comes
# before the server's `unparkedAt` stamp. A line up to this long before the stamp still counts.
RESUME_MARGIN = timedelta(minutes=5)
STATUS_LINES_MAX = 40
COMPACT_MAX_AGE = timedelta(minutes=30)  # a compact request older than this is not acted on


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
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(lock, fcntl.LOCK_UN)
        return True


def stop_server(project, server):
    """Stops a server that has just answered the ping, and waits until it no longer answers and its lock is free.
    Another command may replace the server in the meantime: a server that answers and is not older ends the wait."""
    try:
        os.kill(server["pid"], signal.SIGTERM)
    except ProcessLookupError:
        pass  # it ended between the ping and now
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
    subprocess.Popen([sys.executable, str(HERE / "board_server.py"), "--project", str(project)],
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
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


def card_name(card):
    return ("W" + str(card["no"]) + " " if has_number(card) else "") + str(card.get("title") or card["id"])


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


# The waiter.

def watched_processes():
    """The shell that started the waiter and the process above it, the session. The waiter ends when either is gone."""
    parent = os.getppid()
    above = subprocess.run(["ps", "-o", "ppid=", "-p", str(parent)], capture_output=True, text=True).stdout.strip()
    return [parent] + ([int(above)] if above and int(above) > 1 else [])


def alive(processes):
    if os.getppid() != processes[0]:
        return False
    for pid in processes[1:]:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
    return True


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


def due_cards(board, session, home, now):
    found = [card for card in board["streams"] if owns(card, session, home) and is_overdue(card, now)]
    return sorted(found, key=lambda card: parse_time(card["due"]))


def read_timeout(board, session, home):
    """How long the next read of the stream may wait: STREAM_TIMEOUT, or less when a parked card falls due sooner."""
    now = utc_now()
    coming = [parse_time(card["due"]) for card in board.get("streams", []) if owns(card, session, home) and waits_for_due(card) and parse_time(card["due"]) > now]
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
            if name == "docs":
                board[payload["collection"]] = [dict(doc["data"], id=doc["id"]) for doc in payload["docs"]]
                versions[payload["collection"]] = {doc["id"]: doc["version"] for doc in payload["docs"]}
            woken = wake_reasons(board, session, home, versions)
            if woken:
                return woken
    finally:
        connection.close()


def wait(folder, session):
    """Waits from the folder the command was run in. A join is resolved again at every pass, so a waiter whose home
    board is gone exits with the reason and never starts a server in its folder."""
    processes = watched_processes()
    refused_since = None
    while True:
        project, _ = board_folder(folder)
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
        print_wake(meta_board(board), replies, due, compact, copy, versions)
        return


def print_wake(meta, replies, due, compact, copy, versions):
    echo = "on" if meta.get("echoReplies") is True else "off"
    counts = []
    if replies:
        counts.append(str(len(replies)) + (" reply waits." if len(replies) == 1 else " replies wait."))
    if due:
        counts.append(str(len(due)) + (" parked card is due." if len(due) == 1 else " parked cards are due."))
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
        print(json.dumps(fields, ensure_ascii=False))
    for card in due:
        fields = {"card": card_name(card), "stream": card["id"], "waitingOn": card.get("waitingOn"), "due": card.get("due"),
                  "atDue": card.get("atDue"), "version": versions["streams"].get(card["id"])}
        print(json.dumps(fields, ensure_ascii=False))


# Clerk work.

def is_stale(card, now):
    """A card still in play whose last update is more than a day old, or has no readable time."""
    if card.get("archived") or card.get("state") in ("done", "parked"):
        return False
    updated = parse_time(card.get("updatedAt"))
    return updated is None or now - updated > STALE_AFTER


def status(board, session, home):
    now = utc_now()
    owned = sorted((c for c in board["streams"] if owns(c, session, home)), key=lambda c: (not has_number(c), c["no"] if has_number(c) else 0))
    live = [c for c in owned if not c.get("archived")]
    lines = []
    for card in live:
        mine = [i for i in board["items"] if i.get("stream") == card["id"]]
        open_items = [i for i in mine if i.get("status") == "open" and i.get("askedBy") != "you"]
        answered = [i for i in mine if i.get("status") == "answered"]
        stale = is_stale(card, now)
        parked = card.get("state") == "parked"
        if not (open_items or answered or stale or parked):
            continue
        line = card_name(card) + ": " + str(card.get("state") or "no state") + ", " + str(len(open_items)) + " open, " + str(len(answered)) + " answered"
        waiting = sum(1 for i in answered if unseen(i))
        if waiting:
            line += " (" + str(waiting) + " not read yet)"
        if parked and parkable(card):
            line += ", waiting on " + card["waitingOn"] + ", due " + card["due"] + (", OVERDUE" if is_overdue(card, now) else "")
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
    for card in board["streams"]:
        if has_number(card):
            numbers.setdefault(card["no"], []).append(card["id"])
        else:
            findings.append("Card " + card["id"] + " has no number.")
    for no, ids in sorted(numbers.items()):
        if len(ids) > 1:
            findings.append("W" + str(no) + " is held by more than one card: " + ", ".join(ids) + ".")
    last_no = meta_board(board).get("lastNo")
    highest = max(numbers, default=0)
    if highest > (last_no if isinstance(last_no, int) else 0):
        findings.append("meta/board.lastNo is " + str(last_no) + ", below the highest card number W" + str(highest) + ".")

    for card in board["streams"]:
        if owns(card, session, home):
            findings += card_findings(card, board, now)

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
    if not has_resume_line(card, board["talk"]):
        findings.append(card_name(card) + " left parking at " + str(card["unparkedAt"]) + " without a resume line. Add a talk line of kind resume: what it waited on, what happened, where it stands, the next move.")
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


def print_write_findings(server, writes, results):
    """After a write, prints on stderr what `check` finds on the cards it touched. The write has succeeded already, so a
    failure here prints nothing and never fails the command."""
    if not any(entry.get("collection") in ("streams", "items") for entry in writes):
        return
    try:
        board = read_board(server)
        cards = written_cards(writes, results, board)
        now = utc_now()
        findings = [line for card in board["streams"] if card["id"] in cards for line in card_findings(card, board, now)]
    except (Exception, SystemExit):
        return
    if findings:
        sys.stdout.flush()
        print("Check on what you just wrote:\n" + "\n".join(findings), file=sys.stderr)


def new_card(server, card_id, title, owner):
    """Takes the next card number and writes the card, in one batch pinned on meta/board's version."""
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
    parser.add_argument("--project", default=".")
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


def main():
    args = parse_arguments()
    project = Path(args.project).resolve()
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
        wait(project, args.session)
        return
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
            subprocess.run(["open", url])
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
        results = write(server, [entry])
        print(json.dumps(results[0]))
        print_write_findings(server, [entry], results)
    elif args.command == "batch":
        writes = batch_writes(Path(args.file))
        results = write(server, writes)
        for result in results:
            print(json.dumps(result))
        print_write_findings(server, writes, results)
    elif args.command == "status":
        status(read_board(server), args.session or default_session, home)
    elif args.command == "new-card":
        new_card(server, args.doc_id, args.title, args.owner)
    elif args.command == "check":
        check(read_board(server), args.session or default_session, home)
    elif args.command == "snapshot":
        write_snapshot(server, project)
    elif args.command == "restore":
        restore(server, Path(args.file))


if __name__ == "__main__":
    main()
