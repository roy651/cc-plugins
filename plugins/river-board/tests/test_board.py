"""Tests for the board's local server and board.py. Standard library only.

Run from the plugin folder:
  python3 -m unittest discover -s tests

Each test makes its own project folder under the system temp folder (TMPDIR) and starts its own server.
Set BOARD_SNAPSHOT to a copy of a real snapshot.json to also restore it and compare the counts.
"""

import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

SKILL = Path(__file__).resolve().parent.parent / "skills" / "board"
SERVER = SKILL / "board_server.py"
CLI = SKILL / "board.py"
PAGE = SKILL / "board.html"
COLLECTIONS = ["meta", "streams", "items", "talk", "log", "reads", "pins"]
NODE = shutil.which("node")
PLUGIN_VERSION = json.loads((SKILL.parent.parent / ".claude-plugin" / "plugin.json").read_text())["version"]
sys.path.insert(0, str(SKILL))
import board  # noqa: E402


def page_function(name, html=None):
    """The source of one function of board.html (or of the given page), found by counting braces from its declaration."""
    html = PAGE.read_text() if html is None else html
    start = html.index("function " + name + "(")
    start = html.rindex("\n", 0, start) + 1
    depth, index = 0, html.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(html[index], 0)
        index += 1
        if depth == 0:
            return html[start:index]


def utc_in(seconds):
    """An ISO UTC time this many seconds from now, with microseconds."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def parked(title, due, **extra):
    return dict({"title": title, "state": "parked", "waitingOn": "a run", "due": due, "atDue": "check"}, **extra)


def wait_until(condition, seconds, step=0.1):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(step)
    return False


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.project = Path(tempfile.mkdtemp(prefix="board-test-"))
        (self.project / ".claude").mkdir()
        (self.project / ".claude" / "board.json").write_text(json.dumps({"mode": "local", "title": "Test", "session": "home"}))
        self.processes = []

    def tearDown(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                process.wait()

    def start_server(self, *extra, server=SERVER):
        process = subprocess.Popen([sys.executable, str(server), "--project", str(self.project), *extra])
        self.processes.append(process)
        server_file = self.project / ".claude" / "board" / "server.json"

        def written_by_this_server():
            try:
                return json.loads(server_file.read_text())["pid"] == process.pid
            except (OSError, ValueError):
                return False
        self.assertTrue(wait_until(written_by_this_server, 5), "the server wrote no server.json")
        self.info = json.loads(server_file.read_text())
        return process

    def skill_copy(self, version):
        """The server of a copy of the skill folder under its own plugin.json, so that it reports another version."""
        root = Path(tempfile.mkdtemp(prefix="board-plugin-"))
        shutil.copytree(SKILL, root / "skills" / "board", ignore=shutil.ignore_patterns("__pycache__"))
        (root / ".claude-plugin").mkdir()
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}))
        return root / "skills" / "board" / "board_server.py"

    def adopt_server(self):
        """Reads server.json again after board.py started a server of its own, and stops that server at the end."""
        self.info = json.loads((self.project / ".claude" / "board" / "server.json").read_text())

        def stop(pid=self.info["pid"]):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.addCleanup(stop)

    def call(self, method, path, body=None, token=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.info["port"], timeout=10)
        sent = {"Content-Type": "application/json", "X-Board-Token": self.info["token"] if token is None else token}
        sent.update(headers or {})
        connection.request(method, path, body=None if body is None else json.dumps(body), headers=sent)
        response = connection.getresponse()
        raw = response.read()
        connection.close()
        return response.status, (json.loads(raw) if raw and response.getheader("Content-Type", "").startswith("application/json") else raw)

    def write(self, *writes):
        return self.call("POST", "/api/write", {"writes": list(writes)})

    def restore_write(self, *writes):
        """A write marked as a restore, as board.py restore sends it: the server skips the parking check."""
        return self.call("POST", "/api/write", {"writes": list(writes), "restore": True})

    def run_node(self, script, *args):
        """Runs a script under node with the stand-in this server serves, its fetch pointed at the server."""
        page = self.call("GET", "/", token="")[1].decode()
        stand_in = page[page.index("<script>") + len("<script>"):page.index("</script>")]
        folder = Path(tempfile.mkdtemp(prefix="board-node-"))
        (folder / "stand_in.js").write_text(stand_in)
        (folder / "test.js").write_text(script)
        result = subprocess.run([NODE, str(folder / "test.js"), "http://127.0.0.1:" + str(self.info["port"]), str(folder / "stand_in.js"), *args], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, str(CLI), "--project", str(self.project), *args], capture_output=True, text=True, timeout=timeout)

    def open_stream(self, role, session=""):
        """An event stream read on a thread. Returns the list the events land in, and the socket (shut it down to
        close the stream: a plain close waits for the reading thread)."""
        connection = socket.create_connection(("127.0.0.1", self.info["port"]), timeout=30)
        connection.sendall(("GET /events?role=" + role + "&session=" + quote(session, safe="") + "&token=" + quote(self.info["token"], safe="") + " HTTP/1.1\r\nHost: 127.0.0.1:" + str(self.info["port"]) + "\r\n\r\n").encode())
        lines = connection.makefile("rb")
        self.assertIn(b" 200 ", lines.readline())
        events = []

        def read():
            name = None
            try:
                for line in lines:
                    line = line.decode().rstrip("\r\n")
                    if line.startswith("event: "):
                        name = line[7:]
                    elif line.startswith("data: "):
                        events.append((name, json.loads(line[6:])))
            except (OSError, ValueError):
                pass

        threading.Thread(target=read, daemon=True).start()
        return events, connection


class ServerTest(BoardTest):
    def test_version_refusal(self):
        self.start_server()
        status, answer = self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "A"}})
        self.assertEqual((status, answer["results"][0]["version"]), (200, 1))
        status, _ = self.write({"op": "update", "collection": "meta", "doc_id": "board", "data": {"title": "B"}, "if_version": 1})
        self.assertEqual(status, 200)
        status, answer = self.write({"op": "update", "collection": "meta", "doc_id": "board", "data": {"title": "C"}, "if_version": 1})
        self.assertEqual(status, 409)
        self.assertIn("version 2", answer["error"])
        stored = json.loads((self.project / ".claude/board/data/meta/board.json").read_text())
        self.assertEqual((stored["data"]["title"], stored["version"]), ("B", 2))

    def test_batch_is_all_or_nothing(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"lastNo": 1}})
        status, _ = self.write({"op": "set", "collection": "streams", "doc_id": "s1", "data": {"no": 2}},
                               {"op": "update", "collection": "meta", "doc_id": "board", "data": {"lastNo": 2}, "if_version": 7})
        self.assertEqual(status, 409)
        self.assertEqual(self.call("GET", "/api/docs/streams")[1]["docs"], [])

    def test_bad_token_refused(self):
        self.start_server()
        body = {"writes": [{"op": "set", "collection": "items", "doc_id": "x", "data": {}}]}
        for token in ["wrong", ""]:
            self.assertEqual(self.call("GET", "/api/docs/items", token=token)[0], 403)
            self.assertEqual(self.call("POST", "/api/write", body, token=token)[0], 403)
            self.assertEqual(self.call("GET", "/events?role=page&token=" + token, token=token)[0], 403)
        self.assertFalse((self.project / ".claude/board/data/items/x.json").exists())

    def test_other_web_page_refused(self):
        self.start_server()
        port = str(self.info["port"])
        body = {"writes": [{"op": "set", "collection": "items", "doc_id": "x", "data": {}}]}
        self.assertEqual(self.call("POST", "/api/write", body, headers={"Origin": "http://localhost:3000"})[0], 403)
        self.assertEqual(self.call("POST", "/api/write", body, headers={"Origin": "null"})[0], 403)
        self.assertEqual(self.call("GET", "/", headers={"Host": "evil.example:" + port})[0], 403)
        self.assertEqual(self.call("POST", "/api/write", body, headers={"Origin": "http://127.0.0.1:" + port})[0], 200)

    def test_two_writers_on_one_document(self):
        self.start_server()
        self.write({"op": "set", "collection": "streams", "doc_id": "s1", "data": {"title": "T"}})

        # Both read version 1 and write pinned on it: one wins, the other is refused.
        statuses = []
        writers = [threading.Thread(target=lambda n=n: statuses.append(self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"by": n}, "if_version": 1})[0])) for n in range(2)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join()
        self.assertEqual(sorted(statuses), [200, 409])

        # Unpinned writes from two writers at once all land, none lost.
        def hammer(field):
            for n in range(25):
                self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {field: n}})
        writers = [threading.Thread(target=hammer, args=(field,)) for field in ("a", "b")]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join()
        stored = json.loads((self.project / ".claude/board/data/streams/s1.json").read_text())
        self.assertEqual((stored["version"], stored["data"]["a"], stored["data"]["b"]), (52, 24, 24))

    def test_idle_exit(self):
        process = self.start_server("--idle-seconds", "2")
        events, connection = self.open_stream("page")
        time.sleep(4)
        self.assertIsNone(process.poll(), "the server ended while a page was open")
        connection.shutdown(socket.SHUT_RDWR)
        self.assertTrue(wait_until(lambda: process.poll() is not None, 8), "the server did not end when idle")

    def test_waiter_keeps_server_alive(self):
        process = self.start_server("--idle-seconds", "2")
        waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes.append(waiter)
        time.sleep(4)
        self.assertIsNone(process.poll(), "the server ended while a waiter was connected")
        waiter.kill()
        waiter.wait()
        self.assertTrue(wait_until(lambda: process.poll() is not None, 8), "the server did not end when the waiter left")

    def test_ids_that_differ_only_in_case(self):
        self.start_server()
        self.assertEqual(self.write({"op": "set", "collection": "streams", "doc_id": "Alpha", "data": {"title": "A"}})[0], 200)
        status, answer = self.write({"op": "set", "collection": "streams", "doc_id": "alpha", "data": {"title": "a"}})
        self.assertEqual(status, 409)
        self.assertIn("Alpha", answer["error"])
        status, _ = self.write({"op": "set", "collection": "items", "doc_id": "Beta", "data": {}}, {"op": "set", "collection": "items", "doc_id": "beta", "data": {}})
        self.assertEqual(status, 400)
        self.assertEqual([f.name for f in (self.project / ".claude/board/data/streams").iterdir()], ["Alpha.json"])
        self.assertEqual(self.call("GET", "/api/docs/streams/Alpha")[1]["data"], {"title": "A"})
        self.assertEqual(self.call("GET", "/api/docs/items")[1]["docs"], [])

    def test_failed_batch_is_put_back(self):
        self.start_server()
        self.write({"op": "set", "collection": "streams", "doc_id": "s0", "data": {"title": "before"}})
        talk = self.project / ".claude/board/data/talk"
        talk.chmod(0o555)
        try:
            status, answer = self.write({"op": "update", "collection": "streams", "doc_id": "s0", "data": {"title": "after"}},
                                        {"op": "set", "collection": "streams", "doc_id": "s1", "data": {"title": "new"}},
                                        {"op": "set", "collection": "talk", "doc_id": "t1", "data": {"text": "x"}})
        finally:
            talk.chmod(0o755)
        self.assertEqual(status, 500)
        self.assertIn("not applied", answer["error"])
        stored = json.loads((self.project / ".claude/board/data/streams/s0.json").read_text())
        self.assertEqual((stored["data"]["title"], stored["version"]), ("before", 1))
        self.assertFalse((self.project / ".claude/board/data/streams/s1.json").exists())
        served = self.call("GET", "/api/docs/streams")[1]["docs"]
        self.assertEqual([(d["id"], d["data"]["title"], d["version"]) for d in served], [("s0", "before", 1)])

    def test_restart_keeps_port_and_token(self):
        process = self.start_server()
        before = dict(self.info)
        events, connection = self.open_stream("page")
        process.kill()
        process.wait()
        self.start_server()
        self.assertEqual((self.info["port"], self.info["token"]), (before["port"], before["token"]))
        events, connection = self.open_stream("page")
        self.assertTrue(wait_until(lambda: len(events) >= 7, 5), "a page with the old address and token did not reconnect")
        connection.shutdown(socket.SHUT_RDWR)

    def test_listening_names_the_waiting_sessions(self):
        self.start_server()
        events, connection = self.open_stream("page")
        waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "other"], stdout=subprocess.PIPE, text=True)
        self.processes.append(waiter)
        self.assertTrue(wait_until(lambda: any(name == "listening" and payload.get("sessions") == ["other"] for name, payload in events), 5), str(events[-1:]))
        self.assertEqual([p for n, p in events if n == "listening"][-1]["home"], "home")
        connection.shutdown(socket.SHUT_RDWR)

    def test_ping_carries_the_plugin_version(self):
        self.start_server()
        self.assertEqual(self.call("GET", "/api/ping")[1]["version"], PLUGIN_VERSION)

    def test_second_waiter_under_a_taken_name_refused(self):
        self.start_server()
        first_events, first = self.open_stream("waiter", "home")
        status, answer = self.call("GET", "/events?role=waiter&session=home")
        self.assertEqual(status, 409)
        self.assertIn("already listens", answer["error"])
        other_events, other = self.open_stream("waiter", "other")
        nameless_events, nameless = self.open_stream("waiter", "")
        self.assertEqual(self.call("GET", "/events?role=waiter&session=")[0], 409)
        page_events, page = self.open_stream("page")
        self.assertEqual(self.call("GET", "/api/ping")[1]["sessions"], ["", "home", "other"])

        first.shutdown(socket.SHUT_RDWR)
        self.assertTrue(wait_until(lambda: "home" not in self.call("GET", "/api/ping")[1]["sessions"], 5), "the first waiter still counts")
        again_events, again = self.open_stream("waiter", "home")
        for connection in (other, nameless, page, again):
            connection.shutdown(socket.SHUT_RDWR)

    def test_parking_needs_the_three_fields(self):
        # A card parked before the fields existed, on disk when the server starts.
        streams = self.project / ".claude/board/data/streams"
        streams.mkdir(parents=True)
        (streams / "old.json").write_text(json.dumps({"id": "old", "data": {"title": "Old", "state": "parked"}, "version": 1}))
        self.start_server()
        self.write({"op": "set", "collection": "streams", "doc_id": "s1", "data": {"no": 1, "title": "T", "state": "running"}})
        fields = {"waitingOn": "Eyal's reply", "due": utc_in(3600), "atDue": "ask"}

        status, answer = self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"state": "parked"}})
        self.assertEqual(status, 400)
        self.assertIn("a parked card needs waitingOn", answer["error"])
        status, _ = self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"state": "parked", "waitingOn": "x"}},
                               {"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "s1"}})
        self.assertEqual(status, 400)
        for bad in [{"due": "tomorrow"}, {"due": "2026-12-09"}, {"due": utc_in(-60)}, {"due": "2026-12-09T10:00:00+02:00"}, {"atDue": "wait"}, {"waitingOn": "  "}]:
            status, _ = self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": dict(fields, state="parked", **bad)})
            self.assertEqual(status, 400, bad)
        stored = json.loads((self.project / ".claude/board/data/streams/s1.json").read_text())
        self.assertEqual((stored["data"]["state"], stored["version"]), ("running", 1))
        self.assertFalse((self.project / ".claude/board/data/items/i1.json").exists())

        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": dict(fields, state="parked")})[0], 200)
        self.assertEqual(self.write({"op": "set", "collection": "streams", "doc_id": "s2", "data": dict(fields, title="New", state="parked")})[0], 200)
        # A write without a state passes on a parked card, also on one parked before the fields existed.
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"archived": True, "waitingOn": ""}})[0], 200)
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "old", "data": {"archived": True}})[0], 200)
        self.assertEqual(self.call("GET", "/api/docs/streams/s1")[1]["data"]["state"], "parked")
        # A restore keeps a card as it was saved.
        self.assertEqual(self.restore_write({"op": "set", "collection": "streams", "doc_id": "s3", "data": {"title": "Saved", "state": "parked"}})[0], 200)

    def test_one_server_per_project(self):
        self.start_server()
        second = subprocess.run([sys.executable, str(SERVER), "--project", str(self.project)], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("already runs", second.stderr)


class PageTest(BoardTest):
    """Every data action the page makes, as the stand-in sends it. No browser is involved here."""

    def test_page_is_served_with_the_stand_in(self):
        self.start_server()
        status, body = self.call("GET", "/", token="")
        page = body.decode()
        self.assertEqual(status, 200)
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertIn('window.claude = { use:', page)
        self.assertIn(json.dumps(self.info["token"]), page)
        for gone in ["sendToClaude", "canSendToClaude", 'id="tell"', "tellSoon", "snapNow"]:
            self.assertNotIn(gone, page)
        self.assertIn('id="echoReplies"', page)
        self.assertIn("Claude is listening", page)

    def test_page_data_actions(self):
        self.start_server()
        events, connection = self.open_stream("page")
        self.assertTrue(wait_until(lambda: len([e for e in events if e[0] == "docs"]) >= 7, 5), "no first snapshot of every collection")

        # collection(name).add
        status, answer = self.write({"op": "add", "collection": "items", "data": {"stream": "s1", "status": "answered"}})
        item_id = answer["results"][0]["id"]
        self.assertEqual((status, len(item_id)), (200, 20))
        # onSnapshot: the change arrives on the stream with the whole collection
        self.assertTrue(wait_until(lambda: any(e[0] == "docs" and e[1]["collection"] == "items" and any(d["id"] == item_id for d in e[1]["docs"]) for e in events), 5))
        # doc(path).set, update (nested merge), get
        self.assertEqual(self.write({"op": "set", "collection": "reads", "doc_id": "s1", "data": {"at": "2026-12-07T10:00:00Z"}})[0], 200)
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "T", "meters": {"ctx": 1, "h5": 2}}})
        self.assertEqual(self.write({"op": "update", "collection": "meta", "doc_id": "board", "data": {"meters": {"ctx": 9}, "echoReplies": True}})[0], 200)
        status, doc = self.call("GET", "/api/docs/meta/board")
        self.assertEqual(doc["data"], {"title": "T", "meters": {"ctx": 9, "h5": 2}, "echoReplies": True})
        self.assertEqual(self.call("GET", "/api/docs/meta/nothing")[0], 404)
        self.assertEqual(self.write({"op": "update", "collection": "meta", "doc_id": "nothing", "data": {}})[0], 404)
        # doc(path).delete, also of a document already gone
        self.write({"op": "add", "collection": "pins", "data": {"stream": "s1", "text": "x"}})
        pin_id = self.call("GET", "/api/docs/pins")[1]["docs"][0]["id"]
        self.assertEqual(self.write({"op": "delete", "collection": "pins", "doc_id": pin_id})[0], 200)
        self.assertEqual(self.write({"op": "delete", "collection": "pins", "doc_id": pin_id})[0], 200)
        self.assertEqual(self.call("GET", "/api/docs/pins")[1]["docs"], [])
        # acquire: a second holder waits until the first lease runs out
        lease = {"collection": "meta", "doc_id": "board", "holder": "page-a", "ttl_ms": 500}
        self.assertTrue(self.call("POST", "/api/acquire", lease)[1]["acquired"])
        self.assertFalse(self.call("POST", "/api/acquire", dict(lease, holder="page-b"))[1]["acquired"])
        time.sleep(0.6)
        self.assertTrue(self.call("POST", "/api/acquire", dict(lease, holder="page-b"))[1]["acquired"])
        # a bad collection or id is refused
        self.assertEqual(self.write({"op": "set", "collection": "secrets", "doc_id": "x", "data": {}})[0], 400)
        self.assertEqual(self.write({"op": "set", "collection": "items", "doc_id": "../x", "data": {}})[0], 400)
        connection.shutdown(socket.SHUT_RDWR)


@unittest.skipUnless(NODE, "needs node to run the page's code")
class PageCodeTest(BoardTest):
    NODE_PRELUDE = """
const fs = require("fs");
const [base, standInPath] = process.argv.slice(2);
globalThis.window = globalThis;
const realFetch = fetch;
const sources = {};
globalThis.EventSource = class { constructor() { sources.last = this; } addEventListener(name, handler) { this["on" + name + "Event"] = handler; } };
"""

    def test_page_unseen_compares_times(self):
        self.start_server()
        script = self.NODE_PRELUDE + page_function("logTime") + "\n" + page_function("unseen") + """
const item = { status: "answered", repliedAt: "2026-12-07T10:00:05.300Z", seenAt: "2026-12-07T10:00:05Z" };
console.log(JSON.stringify([unseen(item), unseen(Object.assign({}, item, { seenAt: "2026-12-07T10:00:06Z" }))]));
"""
        self.assertEqual(self.run_node(script), [True, False])

    def test_page_card_number_is_pinned(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"lastNo": 5}})
        script = self.NODE_PRELUDE + """
let raced = false;
globalThis.fetch = async (path, options) => {
  // The session takes number 6 between the page's read of the counter and its write.
  if (!raced && options && options.method === "POST" && path === "/api/write" && options.body.includes("lastNo")) {
    raced = true;
    await realFetch(base + "/api/write", { method: "POST", headers: options.headers, body: JSON.stringify({ writes: [{ op: "update", collection: "meta", doc_id: "board", data: { lastNo: 6 } }] }) });
  }
  return realFetch(base + path, options);
};
eval(fs.readFileSync(standInPath, "utf8"));
(async () => {
  const state = { db: await window.claude.use("db"), streams: [] };
  const hasNumber = (s) => Number.isInteger(s.no);
  const leaseHolder = "page-test";
  eval(""" + json.dumps(page_function("takeNumber")) + """);
  const no = await takeNumber();
  console.log(JSON.stringify({ no, raced }));
})();
"""
        self.assertEqual(self.run_node(script), {"no": 7, "raced": True})

    def test_page_listening_follows_home_and_resets_on_error(self):
        self.start_server()
        script = self.NODE_PRELUDE + """
eval(fs.readFileSync(standInPath, "utf8"));
const seen = [];
window.board.onListening((now) => seen.push(now));
sources.last.onlisteningEvent({ data: JSON.stringify({ sessions: ["home"], home: "home" }) });
sources.last.onerror();
console.log(JSON.stringify(seen.slice(1)));
"""
        self.assertEqual(self.run_node(script), [{"sessions": ["home"], "home": "home"}, {"sessions": [], "home": "home"}])

    # A stand-in document: elements keep their children, strings are text nodes. Enough for the page's text helpers.
    # `shape` turns nodes into JSON: a string for text, [tag, class, text, title] for an element.
    FAKE_DOM = """
class FakeNode {
  constructor(tag) { this.tag = tag; this.className = ""; this.title = ""; this.children = []; }
  append(...nodes) {
    for (const n of nodes) for (const c of n instanceof FakeNode && n.tag === "#fragment" ? n.children : [n]) { if (c instanceof FakeNode) c.parent = this; this.children.push(c); }
  }
  set textContent(text) { this.children = [String(text)]; }
  get textContent() { return textOf(this); }
  addEventListener() {}
  querySelectorAll(selector) {  // ".name" only
    const found = [];
    const walk = (n) => { for (const c of n.children) if (c instanceof FakeNode) { if (c.className.split(" ").includes(selector.slice(1))) found.push(c); walk(c); } };
    walk(this); return found;
  }
  replaceWith(text) { this.parent.children.splice(this.parent.children.indexOf(this), 1, String(text)); }
}
globalThis.document = { createElement: (tag) => new FakeNode(tag), createDocumentFragment: () => new FakeNode("#fragment") };
const textOf = (n) => typeof n === "string" ? n : n.children.map(textOf).join("");
const shape = (n) => n.children.map(c => typeof c === "string" ? c : [c.tag, c.className, textOf(c), c.title]).filter(c => c !== "");
let tzChoice = "UTC", zone = "UTC", zoneFormat = null, zoneLabelFormat = null;
const deviceZone = "UTC";
"""

    def page_helpers(self, html=None):
        names = ["zoneName", "applyZone", "logTime", "showTime", "zoneLabel", "zoneTimes", "selectionText"]
        html = PAGE.read_text() if html is None else html
        el_line = next(line for line in html.splitlines() if line.startswith("const el = "))
        return self.FAKE_DOM + el_line + "\n" + "\n".join(page_function(name, html) for name in names) + "\n"

    def run_page_code(self, script):
        """Runs page code under node with no server. The locale is fixed so zone names read the same everywhere."""
        result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30, env=dict(os.environ, LC_ALL="en_US.UTF-8"))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_page_shows_text_times_in_the_chosen_zone(self):
        script = self.page_helpers() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);  // today is 2026-12-08 in UTC
const run = (choice, text) => { applyZone(choice); return shape(zoneTimes(text)); };
console.log(JSON.stringify([
  run("Asia/Jerusalem", "done at 13:54 UTC today"),
  run("Asia/Jerusalem", "12-07 13:54 UTC"),
  run("Asia/Jerusalem", "2026-12-07 13:54 UTC"),
  run("Asia/Jerusalem", "window 20:00 to 23:00 UTC."),
  run("Asia/Jerusalem", "23:30 UTC"),
  run("America/Los_Angeles", "03:00 UTC"),
  run("America/Los_Angeles", "01-01 03:00 UTC"),
  run("UTC", "12-07 13:54 UTC"),
  run("Asia/Jerusalem", "13:54 and 12-07 13:54 local"),
  run("Asia/Jerusalem", "25:00 UTC, 12:75 UTC, 13-01 10:00 UTC"),
  run("Asia/Jerusalem", "<b>x</b> 13:54 UTC"),
  run("Asia/Jerusalem", "at 2026-12-07T13:54 UTC, v12:00 UTC"),
  run("Asia/Jerusalem", "between 13:00 and 15:00 UTC"),
  run("Asia/Jerusalem", "12-07 20:00 to 12-08 02:00 UTC"),
  run("Asia/Jerusalem", "20:00\u201323:00 UTC"),
  run("Asia/Jerusalem", "at 13:00 local. Then 15:00 UTC"),
  run("Asia/Jerusalem", "12:00 UTC+2"),
]));
"""
        self.assertEqual(self.run_page_code(script), [
            ["done at ", ["span", "ztime", "15:54 GMT+2", "13:54 UTC"], " today"],
            [["span", "ztime", "12-07 15:54 GMT+2", "12-07 13:54 UTC"]],
            [["span", "ztime", "2026-12-07 15:54 GMT+2", "2026-12-07 13:54 UTC"]],
            ["window ", ["span", "ztime", "22:00 to 01:00 GMT+2 (+1 day)", "20:00 to 23:00 UTC"], "."],
            [["span", "ztime", "01:30 GMT+2 (+1 day)", "23:30 UTC"]],
            [["span", "ztime", "19:00 PST (-1 day)", "03:00 UTC"]],
            [["span", "ztime", "12-31 19:00 PST", "01-01 03:00 UTC"]],
            ["12-07 13:54 UTC"],
            ["13:54 and 12-07 13:54 local"],
            ["25:00 UTC, 12:75 UTC, 13-01 10:00 UTC"],
            ["<b>x</b> ", ["span", "ztime", "15:54 GMT+2", "13:54 UTC"]],
            ["at 2026-12-07T13:54 UTC, v12:00 UTC"],
            ["between 13:00 and 15:00 UTC"],
            ["12-07 20:00 to 12-08 02:00 UTC"],
            ["20:00\u201323:00 UTC"],
            ["at 13:00 local. Then ", ["span", "ztime", "17:00 GMT+2", "15:00 UTC"]],
            ["12:00 UTC+2"],
        ])

    def test_page_parked_line_tooltip_and_order(self):
        script = self.page_helpers() + "\n".join(page_function(name) for name in ["parkedNote", "markParked", "streamOrder"]) + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("Asia/Jerusalem");
const card = (id, fields) => Object.assign({ id, title: id, state: "parked", waitingOn: "Eyal's reply", due: "2026-12-09T08:00:00Z", atDue: "ask" }, fields);
const show = (s) => {
  const head = document.createElement("button"), title = document.createElement("span");
  head.append(title); markParked(s, head, title);
  return { line: shape(head).slice(1), tooltip: title.title };
};
const rankOf = () => 2;
const sorted = (cards) => cards.sort(streamOrder).map(s => s.id);
const late = { due: "2026-12-07T22:30:00Z" };
const order = sorted([card("coming", { order: 1 }), card("late", Object.assign({ order: 2 }, late))]);
const archivedOrder = sorted([card("coming", { order: 1 }), card("shelved", Object.assign({ order: 2, archived: true }, late))]);
const mixedOrder = sorted([{ id: "running", state: "running", order: 1 }, card("late", Object.assign({ order: 2 }, late))]);
console.log(JSON.stringify({
  coming: show(card("coming")),
  late: show(card("late", { due: "2026-12-07T22:30:00Z" })),
  markup: show(card("markup", { waitingOn: "<b>x</b>" })),
  bare: show({ id: "bare", state: "parked" }),
  running: show(card("running", { state: "running" })),
  badDue: show(card("bad", { due: "tomorrow" })),
  archived: show(card("shelved", Object.assign({ archived: true }, late))),
  order, archivedOrder, mixedOrder,
}));
"""
        result = self.run_page_code(script)
        coming = "Parked. Waiting on Eyal's reply. Due 2026-12-09 10:00 GMT+2."
        late = "Parked. Waiting on Eyal's reply. Due 2026-12-08 00:30 GMT+2. Overdue."
        markup = "Parked. Waiting on <b>x</b>. Due 2026-12-09 10:00 GMT+2."
        self.assertEqual(result["coming"], {"line": [["span", "stream-line", coming, ""]], "tooltip": coming})
        self.assertEqual(result["late"], {"line": [["span", "stream-line overdue", late, ""]], "tooltip": late})
        self.assertEqual(result["markup"], {"line": [["span", "stream-line", markup, ""]], "tooltip": markup})
        for name in ["bare", "running", "badDue", "archived"]:
            self.assertEqual(result[name], {"line": [], "tooltip": ""}, name)
        self.assertEqual(result["order"], ["late", "coming"])
        self.assertEqual(result["archivedOrder"], ["coming", "shelved"])
        # Within one rank an overdue parked card also goes before a card that is not parked.
        self.assertEqual(result["mixedOrder"], ["late", "running"])

    def test_page_has_no_regex_lookbehind(self):
        """Safari before 16.4 cannot parse a lookbehind, and one in the page's script stops the whole page."""
        self.assertNotIn("(?<", PAGE.read_text())

    def test_page_selection_pin_keeps_the_written_time(self):
        script = self.page_helpers() + """
applyZone("Asia/Jerusalem");
// A selection over a whole line, and one that starts inside a converted time (a partial clone of its span).
const line = document.createElement("div"); line.append(zoneTimes("done 12-07 13:54 UTC today"));
const partial = document.createElement("span"); partial.className = "ztime"; partial.title = "12-07 13:54 UTC"; partial.textContent = ":54 GMT+2";
const tail = document.createDocumentFragment(); tail.append(partial, " today");
const selection = (contents, shown) => ({ getRangeAt: () => ({ cloneContents: () => contents }), toString: () => shown });
const plain = document.createDocumentFragment(); plain.append("no times here");
console.log(JSON.stringify([
  selectionText(selection(line, textOf(line))),
  selectionText(selection(tail, ":54 GMT+2 today")),
  selectionText(selection(plain, "no times here")),
]));
"""
        self.assertEqual(self.run_page_code(script), ["done 12-07 13:54 UTC today", "12-07 13:54 UTC today", "no times here"])

    def test_page_converts_card_text_but_not_notes_or_code(self):
        """The served page and the card as the page reads it: the summary and a paragraph convert, the note and the
        code block are never passed to zoneTimes. No browser is involved."""
        self.start_server()
        written = "12-07 13:54 UTC"
        blocks = [{"t": "p", "v": "p " + written}, {"t": "note", "v": "note " + written}, {"t": "code", "v": "code " + written}]
        self.write({"op": "set", "collection": "streams", "doc_id": "s1", "data": {"title": "Times", "summary": "summary " + written, "blocks": blocks}})
        page = self.call("GET", "/", token="")[1].decode()
        card = self.call("GET", "/api/docs/streams/s1")[1]["data"]
        names = ["richText", "rich", "renderBlocks", "copyButton", "pathAtStart", "trimUrl", "webLink", "pathChip", "blockText", "tableParts"]
        consts = [line for line in page.splitlines() if line.startswith(("const FILE_EXT", "const WORD", "const PATH_START"))]
        script = self.page_helpers(page) + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
const card = """ + json.dumps(card) + """;
applyZone("Asia/Jerusalem");
const passed = [];
const realZoneTimes = zoneTimes;
zoneTimes = (text) => { passed.push(text); return realZoneTimes(text); };
const summary = textOf(zoneTimes(card.summary));
passed.length = 0;
const box = renderBlocks(card.blocks);
console.log(JSON.stringify({ summary, blocks: box.children.map(textOf), passed }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["summary"], "summary 12-07 15:54 GMT+2")
        self.assertEqual(result["blocks"], ["p 12-07 15:54 GMT+2", "note " + written + "Copy", "code " + written + "Copy"])
        self.assertEqual(result["passed"], ["p " + written])


class CliTest(BoardTest):
    def test_waiter_wakes_only_for_its_own_cards(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "echoReplies": True}},
                   {"op": "set", "collection": "streams", "doc_id": "mine", "data": {"no": 1, "title": "Mine"}},
                   {"op": "set", "collection": "streams", "doc_id": "theirs", "data": {"no": 2, "title": "Theirs", "owner": "other"}})
        waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes.append(waiter)
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 1, 5), "the waiter did not connect")

        self.write({"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "theirs", "status": "answered", "reply": "not for home", "repliedAt": "2026-12-07T10:00:00Z"}})
        self.write({"op": "set", "collection": "items", "doc_id": "i2", "data": {"stream": "mine", "status": "answered", "reply": "seen", "repliedAt": "2026-12-07T10:00:00Z", "seenAt": "2026-12-07T10:01:00Z"}})
        time.sleep(1.5)
        self.assertIsNone(waiter.poll(), "the waiter woke for a card it does not own, or for a reply already read")

        self.write({"op": "set", "collection": "items", "doc_id": "i3", "data": {"stream": "mine", "status": "answered", "reply": "go", "repliedAt": "2026-12-07T10:02:00Z"}})
        output, _ = waiter.communicate(timeout=10)
        self.assertEqual(waiter.returncode, 0)
        self.assertIn("echoReplies: on", output)
        self.assertIn('"item": "i3"', output)
        self.assertIn('"version": 1', output)
        self.assertNotIn('"item": "i1"', output)
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 0, 3), "the server still counts the waiter")

    def test_waiter_ends_when_its_session_is_gone(self):
        self.start_server()
        # A shell that is not replaced by the waiter, so the shell is the waiter's parent, as under the session.
        shell = subprocess.Popen(["/bin/sh", "-c", '"$0" "$1" --project "$2" wait --session home & echo $!; wait', sys.executable, str(CLI), str(self.project)], stdout=subprocess.PIPE, text=True)
        self.processes.append(shell)
        waiter_pid = int(shell.stdout.readline())
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 1, 5), "the waiter did not connect")
        os.kill(shell.pid, signal.SIGKILL)
        shell.wait()

        def gone():
            try:
                os.kill(waiter_pid, 0)
                return False
            except ProcessLookupError:
                return True
        self.assertTrue(wait_until(gone, 20, step=0.5), "the waiter outlived the shell that started it")

    def test_older_server_is_restarted(self):
        old = self.start_server(server=self.skill_copy("0.1.0"))
        before = dict(self.info)
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Written before the restart"}})
        result = self.cli("get", "meta", "board")
        self.adopt_server()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Restarted the board server: version 0.1.0 to " + PLUGIN_VERSION + ".", result.stderr)
        self.assertEqual(json.loads(result.stdout)["data"]["title"], "Written before the restart")
        self.assertEqual(old.wait(timeout=5), 0, "the old server did not end through its SIGTERM handler")
        self.assertNotEqual(self.info["pid"], before["pid"])
        self.assertEqual((self.info["port"], self.info["token"]), (before["port"], before["token"]))
        self.assertEqual(self.call("GET", "/api/ping")[1]["version"], PLUGIN_VERSION)

    def test_stop_ends_when_another_command_replaced_the_server(self):
        # Two commands meet an older server at once. The slower one finds the new server on the same address, and
        # the pid it asked to stop is gone.
        self.start_server()
        ended = subprocess.Popen(["true"])
        ended.wait()
        started = time.monotonic()
        board.stop_server(self.project, dict(self.info, pid=ended.pid))
        self.assertLess(time.monotonic() - started, 2)

    def test_newer_server_is_kept(self):
        newer = self.start_server(server=self.skill_copy("99.0.0"))
        result = self.cli("list", "meta")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Restarted", result.stderr)
        self.assertEqual(json.loads((self.project / ".claude/board/server.json").read_text())["pid"], newer.pid)
        self.assertIsNone(newer.poll())
        self.assertEqual(self.call("GET", "/api/ping")[1]["version"], "99.0.0")

    def test_second_waiter_under_a_taken_name_exits_3(self):
        self.start_server()
        first = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes.append(first)
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 1, 5), "the first waiter did not connect")
        started = time.monotonic()
        second = self.cli("wait", "--session", "home", timeout=40)
        elapsed = time.monotonic() - started
        self.assertEqual(second.returncode, 3, second.stderr)
        self.assertIn("A session named home already listens on this board. Start this session under its own name: work on the board as <name>.", second.stdout)
        self.assertTrue(15 <= elapsed < 20, "the second waiter took " + str(elapsed) + " s")
        self.assertIsNone(first.poll(), "the first waiter ended")
        self.assertEqual(self.call("GET", "/api/ping")[1]["sessions"], ["home"])

    def test_waiter_follows_a_restart(self):
        # The waiter runs the older copy's board.py, as one started before a plugin update does. It reconnects to the
        # newer server and leaves it running.
        older_server = self.skill_copy("0.1.0")
        self.start_server(server=older_server)
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                   {"op": "set", "collection": "streams", "doc_id": "mine", "data": {"no": 1, "title": "Mine"}})
        waiter = subprocess.Popen([sys.executable, str(older_server.with_name("board.py")), "--project", str(self.project), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes.append(waiter)
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 1, 5), "the waiter did not connect")
        result = self.cli("list", "meta")
        self.adopt_server()
        self.assertIn("Restarted the board server", result.stderr)
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 1, 10), "the waiter did not reconnect to the new server")
        self.assertEqual(self.call("GET", "/api/ping")[1]["version"], PLUGIN_VERSION)
        self.write({"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "mine", "status": "answered", "reply": "go", "repliedAt": "2026-12-07T10:00:00Z"}})
        output, _ = waiter.communicate(timeout=10)
        self.assertEqual(waiter.returncode, 0)
        self.assertIn('"item": "i1"', output)

    def start_waiter(self):
        waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes.append(waiter)
        return waiter

    def test_waiter_wakes_by_itself_when_a_parked_card_falls_due(self):
        self.start_server()
        past = utc_in(-60)
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                   {"op": "set", "collection": "streams", "doc_id": "theirs", "data": parked("Theirs", past, no=2, owner="other")},
                   {"op": "set", "collection": "streams", "doc_id": "gone", "data": parked("Archived", past, no=3, archived=True)},
                   {"op": "set", "collection": "streams", "doc_id": "busy", "data": {"no": 4, "title": "Running", "state": "running", "due": past}},
                   {"op": "set", "collection": "streams", "doc_id": "mine", "data": parked("Mine", utc_in(2), no=1)})
        written = time.monotonic()
        waiter = self.start_waiter()
        output, _ = waiter.communicate(timeout=15)
        elapsed = time.monotonic() - written
        self.assertEqual(waiter.returncode, 0)
        self.assertTrue(1.5 <= elapsed < 4, "the waiter ended after " + str(elapsed) + " s")
        lines = output.splitlines()
        self.assertEqual(lines[0], "1 parked card is due. echoReplies: off.")
        self.assertEqual(len(lines), 2, output)
        due = json.loads(lines[1])
        self.assertEqual((due["card"], due["stream"], due["waitingOn"], due["atDue"], due["version"]), ("W1 Mine", "mine", "a run", "check", 1))
        self.assertIn("due", due)

    def test_waiter_ends_at_once_for_an_overdue_card(self):
        self.start_server()
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                           {"op": "set", "collection": "streams", "doc_id": "late", "data": parked("Late", utc_in(-60), no=1)})
        started = time.monotonic()
        output, _ = self.start_waiter().communicate(timeout=15)
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn('"stream": "late"', output)

    def test_waiter_skips_a_handled_card_and_follows_a_moved_due(self):
        self.start_server()
        handled_due = utc_in(-60)
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                           {"op": "set", "collection": "streams", "doc_id": "handled", "data": parked("Handled", handled_due, no=1, dueHandled=handled_due)},
                           {"op": "set", "collection": "streams", "doc_id": "later", "data": parked("Later", utc_in(60), no=2)})
        waiter = self.start_waiter()
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 1, 5), "the waiter did not connect")
        time.sleep(1.5)
        self.assertIsNone(waiter.poll(), "the waiter ended for a card whose dueHandled is its due")

        self.write({"op": "update", "collection": "streams", "doc_id": "later", "data": {"due": utc_in(1.5)}})
        moved = time.monotonic()
        output, _ = waiter.communicate(timeout=15)
        self.assertTrue(1 <= time.monotonic() - moved < 4, "the waiter did not follow the earlier due")
        self.assertIn('"stream": "later"', output)
        self.assertNotIn('"stream": "handled"', output)

    def test_waiter_prints_replies_and_due_cards_together(self):
        self.start_server()
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "echoReplies": True}},
                           {"op": "set", "collection": "streams", "doc_id": "late", "data": parked("Late", utc_in(-60), no=1)},
                           {"op": "set", "collection": "streams", "doc_id": "talk", "data": {"no": 2, "title": "Talk", "state": "you"}},
                           {"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "talk", "status": "answered", "reply": "go", "repliedAt": "2026-12-07T10:00:00Z"}})
        lines = self.start_waiter().communicate(timeout=15)[0].splitlines()
        self.assertEqual(lines[0], "1 reply waits. 1 parked card is due. echoReplies: on.")
        self.assertEqual([json.loads(line).get("item", json.loads(line)["stream"]) for line in lines[1:]], ["i1", "late"])

    def test_status_and_check_for_parked_cards(self):
        # A card parked before the fields existed, and an archived one: the server would refuse to park them now.
        streams = self.project / ".claude/board/data/streams"
        streams.mkdir(parents=True)
        for doc_id, data in [("bare", {"no": 3, "title": "Bare", "state": "parked"}), ("old", {"no": 5, "title": "Old", "state": "parked", "archived": True})]:
            (streams / (doc_id + ".json")).write_text(json.dumps({"id": doc_id, "data": data, "version": 1}))
        self.start_server()
        coming, past = "2099-01-01T08:00:00Z", "2026-01-01T08:00:00Z"
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 5}},
                           {"op": "set", "collection": "streams", "doc_id": "coming", "data": parked("Coming", coming, no=1)},
                           {"op": "set", "collection": "streams", "doc_id": "late", "data": parked("Late", past, no=2, waitingOn="Eyal's reply", atDue="ask")},
                           {"op": "set", "collection": "streams", "doc_id": "handled", "data": parked("Handled", past, no=4, dueHandled=past)})

        status = self.cli("status").stdout
        self.assertIn("W1 Coming: parked, 0 open, 0 answered, waiting on a run, due " + coming + "\n", status)
        self.assertIn("W2 Late: parked, 0 open, 0 answered, waiting on Eyal's reply, due " + past + ", OVERDUE\n", status)
        self.assertIn("W4 Handled: parked, 0 open, 0 answered, waiting on a run, due " + past + "\n", status)
        self.assertIn("W3 Bare: parked, 0 open, 0 answered\n", status)

        findings = self.cli("check").stdout.splitlines()[:-1]
        self.assertEqual(findings, ["W3 Bare is parked without waitingOn, due (ISO UTC) and atDue (check or ask).",
                                    "W4 Handled was woken for its due time " + past + " but is still parked with it. Give it a new state or a new due.",
                                    "W2 Late is overdue since " + past + ", waiting on Eyal's reply (atDue ask). Handle it first."])

    def test_restore_keeps_cards_parked_before_the_fields(self):
        snapshot = self.project / "snap.json"
        snapshot.write_text(json.dumps({"collections": {
            "meta": [{"id": "board", "data": {"title": "Test", "lastNo": 2}}],
            "streams": [{"id": "legacy", "data": {"no": 1, "title": "Legacy", "state": "parked"}},
                        {"id": "shelved", "data": {"no": 2, "title": "Shelved", "state": "parked", "archived": True}}],
            "items": []}}))
        restored = self.cli("restore", str(snapshot))
        self.adopt_server()
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertIn("streams: 2 documents, snapshot 2", restored.stdout)
        findings = self.cli("check").stdout.splitlines()[:-1]
        self.assertEqual(findings, ["W1 Legacy is parked without waitingOn, due (ISO UTC) and atDue (check or ask)."])

    def test_new_card_status_check_snapshot(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 4}},
                   {"op": "set", "collection": "streams", "doc_id": "old", "data": {"no": 6, "title": "Old", "state": "you", "updatedAt": "2026-01-01T00:00:00Z"}},
                   {"op": "set", "collection": "streams", "doc_id": "bare", "data": {"title": "No number"}})
        result = self.cli("new-card", "fresh", "Fresh card")
        self.assertEqual(json.loads(result.stdout), {"id": "fresh", "no": 7})
        self.assertEqual(json.loads(self.cli("get", "meta", "board").stdout)["data"]["lastNo"], 7)

        status = self.cli("status").stdout
        self.assertIn("W6 Old: you, 0 open, 0 answered, stale since 2026-01-01T00:00:00Z", status)
        self.assertIn("Cards without a number: bare", status)
        self.assertLessEqual(len(status.splitlines()), 40)

        check = self.cli("check").stdout
        self.assertIn("Card bare has no number.", check)
        self.assertIn("W6 Old waits on the person but has no open item.", check)

        self.assertEqual(self.cli("snapshot").returncode, 0)
        self.assertIn("Fresh card", (self.project / ".claude/board/open.md").read_text())

    def test_unseen_compares_times_not_text(self):
        item = {"status": "answered", "repliedAt": "2026-12-07T10:00:05.300Z", "seenAt": "2026-12-07T10:00:05Z"}
        self.assertTrue(board.unseen(item))
        self.assertFalse(board.unseen(dict(item, seenAt="2026-12-07T10:00:06Z")))

    def test_query_matches_a_number_like_string(self):
        self.start_server()
        self.write({"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "1207"}},
                   {"op": "set", "collection": "items", "doc_id": "i2", "data": {"order": 3}})
        self.assertIn('"i1"', self.cli("query", "items", "stream=1207").stdout)
        self.assertIn('"i2"', self.cli("query", "items", "order=3").stdout)

    def test_status_with_a_text_card_number(self):
        self.start_server()
        self.write({"op": "set", "collection": "streams", "doc_id": "a", "data": {"no": "3", "title": "Text number"}},
                   {"op": "set", "collection": "streams", "doc_id": "b", "data": {"title": "No number"}})
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Cards without a number: a, b", result.stdout)

    def test_snapshot_writes_json_that_restores(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                   {"op": "set", "collection": "streams", "doc_id": "s1", "data": {"no": 1, "title": "S"}},
                   {"op": "set", "collection": "talk", "doc_id": "t1", "data": {"stream": "s1", "text": "hi"}})
        self.assertEqual(self.cli("snapshot").returncode, 0)
        saved = self.project / ".claude/board/snapshot.json"
        self.assertTrue(saved.exists())
        other = Path(tempfile.mkdtemp(prefix="board-test-"))
        restored = subprocess.run([sys.executable, str(CLI), "--project", str(other), "restore", str(saved)], capture_output=True, text=True, timeout=30)
        self.assertIn("streams: 1 documents, snapshot 1", restored.stdout)
        self.assertIn("talk: 1 documents, snapshot 1", restored.stdout)
        subprocess.run(["pkill", "-f", "board_server.py --project " + str(other)])

    def test_restore_refuses_a_board_in_use(self):
        self.start_server()
        snapshot = self.project / "snap.json"
        snapshot.write_text(json.dumps({"collections": {"streams": [{"id": "s1", "data": {"title": "S"}}], "items": []}}))
        self.assertEqual(self.cli("restore", str(snapshot)).returncode, 0)
        again = self.cli("restore", str(snapshot))
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("not empty", again.stderr)

    @unittest.skipUnless(os.environ.get("BOARD_SNAPSHOT"), "set BOARD_SNAPSHOT to a copy of a real snapshot.json")
    def test_restore_real_snapshot(self):
        self.start_server()
        snapshot = json.loads(Path(os.environ["BOARD_SNAPSHOT"]).read_text())
        result = self.cli("restore", os.environ["BOARD_SNAPSHOT"], timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in COLLECTIONS:
            expected = len(snapshot["collections"].get(name, []))
            served = len(self.call("GET", "/api/docs/" + name)[1]["docs"])
            on_disk = len(list((self.project / ".claude/board/data" / name).glob("*.json")))
            self.assertEqual((served, on_disk), (expected, expected), name)
        print("\n" + result.stdout, end="")


if __name__ == "__main__":
    unittest.main()
