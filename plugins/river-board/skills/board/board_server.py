"""The board's local server: serves the page and keeps the board's documents as files.

Usage:
  python3 board_server.py --project <project folder> [--idle-seconds 1800]

One server per project. It binds 127.0.0.1 and writes <project>/.claude/board/server.json with its port, pid and
token. The file stays after the server ends, so the next server takes the same token, and the same port when it is
free, and an open page reconnects by itself. Every document is one file, <project>/.claude/board/data/<collection>/<id>.json, holding
{"id", "data", "version"}. The server is the only writer. A write with a stale `if_version` is refused.

At every start it also lists the board in the user's registry of boards, ~/.claude/river-board/boards/ (or
$RIVER_BOARD_HOME/boards/ when that is set), so a session in another folder can find it and join it.

The page and board.py read the documents over HTTP and get every change on one event stream. The server ends by
itself after the idle time with no page open and no waiter connected. board.py starts it when it is not running,
and replaces it, with SIGTERM, when the running server reports a version older than the plugin's.
"""

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import signal
import string
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from snapshot import COLLECTIONS, DOC_ID

PAGE = Path(__file__).with_name("board.html")
PING_SECONDS = 10
MAX_BODY = 20 * 1024 * 1024
ID_LETTERS = string.ascii_lowercase + string.digits
ISO_START = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")

# Put in front of board.html when it is served. It gives the page the same `window.claude.use("db")` it had on
# claude.ai, over this server, plus `window.board.onListening` for the header's listening state.
STAND_IN = """
(() => {
  const TOKEN = __TOKEN__;
  const HEADERS = { "Content-Type": "application/json", "X-Board-Token": TOKEN };

  async function call(method, path, body) {
    const response = await fetch(path, { method, headers: HEADERS, body: body ? JSON.stringify(body) : undefined });
    const answer = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(answer.error || "the board's server answered " + response.status);
    return answer;
  }
  async function write(op) { return (await call("POST", "/api/write", { writes: [op] })).results[0]; }

  // One event stream carries every collection. The latest documents are kept for a late onSnapshot.
  // `listening` names the sessions whose waiter is connected, and the home session.
  const latest = {}, listeners = {}, errorListeners = [], listeningListeners = [];
  let listening = { sessions: [], home: "" };
  const snapshotOf = (docs) => ({ docs: docs.map(d => ({ id: d.id, data: () => d.data })) });
  const events = new EventSource("/events?role=page&token=" + encodeURIComponent(TOKEN));
  events.addEventListener("docs", (event) => {
    const { collection, docs } = JSON.parse(event.data);
    latest[collection] = docs;
    for (const callback of listeners[collection] || []) callback(snapshotOf(docs));
  });
  events.addEventListener("listening", (event) => {
    listening = JSON.parse(event.data);
    for (const callback of listeningListeners) callback(listening);
  });
  // The stream reconnects by itself. Until it does, no session counts as listening.
  events.onerror = () => {
    listening = { sessions: [], home: listening.home };
    for (const callback of listeningListeners) callback(listening);
    const error = new Error("lost the connection to the board's server. Run /board in the session to start it again");
    for (const callback of errorListeners) callback(error);
  };

  const db = {
    collection(name) {
      return {
        async add(data) { return { id: (await write({ op: "add", collection: name, data })).id }; },
        onSnapshot(callback, onError) {
          (listeners[name] = listeners[name] || []).push(callback);
          if (onError) errorListeners.push(onError);
          if (latest[name]) callback(snapshotOf(latest[name]));
          return () => {};
        },
      };
    },
    doc(path) {
      const [collection, id] = path.split("/");
      return {
        async get() {
          const response = await fetch("/api/docs/" + collection + "/" + encodeURIComponent(id), { headers: HEADERS });
          if (response.status === 404) return { exists: false, data: () => undefined };
          const answer = await response.json();
          if (!response.ok) throw new Error(answer.error || "the board's server answered " + response.status);
          return { exists: true, data: () => answer.data, version: answer.version };
        },
        set(data) { return write({ op: "set", collection, doc_id: id, data }); },
        // options.ifVersion pins the write: it is refused when the document has moved on.
        update(data, options) { return write({ op: "update", collection, doc_id: id, data, if_version: options && options.ifVersion }); },
        delete() { return write({ op: "delete", collection, doc_id: id }); },
        acquire({ holder, ttlMs }) { return call("POST", "/api/acquire", { collection, doc_id: id, holder, ttl_ms: ttlMs }); },
      };
    },
  };

  window.claude = { use: async (name) => (name === "db" ? db : null) };
  window.board = {
    onListening(callback) { listeningListeners.push(callback); callback(listening); },
    meters: () => call("GET", "/api/meters"),
    ping: () => call("GET", "/api/ping"),
  };
})();
"""


class Refused(Exception):
    """A request the server turns down, with the HTTP status to answer."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def merge(base, patch):
    """An update merges nested objects field by field. Any other value, lists included, replaces the old one."""
    result = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def event_text(name, payload):
    return "event: " + name + "\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def iso_utc(text):
    """An ISO time in UTC, such as 2026-12-09T08:00:00Z, as a datetime, or None. A time without a zone counts as UTC."""
    if not isinstance(text, str) or not ISO_START.match(text):
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.utcoffset() not in (None, timedelta(0)):
        return None
    return moment.replace(tzinfo=timezone.utc)


def parkable(card):
    """A parked card says what it waits on, when it is due, and what the session does then."""
    waiting_on = card.get("waitingOn")
    return isinstance(waiting_on, str) and waiting_on.strip() != "" and iso_utc(card.get("due")) is not None and card.get("atDue") in ("check", "ask")


def read_meters(board_dir, home_claude_id):
    """The meters for the page, from the files the status line feed writes in .claude/board/meters/, one per Claude
    Code session, and the older .claude/board/meters.json. The quotas belong to the account, so they come from the
    newest file by its `at`. The context window comes from the home session's file when the server knows that
    session's id and the file exists, else from the newest. A file that does not parse, or has no readable `at`, is
    skipped. No file gives {}."""
    found = []
    for path in sorted((board_dir / "meters").glob("*.json")) + [board_dir / "meters.json"]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and iso_utc(data.get("at")) is not None:
            found.append((path, data))
    if not found:
        return {}
    newest_entry = max(found, key=lambda entry: iso_utc(entry[1]["at"]))
    newest = newest_entry[1]
    home = next((entry for entry in found if home_claude_id and entry[0] == board_dir / "meters" / (home_claude_id + ".json")), None)
    ctx_path, ctx_data = home or newest_entry
    number = lambda value: value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    reset = newest.get("h5reset")
    # `at` dates the quotas, `ctxAt` the context window. `ctxSession` says whether the context window is the home
    # session's own ("home") or the most recent session's ("newest").
    return {"ctx": number(ctx_data.get("ctx")), "h5": number(newest.get("h5")), "h5reset": reset if isinstance(reset, (str, int, float)) else None,
            "d7": number(newest.get("d7")), "at": newest["at"], "ctxAt": ctx_data["at"], "ctxSession": "home" if home else "newest",
            "source": str(ctx_path.relative_to(board_dir))}


def plugin_version():
    """The plugin's version from .claude-plugin/plugin.json, two folders above this skill's folder, or None."""
    try:
        manifest = Path(__file__).resolve().parents[2] / ".claude-plugin" / "plugin.json"
        return json.loads(manifest.read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError, AttributeError):
        return None


class Store:
    """The documents in memory and on disk, the open event streams and the leases. One lock guards them all. It is
    re-entrant, so a write that holds it can list a collection for its broadcast."""

    def __init__(self, data_dir, pointer_file):
        self.data_dir = data_dir
        self.pointer_file = pointer_file
        self.lock = threading.RLock()
        self.docs = {name: {} for name in COLLECTIONS}
        self.streams = []           # (role, session, queue) for every open event stream
        self.leases = {}            # "collection/id" -> (holder, expires)
        # Session name -> the Claude Code session id its waiter sent. Kept in a file beside the data, so a restarted
        # server still knows the home session's meters file before its waiter reconnects.
        self.claude_ids_file = data_dir.parent / "claude_ids.json"
        try:
            self.claude_ids = json.loads(self.claude_ids_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.claude_ids = {}
        if not isinstance(self.claude_ids, dict):
            self.claude_ids = {}
        self.quiet_since = time.monotonic()
        for name in COLLECTIONS:
            folder = data_dir / name
            folder.mkdir(parents=True, exist_ok=True)
            for file in folder.glob("*.json"):
                doc = json.loads(file.read_text(encoding="utf-8"))
                self.docs[name][doc["id"]] = doc

    def listing(self, collection):
        with self.lock:
            return sorted(self.docs[collection].values(), key=lambda doc: doc["id"])

    def get(self, collection, doc_id):
        with self.lock:
            return self.docs[collection].get(doc_id)

    # Writes. A batch is checked whole before anything is written, so it is applied all or nothing.

    def write(self, writes, restore=False):
        with self.lock:
            planned = [self.plan(write, restore) for write in writes]
            named = [(collection, doc_id.lower()) for collection, doc_id, _ in planned]
            if len(named) != len(set(named)):
                raise Refused(400, "a batch may name a document only once (ids that differ only in case count as one)")
            done = []
            try:
                for collection, doc_id, doc in planned:
                    done.append((collection, doc_id, self.docs[collection].get(doc_id)))
                    self.persist(collection, doc_id, doc)
            except OSError as error:
                self.put_back(done)
                raise Refused(500, "the batch was not applied: " + str(error))
            for collection in dict.fromkeys(collection for collection, _, _ in planned):
                self.broadcast(event_text("docs", {"collection": collection, "docs": self.listing(collection)}))
        return [{"id": doc_id, "version": doc["version"] if doc else None} for _, doc_id, doc in planned]

    def plan(self, write, restore=False):
        """The document one write leads to, or None for a delete. Refuses a bad write or a stale if_version. A restore
        skips the parking check, since a snapshot keeps cards as they were saved."""
        op, collection = write.get("op"), write.get("collection")
        if collection not in COLLECTIONS:
            raise Refused(400, "unknown collection: " + str(collection))
        doc_id = self.new_id(collection) if op == "add" else str(write.get("doc_id", ""))
        if not DOC_ID.match(doc_id):
            raise Refused(400, "bad document id: " + json.dumps(doc_id))
        current = self.docs[collection].get(doc_id)
        twin = self.case_twin(collection, doc_id)
        if current is None and twin and op != "delete":
            raise Refused(409, collection + "/" + twin + " exists already. An id that differs only in case would share its file.")
        expected = write.get("if_version")
        if expected is not None and (current is None or current["version"] != expected):
            found = current["version"] if current else "none"
            raise Refused(409, collection + "/" + doc_id + " is at version " + str(found) + ", not " + str(expected) + ". Read it again.")
        if op == "delete":
            return collection, doc_id, None
        data = write.get("data")
        if not isinstance(data, dict):
            raise Refused(400, "data must be a JSON object")
        if op == "update":
            if current is None:
                raise Refused(404, "no document " + collection + "/" + doc_id + " to update")
            data = merge(current["data"], data)
        elif op not in ("set", "add"):
            raise Refused(400, "unknown op: " + str(op))
        # Only a write that sets the state to parked is checked, so the page's own writes and cards already parked
        # keep working.
        if collection == "streams" and not restore and write["data"].get("state") == "parked":
            if not parkable(data) or iso_utc(data["due"]) <= datetime.now(timezone.utc):
                raise Refused(400, collection + "/" + doc_id + ": a parked card needs waitingOn (what it waits on), due (an ISO UTC time in the future, such as 2026-12-09T08:00:00Z) and atDue (check or ask)")
        # A write of a card's blocks (its Updates and findings) stamps when they were written, so `board.py check` can
        # tell a card whose blocks fell behind its transcript. A restore keeps the snapshot's stamp.
        if collection == "streams" and not restore and "blocks" in write["data"]:
            data = dict(data, blocksAt=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        # A write that takes a card out of parking stamps when, so `board.py check` can tell a card that left parking
        # without a `resume` transcript line. A restore keeps the snapshot's stamp.
        if collection == "streams" and not restore and current and current["data"].get("state") == "parked" and data.get("state") != "parked":
            data = dict(data, unparkedAt=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        version = (current["version"] if current else 0) + 1
        return collection, doc_id, {"id": doc_id, "data": data, "version": version}

    def new_id(self, collection):
        while True:
            doc_id = "".join(secrets.choice(ID_LETTERS) for _ in range(20))
            if doc_id not in self.docs[collection] and not self.case_twin(collection, doc_id):
                return doc_id

    def case_twin(self, collection, doc_id):
        """An existing id equal to this one except for case. The Mac's file system would give both one file."""
        lowered = doc_id.lower()
        return next((other for other in self.docs[collection] if other != doc_id and other.lower() == lowered), None)

    def persist(self, collection, doc_id, doc):
        """Writes the file first, then memory, so a failed write leaves memory as it was."""
        path = self.data_dir / collection / (doc_id + ".json")
        if doc is None:
            path.unlink(missing_ok=True)
            self.docs[collection].pop(doc_id, None)
            return
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
        self.docs[collection][doc_id] = doc

    def put_back(self, done):
        """Puts back the documents a failed batch had already written, newest first."""
        for collection, doc_id, previous in reversed(done):
            try:
                self.persist(collection, doc_id, previous)
            except OSError:
                pass

    # Leases: the page holds one on meta/board for a second while it takes a card number.

    def acquire(self, collection, doc_id, holder, ttl_ms):
        key, now = collection + "/" + doc_id, time.monotonic()
        with self.lock:
            current = self.leases.get(key)
            if current and current[0] != holder and current[1] > now:
                return False
            self.leases[key] = (holder, now + ttl_ms / 1000)
            return True

    # Event streams. A new stream gets every collection first, then each change as it happens.

    def open_stream(self, role, session, claude_id=""):
        """Refuses a waiter whose session name already listens. The check and the registration share one lock hold,
        so two waiters that connect at once cannot both get in. A waiter's Claude Code session id is kept for its
        session name."""
        stream = queue.Queue()
        with self.lock:
            if role == "waiter" and session in self.waiting_sessions():
                raise Refused(409, "a session named " + json.dumps(session) + " already listens on this board")
            if role == "waiter" and claude_id and self.claude_ids.get(session) != claude_id:
                self.claude_ids[session] = claude_id
                temporary = self.claude_ids_file.with_name(self.claude_ids_file.name + ".tmp")
                try:
                    temporary.write_text(json.dumps(self.claude_ids), encoding="utf-8")
                    os.replace(temporary, self.claude_ids_file)
                except OSError:
                    pass  # kept in memory until the server ends
            for name in COLLECTIONS:
                stream.put(event_text("docs", {"collection": name, "docs": self.listing(name)}))
            self.streams.append((role, session, stream))
            self.announce_listening()
        return stream

    def close_stream(self, stream):
        with self.lock:
            self.streams = [entry for entry in self.streams if entry[2] is not stream]
            self.announce_listening()
            if not self.streams:
                self.quiet_since = time.monotonic()

    def announce_listening(self):
        self.broadcast(event_text("listening", {"sessions": self.waiting_sessions(), "home": self.home_session()}))

    def waiting_sessions(self):
        with self.lock:
            return sorted({session for role, session, _ in self.streams if role == "waiter"})

    def home_session(self):
        try:
            return json.loads(self.pointer_file.read_text(encoding="utf-8")).get("session") or ""
        except (OSError, ValueError, AttributeError):
            return ""

    def broadcast(self, text):
        for _, _, stream in self.streams:
            stream.put(text)

    def count(self, role):
        with self.lock:
            return sum(1 for stream_role, _, _ in self.streams if stream_role == role)

    def idle_seconds(self):
        with self.lock:
            return 0 if self.streams else time.monotonic() - self.quiet_since


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.handle_safely(self.route_get)

    def do_POST(self):
        self.handle_safely(self.route_post)

    def log_message(self, format, *args):
        pass

    def handle_safely(self, route):
        try:
            self.check_caller()
            route(urlparse(self.path))
        except Refused as refusal:
            self.send_json(refusal.status, {"error": str(refusal)})

    def check_caller(self):
        """Only this server's own page and board.py get in. Another web page on this machine cannot send this
        server's Host and Origin, and cannot read the token, which only the page itself and server.json hold."""
        own = "127.0.0.1:" + str(self.server.server_port)
        if self.headers.get("Host") != own:
            raise Refused(403, "wrong Host")
        origin = self.headers.get("Origin")
        if origin is not None and origin != "http://" + own:
            raise Refused(403, "wrong Origin")
        url = urlparse(self.path)
        if url.path == "/":
            return
        given = self.headers.get("X-Board-Token") or parse_qs(url.query).get("token", [""])[0]
        if not hmac.compare_digest(given.encode("utf-8"), self.server.token.encode("utf-8")):
            raise Refused(403, "wrong token")

    def route_get(self, url):
        store = self.server.store
        parts = url.path.strip("/").split("/")
        if url.path == "/":
            self.send_page()
        elif url.path == "/events":
            query = parse_qs(url.query)
            role = "waiter" if query.get("role") == ["waiter"] else "page"
            self.send_events(role, query.get("session", [""])[0], query.get("claude_session", [""])[0])
        elif url.path == "/api/ping":
            # `board` is this plugin's board.py, for the page's "Run once: python3 <board.py> meters-setup".
            self.send_json(200, {"pages": store.count("page"), "waiters": store.count("waiter"), "sessions": store.waiting_sessions(),
                                 "version": self.server.version, "board": str(PAGE.resolve().with_name("board.py"))})
        elif url.path == "/api/meters":
            with store.lock:
                home_claude_id = store.claude_ids.get(store.home_session())
            self.send_json(200, read_meters(store.data_dir.parent, home_claude_id))
        elif len(parts) == 3 and parts[:2] == ["api", "docs"] and parts[2] in COLLECTIONS:
            self.send_json(200, {"docs": store.listing(parts[2])})
        elif len(parts) == 4 and parts[:2] == ["api", "docs"] and parts[2] in COLLECTIONS:
            doc_id = unquote(parts[3])
            doc = store.get(parts[2], doc_id)
            if doc is None:
                raise Refused(404, "no document " + parts[2] + "/" + doc_id)
            self.send_json(200, doc)
        else:
            raise Refused(404, "no such address")

    def route_post(self, url):
        body = self.read_json()
        if url.path == "/api/write":
            writes = body.get("writes")
            if not isinstance(writes, list) or not all(isinstance(w, dict) for w in writes):
                raise Refused(400, "writes must be a list of objects")
            self.send_json(200, {"results": self.server.store.write(writes, restore=body.get("restore") is True)})
        elif url.path == "/api/acquire":
            ttl = body.get("ttl_ms")
            if not isinstance(ttl, (int, float)):
                raise Refused(400, "ttl_ms must be a number")
            acquired = self.server.store.acquire(str(body.get("collection")), str(body.get("doc_id")), str(body.get("holder")), ttl)
            self.send_json(200, {"acquired": acquired})
        else:
            raise Refused(404, "no such address")

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise Refused(413, "request too large")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            raise Refused(400, "the body is not JSON")
        if not isinstance(body, dict):
            raise Refused(400, "the body must be a JSON object")
        return body

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_page(self):
        # Served as a full document, as claude.ai served it, so the browser does not fall back to quirks mode.
        head = '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        stand_in = "<script>" + STAND_IN.replace("__TOKEN__", json.dumps(self.server.token)) + "</script>\n"
        body = (head + stand_in + PAGE.read_text(encoding="utf-8")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def send_events(self, role, session, claude_id):
        store = self.server.store
        stream = store.open_stream(role, session, claude_id)
        # The page and the waiter send nothing after their request, so a read returns only when they close the
        # connection. It then ends the stream at once, which keeps the listening state and the idle time exact.
        threading.Thread(target=lambda: (self.rfile.read(1), stream.put(None)), daemon=True).start()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                try:
                    text = stream.get(timeout=PING_SECONDS)
                except queue.Empty:
                    text = ": ping\n\n"
                if text is None:
                    break
                self.wfile.write(text.encode("utf-8"))
                self.wfile.flush()
        except OSError:
            pass  # the page or the waiter went away
        finally:
            store.close_stream(stream)


def write_server_file(path, port, token):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps({"port": port, "pid": os.getpid(), "token": token}), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def registry_dir():
    """The user's registry of boards: one file per board, so that `board.py boards` in another folder finds them."""
    base = os.environ.get("RIVER_BOARD_HOME")
    return (Path(base) if base else Path.home() / ".claude" / "river-board") / "boards"


def registry_file(project):
    """A board's file in the registry, named by a short hash of its resolved project folder."""
    return registry_dir() / (hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:16] + ".json")


def register(project, pointer_file):
    """Writes this board's entry in the registry: the folder, the pointer's title and home session, and the start
    time. No port, pid or token. A failure is ignored: the board works without the entry."""
    try:
        pointer = json.loads(pointer_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pointer = {}
    if not isinstance(pointer, dict):
        pointer = {}
    entry = {"project": str(project), "title": pointer.get("title"), "session": pointer.get("session"),
             "startedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    path = registry_file(project)
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass


def previous_address(path):
    """The port and token of the last server of this project, or (0, None)."""
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, None
    port, token = info.get("port"), info.get("token")
    return (port if isinstance(port, int) else 0), (token if isinstance(token, str) and token else None)


def stop_when_idle(server, store, idle_seconds):
    while True:
        time.sleep(min(30, idle_seconds / 4))
        if store.idle_seconds() > idle_seconds:
            server.shutdown()
            return


def stop_between_writes(store):
    """The SIGTERM handler. It takes the store's lock and never gives it back, so a stop never lands in the middle of
    a write. os._exit ends the process at once, before another thread could take the lock."""
    store.lock.acquire()
    os._exit(0)


def main():
    parser = argparse.ArgumentParser(description="The board's local server.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--idle-seconds", type=float, default=1800)
    args = parser.parse_args()

    project = Path(args.project).resolve()
    board_dir = project / ".claude" / "board"
    board_dir.mkdir(parents=True, exist_ok=True)
    # One server per project: the lock is held for the server's whole life.
    lock = open(board_dir / "server.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("A board server already runs for this project.")

    server_file = board_dir / "server.json"
    port, token = previous_address(server_file)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)  # the old port is taken: any free one
    server.store = Store(board_dir / "data", board_dir.parent / "board.json")
    server.token = token or secrets.token_urlsafe(32)
    server.version = plugin_version()
    signal.signal(signal.SIGTERM, lambda signum, frame: stop_between_writes(server.store))
    write_server_file(server_file, server.server_port, server.token)
    register(project, board_dir.parent / "board.json")
    threading.Thread(target=stop_when_idle, args=(server, server.store, args.idle_seconds), daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
