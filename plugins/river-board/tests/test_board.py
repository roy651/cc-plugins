"""Tests for the board's local server and board.py. Standard library only.

Run from the plugin folder:
  python3 -m unittest discover -s tests

Each test makes its own project folder under the system temp folder (TMPDIR) and starts its own server.
Set BOARD_SNAPSHOT to a copy of a real snapshot.json to also restore it and compare the counts.
"""

import contextlib
import http.client
import io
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
from unittest import mock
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
import board_meters  # noqa: E402
import board_server  # noqa: E402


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
        # Every server a test starts, and every board.py it runs, lists boards here, never under ~/.claude/river-board.
        self.board_home = Path(tempfile.mkdtemp(prefix="board-registry-"))
        environment = mock.patch.dict(os.environ, {"RIVER_BOARD_HOME": str(self.board_home)})
        environment.start()
        self.addCleanup(environment.stop)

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

    def test_writing_blocks_stamps_blocks_at(self):
        self.start_server()
        before = utc_in(-1)
        self.write({"op": "set", "collection": "streams", "doc_id": "s1", "data": {"title": "T", "blocks": [{"t": "p", "v": "a"}]}})
        stamped = self.call("GET", "/api/docs/streams/s1")[1]["data"]["blocksAt"]
        self.assertTrue(before < stamped <= utc_in(1), stamped)
        self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"title": "T2", "next": "x"}})
        self.assertEqual(self.call("GET", "/api/docs/streams/s1")[1]["data"]["blocksAt"], stamped)
        time.sleep(0.01)
        self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"blocks": []}})
        self.assertGreater(self.call("GET", "/api/docs/streams/s1")[1]["data"]["blocksAt"], stamped)
        self.write({"op": "set", "collection": "streams", "doc_id": "s2", "data": {"title": "No blocks"}})
        self.assertNotIn("blocksAt", self.call("GET", "/api/docs/streams/s2")[1]["data"])
        self.restore_write({"op": "set", "collection": "streams", "doc_id": "s3", "data": {"title": "Saved", "blocks": [], "blocksAt": "2026-01-01T00:00:00Z"}},
                           {"op": "set", "collection": "streams", "doc_id": "s4", "data": {"title": "Saved bare", "blocks": []}})
        self.assertEqual(self.call("GET", "/api/docs/streams/s3")[1]["data"]["blocksAt"], "2026-01-01T00:00:00Z")
        self.assertNotIn("blocksAt", self.call("GET", "/api/docs/streams/s4")[1]["data"])

    def test_leaving_parking_stamps_unparked_at(self):
        self.start_server()
        streams = lambda doc_id: self.call("GET", "/api/docs/streams/" + doc_id)[1]["data"]
        self.write({"op": "set", "collection": "streams", "doc_id": "s1", "data": parked("T", utc_in(3600))},
                   {"op": "set", "collection": "streams", "doc_id": "s2", "data": parked("T2", utc_in(3600))})
        self.assertNotIn("unparkedAt", streams("s1"))
        # (b) Parked to parked with a new due, and a write without a state: no stamp.
        self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"state": "parked", "due": utc_in(7200)}})
        self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"title": "Renamed"}})
        self.assertNotIn("unparkedAt", streams("s1"))
        # (a) Parked to running stamps it.
        before = utc_in(-1)
        self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"state": "running"}})
        stamped = streams("s1")["unparkedAt"]
        self.assertTrue(before < stamped <= utc_in(1), stamped)
        self.assertRegex(stamped, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        # Running to running keeps the stamp as it was.
        self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": {"state": "running", "next": "x"}})
        self.assertEqual(streams("s1")["unparkedAt"], stamped)
        # (e) A restore does not stamp, also over a parked card, and keeps a snapshot's stamp.
        self.restore_write({"op": "set", "collection": "streams", "doc_id": "s2", "data": {"title": "T2", "state": "running"}},
                           {"op": "set", "collection": "streams", "doc_id": "s3", "data": {"title": "Saved", "state": "idle", "unparkedAt": "2026-01-01T00:00:00Z"}})
        self.assertNotIn("unparkedAt", streams("s2"))
        self.assertEqual(streams("s3")["unparkedAt"], "2026-01-01T00:00:00Z")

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
        self.assertIn("No session is listening. Replies are read at Claude's next turn.", page)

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

    def test_page_mirror_box_writes_wanted_only(self):
        self.start_server()
        session_fields = {"state": "published", "url": "https://claude.ai/artifact/abc", "slug": "abc", "version": "v1", "hash": "h", "handledWanted": True}
        script = self.NODE_PRELUDE + """
const bodies = [];
globalThis.fetch = (path, options) => { if (options && options.method === "POST") bodies.push(JSON.parse(options.body)); return realFetch(base + path, options); };
eval(fs.readFileSync(standInPath, "utf8"));
(async () => {
  const state = { db: await window.claude.use("db") };
  eval(""" + json.dumps(page_function("setMirrorWanted")) + """);
  await setMirrorWanted(true);
  const first = await (await realFetch(base + "/api/docs/meta/mirror", { headers: { "X-Board-Token": process.argv[4] } })).json();
  await realFetch(base + "/api/write", { method: "POST", headers: { "Content-Type": "application/json", "X-Board-Token": process.argv[4] },
    body: JSON.stringify({ writes: [{ op: "update", collection: "meta", doc_id: "mirror", data: JSON.parse(process.argv[5]) }] }) });
  await setMirrorWanted(false);
  const second = await (await realFetch(base + "/api/docs/meta/mirror", { headers: { "X-Board-Token": process.argv[4] } })).json();
  console.log(JSON.stringify({ written: bodies.map(b => b.writes.map(w => [w.op, Object.keys(w.data).sort()])), first: first.data, second: second.data }));
})();
"""
        result = self.run_node(script, self.info["token"], json.dumps(session_fields))
        # Each of the page's writes holds wanted and wantedAt and nothing else: a set first, then an update.
        self.assertEqual(result["written"], [[["set", ["wanted", "wantedAt"]]], [["update", ["wanted", "wantedAt"]]]])
        self.assertEqual(sorted(result["first"]), ["wanted", "wantedAt"])
        self.assertIs(result["first"]["wanted"], True)
        # The update keeps what the session wrote.
        self.assertEqual(result["second"], dict(session_fields, wanted=False, wantedAt=result["second"]["wantedAt"]))
        self.assertNotEqual(result["second"]["wantedAt"], result["first"]["wantedAt"])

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
        script = self.order_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("Asia/Jerusalem");
const card = (id, fields) => Object.assign({ id, title: id, state: "parked", waitingOn: "Eyal's reply", due: "2026-12-09T08:00:00Z", atDue: "ask" }, fields);
const show = (s) => {
  const head = document.createElement("button"), title = document.createElement("span");
  head.append(title); markParked(s, head, title);
  return { line: shape(head).slice(1), tooltip: title.title };
};
const sorted = (cards, order = streamOrder) => cards.sort(order).map(s => s.id);
const late = { due: "2026-12-07T22:30:00Z" };
const order = sorted([card("coming", { order: 1 }), card("late", Object.assign({ order: 2 }, late))]);
const archivedOrder = sorted([card("shelved", Object.assign({ order: 2, archived: true }, late)), card("coming", { order: 1, archived: true })], archiveOrder);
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
        # The archive keeps the session's order, whatever the due times.
        self.assertEqual(result["archivedOrder"], ["coming", "shelved"])
        # A running card goes before a parked one, overdue or not.
        self.assertEqual(result["mixedOrder"], ["running", "late"])

    def order_script(self):
        """The page's card order with the stand-in document and an empty board state the test fills in."""
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const STATE_ORDER")]
        names = ["parkedNote", "markParked", "facts", "rankOf", "streamOrder", "archiveOrder", "scrollShift", "chooseAnchor"]
        return self.page_helpers() + "let heldRead = null;\nconst state = { items: [], reads: [], streams: [] };\nconst editing = new Set();\n" + "\n".join(consts) + "\n" + "\n".join(page_function(name) for name in names) + "\n"

    def test_page_orders_cards_by_state(self):
        script = self.order_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
const card = (id, state, fields) => Object.assign({ id, title: id, state }, fields);
const parkedCard = (id, fields) => card(id, "parked", Object.assign({ waitingOn: "a run", atDue: "check" }, fields));
const news = { updatedAt: "2026-12-08T11:00:00Z" };
const cards = [
  card("done", "done", { order: 1 }),
  parkedCard("noDue", { order: 1 }),
  parkedCard("mid", { order: 2, due: "2026-12-08T10:00:00Z" }),
  parkedCard("lateNew", Object.assign({ order: 3, due: "2026-12-09T12:00:00Z" }, news)),
  parkedCard("soon", { order: 4, due: "2026-12-08T09:00:00Z" }),
  card("idle2New", "idle", Object.assign({ order: 2 }, news)),
  card("idle1", "idle", { order: 1 }),
  card("blocked", "blocked", { order: 1 }),
  card("run3", "running", { order: 3 }),
  card("run2Asks", "running", { order: 2 }),
  card("run1", "running", { order: 1 }),
  card("you2", "you", { order: 2 }),
  card("you1Asks", "you", { order: 3 }),
  card("you3", "you", { order: 1 }),
];
// One card per group with an open item: the old rule puts it first by rank, against the session's order.
state.items = [{ id: "i1", stream: "you1Asks", status: "open" }, { id: "i2", stream: "run2Asks", status: "open" }];
const oldRule = (a, b) => rankOf(a) - rankOf(b) || (a.order || 0) - (b.order || 0);
const ids = (list) => list.map(s => s.id);
const inState = (name, order) => ids(cards.filter(s => s.state === name).sort(order));
console.log(JSON.stringify({
  order: ids(cards.slice().sort(streamOrder)),
  you: [inState("you", streamOrder), inState("you", oldRule)],
  running: [inState("running", streamOrder), inState("running", oldRule)],
  shift: [scrollShift(120, 340), scrollShift(120, -80), scrollShift(120, null), scrollShift(120, undefined)],
  anchor: [
    chooseAnchor("B", "A", [{ id: "A", open: true }, { id: "B", open: false }]),
    chooseAnchor("", "B", [{ id: "A", open: true }, { id: "B", open: false }]),
    chooseAnchor("", "", [{ id: "x", open: false }, { id: "y", open: true }]),
    chooseAnchor("", "", [{ id: "x", open: false }]),
    chooseAnchor("", "", []),
  ],
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["order"], ["you1Asks", "you3", "you2", "run2Asks", "run1", "run3", "blocked", "idle2New", "idle1",
                                           "lateNew", "soon", "mid", "noDue", "done"])
        self.assertEqual(result["you"], [["you1Asks", "you3", "you2"]] * 2)
        self.assertEqual(result["running"], [["run2Asks", "run1", "run3"]] * 2)
        # The scroll that puts the card being read back where it was, and none when the card is gone.
        self.assertEqual(result["shift"], [220, -200, 0, 0])
        # The focused card first, then the clicked one (B opened right after "Mark read" in A), then the first open
        # card shown, then the first card shown.
        self.assertEqual(result["anchor"], ["B", "B", "y", "x", None])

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
        names = ["richText", "rich", "renderBlocks", "codeBox", "copyButton", "pathAtStart", "trimUrl", "webLink", "pathChip", "blockText", "tableParts"]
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

    # `tree` turns nodes into JSON: a string for text, [tag.class#value, children...] for an element.
    TREE = """
const tree = (n) => typeof n === "string" ? n : [n.tag + (n.className ? "." + n.className.replace(/ /g, ".") : "") + (n.value ? "#" + n.value : "")].concat(n.children.map(tree).filter(c => c !== ""));
const rendered = (frag) => frag.children.map(tree).filter(c => c !== "");
"""

    def structure_script(self, page=None):
        """The page's text helpers and its structured-text renderer, with the stand-in document."""
        page = PAGE.read_text() if page is None else page
        names = ["richText", "rich", "structured", "inlineCode", "codeBox", "copyButton", "pathAtStart", "trimUrl", "webLink",
                 "pathChip", "freshLine", "replyText", "splitChoice", "said", "firstSentence", "endsSentence"]
        consts = [line for line in page.splitlines() if line.startswith(("const FILE_EXT", "const WORD", "const PATH_START", "const LOG_LINE_MAX"))]
        return self.page_helpers(page) + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + self.TREE

    def test_page_structures_text(self):
        script = self.structure_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("Asia/Jerusalem");
const copied = [];
const realCopy = copyButton;
copyButton = (text) => { copied.push(text); return realCopy(text); };
const run = (text) => rendered(structured(text));
const oneLine = "see https://x.io/a and /tmp/a.py at 13:54 UTC";
console.log(JSON.stringify({
  paragraphs: run("first line\\nsecond line\\n\\nnext paragraph"),
  bullets: run("Steps:\\n- one\\n* two"),
  numbered: run("3. three\\n4) four"),
  continued: run("- one\\n  more of one\\n- two"),
  inline: run("run `13:54 UTC /tmp/x.py` now\\nnext"),
  fenced: run("Run:\\n```sh\\necho 12-07 13:54 UTC <b>\\n```\\nafter"),
  unclosed: run("x\\n```\\nline a\\n\\nline b"),
  markup: run("<img onerror=x>\\nsecond"),
  oneLine: [run(oneLine), rendered(richText(oneLine, true, true))],
  converts: run("at 13:54 UTC, `13:54 UTC`\\nnext"),
  spacedFence: run("Run:\\n``` bash\\nls -la\\n```\\nThen check the result."),
  longerCloser: run("```\\ncode\\n````\\nafter"),
  endsOnFence: run("Look:\\n```bash"),
  fenceInItem: run("1. run\\n   ```\\n   cmd\\n   ```"),
  oneLiners: ["- no", "12. December was slow", "1. yes 2. no", "* starred"].map(text => [run(text), rendered(richText(text, true, true))]),
  lonely: [run("Notes:\\n12. December was slow\\nThen better."), run("Before\\n- x\\nAfter")],
  backtickUrl: [run("see\\nhttps://x.io/`a`/b"), rendered(richText("https://x.io/`a`/b", true, true))],
  copied,
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["paragraphs"], [["p", "first line", ["br"], "second line"], ["p", "next paragraph"]])
        self.assertEqual(result["bullets"], [["p", "Steps:"], ["ul", ["li", "one"], ["li", "two"]]])
        self.assertEqual(result["numbered"], [["ol", ["li#3", "three"], ["li#4", "four"]]])
        self.assertEqual(result["continued"], [["ul", ["li", "one", ["br"], "more of one"], ["li", "two"]]])
        self.assertEqual(result["inline"], [["p", "run ", ["code.inline", "13:54 UTC /tmp/x.py"], " now", ["br"], "next"]])
        self.assertEqual(result["fenced"], [["p", "Run:"], ["div.codebox", ["pre", "echo 12-07 13:54 UTC <b>"], ["button.small.copy", "Copy"]], ["p", "after"]])
        self.assertEqual(result["unclosed"], [["p", "x"], ["div.codebox", ["pre", "line a\n\nline b"], ["button.small.copy", "Copy"]]])
        self.assertEqual(result["markup"], [["p", "<img onerror=x>", ["br"], "second"]])
        self.assertEqual(result["oneLine"][0], result["oneLine"][1])
        self.assertIn(["span.pathchip", ["code", "/tmp/a.py"], ["button", "Copy path"]], result["oneLine"][0])
        self.assertEqual(result["converts"], [["p", "at ", ["span.ztime", "15:54 GMT+2"], ", ", ["code.inline", "13:54 UTC"], ["br"], "next"]])
        box = lambda code: ["div.codebox", ["pre", code], ["button.small.copy", "Copy"]]
        self.assertEqual(result["spacedFence"], [["p", "Run:"], box("ls -la"), ["p", "Then check the result."]])
        self.assertEqual(result["longerCloser"], [box("code"), ["p", "after"]])
        self.assertEqual(result["endsOnFence"], [["p", "Look:", ["br"], "```bash"]])
        self.assertEqual(result["fenceInItem"], [["ol", ["li#1", "run", box("cmd")]]])
        for rendered_text, old_path in result["oneLiners"]:
            self.assertEqual(rendered_text, old_path)
        self.assertEqual(result["oneLiners"][0][0], ["- no"])
        self.assertEqual(result["lonely"], [[["p", "Notes:", ["br"], "12. December was slow", ["br"], "Then better."]],
                                            [["p", "Before", ["br"], "- x", ["br"], "After"]]])
        # No inline code in the address. The link itself still ends at the backtick, as richText always cut it.
        self.assertEqual(result["backtickUrl"][0], [["p", "see", ["br"]] + result["backtickUrl"][1]])
        self.assertNotIn("code.inline", json.dumps(result["backtickUrl"]))
        self.assertEqual(result["copied"], ["echo 12-07 13:54 UTC <b>", "line a\n\nline b", "ls -la", "code", "cmd"])

    def test_page_new_since_replies_and_log_rows(self):
        script = self.structure_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("Asia/Jerusalem");
const raw = "Done:\\n1. ran `board.py check`\\n2. wrote the card";
const item = { options: ["1. Go with the plan", "2. Wait"] };
const oneLine = "one line at 13:54 UTC";
const talkSide = splitChoice("1. Go with the plan\\n- first\\n- second", item);
console.log(JSON.stringify({
  threeLines: tree(freshLine({ at: "2026-12-08T10:00:00Z", text: raw })),
  oneLine: [tree(freshLine({ at: "2026-12-08T10:00:00Z", text: oneLine })).slice(3), rendered(structured(oneLine))],
  choiceOnly: tree(said("You", "", null, "1. Go with the plan")),
  choiceAndReply: tree(replyText(talkSide.choice, talkSide.reply)),
  notAChoice: splitChoice("1. my own words\\nmore", item),
  log: ["- first item. More", "1. run `board.py check` now.\\nmore", "```\\nls -la\\n```", "plain. text"].map(firstSentence),
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["threeLines"], ["li", ["time", "12:00 GMT+2"], ["div", ["p", "Done:"], ["ol", ["li#1", "ran ", ["code.inline", "board.py check"]], ["li#2", "wrote the card"]]]])
        # One line: a space after the time, then the same nodes the transcript gives.
        self.assertEqual(result["oneLine"], [["one line at ", ["span.ztime", "15:54 GMT+2"]]] * 2)
        self.assertEqual(result["choiceOnly"], ["div.said", ["div.who", "You"], ["div.txt", "1. Go with the plan"]])
        self.assertEqual(result["choiceAndReply"], ["div.txt", "1. Go with the plan", "\n", ["ul", ["li", "first"], ["li", "second"]]])
        self.assertEqual(result["notAChoice"], {"choice": "", "reply": "1. my own words\nmore"})
        self.assertEqual(result["log"], ["first item.", "run board.py check now.", "ls -la", "plain."])

    def test_page_renders_structured_text_from_the_board(self):
        """The served page and a talk line and an item answer as the server stores them, through the real renderer."""
        self.start_server()
        text = "I ran the check.\n\n1. `board.py check` reported 2 cards\n2. both fixed\n\nTo run it again:\n```\npython3 board.py check\n```"
        self.write({"op": "set", "collection": "talk", "doc_id": "t1", "data": {"stream": "s1", "who": "claude", "kind": "update", "text": text, "at": "2026-12-08T10:00:00Z"}},
                   {"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "s1", "status": "closed", "answer": text}})
        page = self.call("GET", "/", token="")[1].decode()
        talk = self.call("GET", "/api/docs/talk/t1")[1]["data"]
        item = self.call("GET", "/api/docs/items/i1")[1]["data"]
        script = self.structure_script(page) + """
applyZone("UTC");
console.log(JSON.stringify([rendered(structured(""" + json.dumps(talk["text"]) + """)), rendered(structured(""" + json.dumps(item["answer"]) + """))]));
"""
        talk_tree, answer_tree = self.run_page_code(script)
        print("\nstructure of the stored talk text: " + json.dumps(talk_tree))
        expected = [["p", "I ran the check."],
                    ["ol", ["li#1", ["code.inline", "board.py check"], " reported 2 cards"], ["li#2", "both fixed"]],
                    ["p", "To run it again:"],
                    ["div.codebox", ["pre", "python3 board.py check"], ["button.small.copy", "Copy"]]]
        self.assertEqual(talk_tree, expected)
        self.assertEqual(answer_tree, expected)

    def meters_script(self):
        """The page's meters, compact button and sticky choice, with the stand-in document grown by what they use:
        elements found by id, classes, and click handlers a test can call."""
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith(("const METERS", "const COMPACT_", "const NOBODY_LISTENS", "let meters", "let setupCommand", "let compactRefused"))]
        names = ["shellQuote", "setupLine", "ago", "ageOf", "isStale", "counter", "compactLapsed", "compactView", "compactButton", "drawMeters", "waits",
                 "storedSticky", "saveSticky", "centredScroll", "headerShift"]
        return self.page_helpers(page) + """
const nodes = {};
document.getElementById = (id) => nodes[id] || (nodes[id] = new FakeNode("div"));
FakeNode.prototype.replaceChildren = function (...n) { this.children = []; this.append(...n); };
FakeNode.prototype.addEventListener = function (name, handler) { (this.handlers = this.handlers || {})[name] = handler; };
const state = { meta: [] };
let listening = { sessions: [], home: "home" };
const stored = {};
globalThis.localStorage = { getItem: (k) => k in stored ? stored[k] : null, setItem: (k, v) => { stored[k] = String(v); } };
""" + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + "\n"

    def test_page_meters_and_meters_off(self):
        script = self.meters_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
const draw = (m) => { meters = m; drawMeters(); const box = nodes.meters; return { shown: box.children.map(c => [c.tag, c.className, textOf(c), c.title]), hint: [nodes.metersHint.hidden, nodes.metersHint.textContent] }; };
const before = draw(null);
const fresh = draw({ ctx: 45, h5: 85, h5reset: "2026-12-08T14:00:00Z", d7: 30, at: "2026-12-08T11:58:00Z", ctxAt: "2026-12-08T11:50:00Z", ctxSession: "home" });
const oldQuotas = draw({ ctx: 10, h5: null, d7: 96, at: "2026-12-08T11:00:00Z", ctxAt: "2026-12-08T11:55:00Z", ctxSession: "newest" });
const oldContext = draw({ ctx: 75, h5: 5, d7: 6, at: "2026-12-08T11:58:00Z", ctxAt: "2026-12-08T11:20:00Z", ctxSession: "home" });
const noContext = draw({ ctx: null, h5: 5, d7: 6, at: "2026-12-08T11:58:00Z", ctxAt: "2026-12-08T11:58:00Z" });
setupCommand = "python3 " + shellQuote("/p/skills/board/board.py") + " meters-setup";
const off = draw({});
console.log(JSON.stringify({ before, fresh, oldQuotas, oldContext, noContext, off, quoted: shellQuote("/Users/a b/it's/board.py") }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["before"], {"shown": [], "hint": [True, "Run once: python3 <the plugin's skills/board/board.py> meters-setup"]})
        # No age text in the row: the age is only in each meter's tooltip.
        self.assertEqual([c[:2] for c in result["fresh"]["shown"]], [["span", "compact"], ["span", "meter ctx"], ["span", "meter h5 high"], ["span", "meter d7"]])
        self.assertEqual(result["fresh"]["shown"][1][3], "Context window: 45% used, read 10 min ago")
        self.assertEqual(result["fresh"]["shown"][2][3], "5 hour quota: 85% used, resets at 14:00 UTC, read 2 min ago")
        # Each meter greys by its own time: old quotas with a fresh context, and an old context with fresh quotas.
        self.assertEqual([c[1] for c in result["oldQuotas"]["shown"]], ["compact", "meter ctx", "meter d7 full stale"])
        self.assertEqual(result["oldQuotas"]["shown"][1][3], "Context window: 10% used, read 5 min ago. This is the most recent session's number, not necessarily the home session's")
        # A stale context number: no compact button.
        self.assertEqual([c[1] for c in result["oldContext"]["shown"]], ["meter ctx stale", "meter h5", "meter d7"])
        self.assertEqual([c[1] for c in result["noContext"]["shown"]], ["meter h5", "meter d7"])
        self.assertNotIn('"age"', page_function("drawMeters"))
        line = "Run once: python3 '/p/skills/board/board.py' meters-setup"
        self.assertEqual(result["off"]["shown"], [["span", "metersoff", "Meters off", line]])
        self.assertEqual(result["off"]["hint"], [False, line])
        # The quoted path runs in the shell as one word, a space and a single quote included.
        self.assertEqual(subprocess.run(["sh", "-c", "printf %s " + result["quoted"]], capture_output=True, text=True).stdout, "/Users/a b/it's/board.py")
        # The 7 day meter is pink, one variable for every palette; amber, red and stale still override it.
        page = PAGE.read_text()
        self.assertIn(".meter.d7 { --mc: var(--pink); }", page)
        self.assertEqual(page.count("--pink:"), 1)
        self.assertLess(page.index(".meter.d7 {"), page.index(".meter.high {"))
        self.assertLess(page.index(".meter.full {"), page.index(".meter.stale {"))

    def test_page_compact_button_states(self):
        script = self.meters_script() + """
const now = Date.UTC(2026, 11, 8, 12, 0), iso = (min) => new Date(now + min * 60000).toISOString();
Date.now = () => now;  // compactButton reads the clock
const show = (doc, ctx, streams) => { const v = compactView(doc, ctx, now, streams); return [v.label, v.cls, v.disabled, v.title, v.popup]; };
const ready = { request: 3, requestedAt: iso(-5), handled: 3, handledAt: iso(-2), state: "ready", note: "handoff and memory saved", ctxAtReady: 72 };
const hold = Object.assign({}, ready, { state: "hold", note: "a run is mid-write" });
const cards = { before: [{ id: "a", updatedAt: iso(-3) }], newer: [{ id: "a", updatedAt: iso(-3) }, { id: "b", updatedAt: iso(-1) }],
                archivedNewer: [{ id: "a", updatedAt: iso(-3) }, { id: "old", archived: true, updatedAt: iso(-1) }] };
listening = { sessions: ["home"], home: "home" };
state.meta = [{ id: "compact", request: 1, requestedAt: iso(-5), handled: 1, handledAt: iso(-2), state: "hold", note: "a run is mid-write" }];
state.streams = cards.before;
const drawn = compactButton(65);
state.meta = [Object.assign({ id: "compact" }, ready)];
const drawnReady = compactButton(72);
// A click while no session listens is refused, with the reason beside the button.
listening = { sessions: [], home: "home" };
state.meta = [];
meters = { ctx: 65, at: iso(0), ctxAt: iso(0) };
drawMeters(); nodes.meters.children[0].children[0].handlers.click();
const refused = nodes.meters.children[0].children.map(c => [c.tag, c.className, textOf(c)]);
listening = { sessions: ["home"], home: "home" };
drawMeters();
const listeningAgain = nodes.meters.children[0].children.map(c => textOf(c));
console.log(JSON.stringify({
  levels: [39, 40, 69, 70].map(ctx => compactView(null, ctx, now).cls),
  idle: show(undefined, 20),
  preparing: show({ request: 1, requestedAt: iso(-1) }, 20),
  preparingNextRequest: show(Object.assign({}, ready, { request: 4, requestedAt: iso(-1) }), 20),
  ready: show(ready, 72, cards.before),
  hold: show(hold, 72, cards.before),
  readyWhateverTheClocks: show(Object.assign({}, ready, { handledAt: iso(-4), requestedAt: iso(-1) }), 72)[0],
  readyAfterSmallDrop: show(ready, 58)[0],
  idleAfterCompaction: show(ready, 57)[0],
  readyAfterGrowthOf1: show(ready, 73)[0],
  idleAfterGrowthOf2: show(ready, 74)[0],
  growthWithoutCtxAtReady: show(Object.assign({}, ready, { ctxAtReady: undefined }), 95)[0],
  idleAfterNewerCard: show(ready, 72, cards.newer)[0],
  readyAfterArchivedCard: show(ready, 72, cards.archivedNewer)[0],
  holdRules: [show(hold, 74)[0], show(hold, 57)[0], show(hold, 72, cards.newer)[0], show(hold, 72, cards.archivedNewer)[0], show(hold, 73)[0]],
  idleByAge: show(Object.assign({}, ready, { handledAt: iso(-31), requestedAt: iso(-40) }), 72)[0],
  idleWhenUnanswered: show({ request: 2, handled: 1, requestedAt: iso(-31) }, 72)[0],
  drawn: drawn.children.map(c => [c.tag, c.className, textOf(c)]),
  drawnReady: drawnReady.children.map(c => [c.tag, c.className, textOf(c), c.title]),
  refused, listeningAgain,
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["levels"], ["small compactbtn", "small compactbtn warn", "small compactbtn warn", "small compactbtn bad"])
        self.assertEqual(result["idle"][:3], ["Compact", "small compactbtn", False])
        self.assertEqual(result["idle"][4], "")
        self.assertEqual(result["preparing"][:3], ["Preparing…", "small compactbtn", True])
        self.assertEqual(result["preparingNextRequest"][0], "Preparing…")
        how = "In the terminal where this Claude session runs, type /compact and press Enter."
        # Ready with the context unchanged and no newer card; the popup and the title carry the explanation.
        self.assertEqual(result["ready"], ["Ready: type /compact", "small compactbtn bad", False, how + " handoff and memory saved", how + " handoff and memory saved"])
        self.assertEqual(result["hold"], ["Hold: see note", "small compactbtn bad", False, "a run is mid-write", "a run is mid-write"])
        # The counters decide: an answer stamped before the request by a clock that runs behind still counts.
        self.assertEqual(result["readyWhateverTheClocks"], "Ready: type /compact")
        self.assertEqual(result["readyAfterSmallDrop"], "Ready: type /compact")
        self.assertEqual(result["idleAfterCompaction"], "Compact")
        # The context grew 2 points or more: the session moved on. One point is a rounding step.
        self.assertEqual(result["readyAfterGrowthOf1"], "Ready: type /compact")
        self.assertEqual(result["idleAfterGrowthOf2"], "Compact")
        self.assertEqual(result["growthWithoutCtxAtReady"], "Ready: type /compact")
        # A card in play changed after the answer; an archived card's change does not count.
        self.assertEqual(result["idleAfterNewerCard"], "Compact")
        self.assertEqual(result["readyAfterArchivedCard"], "Ready: type /compact")
        self.assertEqual(result["holdRules"], ["Compact", "Compact", "Compact", "Hold: see note", "Hold: see note"])
        self.assertEqual(result["idleByAge"], "Compact")
        self.assertEqual(result["idleWhenUnanswered"], "Compact")
        # The explanation is only in the popup on the button, never a visible line beside it.
        self.assertEqual(result["drawn"], [["button", "small compactbtn warn", "Hold: see note"], ["span", "compactpop", "a run is mid-write"]])
        self.assertEqual(result["drawnReady"], [["button", "small compactbtn bad", "Ready: type /compact", how + " handoff and memory saved"],
                                                ["span", "compactpop", how + " handoff and memory saved", ""]])
        page = PAGE.read_text()
        self.assertIn(".compactpop { display: none; position: absolute;", page)
        self.assertIn(".compact:hover .compactpop, .compact:focus-within .compactpop { display: block; }", page)
        # A refused click: a short label, and the reason in the popup, never a line beside the button.
        self.assertEqual(result["refused"], [["button", "small compactbtn warn", "Not listening"], ["span", "compactpop", "No session is listening."]])
        self.assertEqual(result["listeningAgain"], ["Compact"])
        # One fixed width in every state: every state carries the class that sets it, and the width fits the longest label.
        states = [result[name] for name in ["idle", "preparing", "ready", "hold"]] + [result["drawn"][0], result["drawnReady"][0], result["refused"][0]]
        classes = [state[1] for state in states]
        self.assertTrue(all("compactbtn" in cls.split() for cls in classes), classes)
        self.assertIn("button.compactbtn { font-family: var(--mono); box-sizing: content-box; width: 20ch;", page)
        labels = [state[0] for state in states[:4]] + [state[2] for state in states[4:]]
        self.assertEqual(max(len(label) for label in labels), 20, labels)
        self.assertNotIn("compactnote", page)

    def test_page_sticky_header_choice_and_scroll(self):
        script = self.meters_script() + """
const first = storedSticky();
saveSticky(false); const off = [storedSticky(), stored["board-sticky"]];
saveSticky(true); const on = [storedSticky(), stored["board-sticky"]];
console.log(JSON.stringify({ first, off, on,
  scroll: [centredScroll(1000, 500, 100, 800, 120), centredScroll(1000, 500, 900, 800, 120), centredScroll(0, 500, 100, 800, 0)],
  shift: [headerShift(120, 150, 900), headerShift(150, 120, 900), headerShift(0, 120, 900), headerShift(120, 0, 900), headerShift(120, 150, 0)] }));
"""
        result = self.run_page_code(script)
        self.assertEqual((result["first"], result["off"], result["on"]), (True, [False, "off"], [True, "on"]))
        # Centred below a 120 px header; a tall target lands with its top at the header's edge (500 - 380 = 120).
        self.assertEqual(result["scroll"], [1090, 1380, 150])
        # The header grew or shrank while sticky and scrolled: the scroll follows. Turning sticky on or off, or a
        # page at its top, moves nothing.
        self.assertEqual(result["shift"], [30, -30, 0, 0, 0])
        page = PAGE.read_text()
        self.assertIn('<div class="pagehead sticky" id="pageHead">', page)
        self.assertIn('id="stickyShow"> Keep the header in view', page)
        self.assertIn("@media (max-width: 520px) { .pagehead.sticky { position: static; }", page)
        self.assertIn("document.documentElement.style.scrollPaddingTop = height ? height + \"px\" : \"\";", page)
        self.assertIn("overflow-y: auto; }", page)
        self.assertNotIn("scrollIntoView", page)
        # Under the Size zoom a scroll is in window pixels: the header's shift and the menu's room are converted.
        self.assertIn("const shift = headerShift(headHeight, height, window.scrollY) * pageZoom();", page)
        self.assertIn("(window.innerHeight - menu.getBoundingClientRect().top - 12) / pageZoom()", page)

    def test_page_size_and_width_choices(self):
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const SIZES")]
        names = ["storedChoice", "keepChoice", "applySize", "applyWidth"]
        script = "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
const stored = {}; let refuse = false;
globalThis.localStorage = {
  getItem: (k) => { if (refuse) throw new Error("denied"); return k in stored ? stored[k] : null; },
  setItem: (k, v) => { if (refuse) throw new Error("denied"); stored[k] = String(v); },
};
const props = {};
globalThis.document = { documentElement: { style: { setProperty: (k, v) => { props[k] = v; } }, dataset: {} } };
const read = () => [storedChoice("board-size", SIZES, "100"), storedChoice("board-width", WIDTHS, "wide")];
const defaults = read();
keepChoice("board-size", "125"); keepChoice("board-width", "full");
const kept = [read(), Object.assign({}, stored)];
stored["board-size"] = "130"; stored["board-width"] = "huge";
const bad = read();
refuse = true; const refused = read(); keepChoice("board-size", "150"); refuse = false;
const zoom = ["125", "150", "100"].map(size => { applySize(size); return props["--page-zoom"]; });
const width = ["narrow", "full", "wide"].map(choice => { applyWidth(choice); return document.documentElement.dataset.width || null; });
console.log(JSON.stringify({ defaults, kept, bad, refused, storedAfterRefused: stored["board-size"], zoom, width }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["defaults"], ["100", "wide"])
        self.assertEqual(result["kept"], [["125", "full"], {"board-size": "125", "board-width": "full"}])
        self.assertEqual(result["bad"], ["100", "wide"])
        # A browser that refuses storage: the defaults, and a choice that is not kept, without an error.
        self.assertEqual((result["refused"], result["storedAfterRefused"]), (["100", "wide"], "130"))
        self.assertEqual(result["zoom"], ["1.25", "1.5", "1"])
        self.assertEqual(result["width"], ["narrow", "full", None])
        # The zoom on the root, the three widths, and both applied by a script that runs before the page's body.
        self.assertIn(":root { zoom: var(--page-zoom, 1); }", page)
        self.assertIn(".wrap { max-width: 1280px;", page)
        self.assertIn(':root[data-width="narrow"] .wrap { max-width: 920px; }', page)
        self.assertIn(':root[data-width="full"] .wrap { max-width: none; }', page)
        self.assertLess(page.index('applySize(storedChoice("board-size", SIZES, "100"));'), page.index('<div class="wrap">'))
        self.assertLess(page.index('applyWidth(storedChoice("board-width", WIDTHS, "wide"));'), page.index('<div class="wrap">'))
        for size in ["100", "110", "125", "140", "150"]:
            self.assertIn('data-size-choice="' + size + '">' + size + '%</button>', page)
        for choice in ["Narrow", "Wide", "Full"]:
            self.assertIn('data-width-choice="' + choice.lower() + '">' + choice + '</button>', page)

    def header_script(self):
        """The page's two header rows with the stand-in document grown by what they use: elements found by id and
        moved between parents, a class list, storage, and the board state the need-you count reads."""
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith(("const FIT_STEPS", "const NOBODY_LISTENS", "let mirrorRefused"))]
        names = ["pad", "nextUtc", "untilUtc", "boardMeta", "boardTitle", "lastChange", "drawLastChange", "tick", "placeTools", "fitHeader", "facts",
                 "unseen", "sessionStatus", "renderBar", "waits", "setAlerts", "mirrorDoc", "mirrorView", "drawMirror"]
        return self.page_helpers(page) + """
globalThis.window = globalThis;
const nodes = {};
document.getElementById = (id) => nodes[id] || (nodes[id] = new FakeNode("div"));
document.querySelector = (selector) => selector === "header.top" ? document.getElementById("top") : null;
document.createTextNode = (text) => String(text);
const detach = (n) => { if (n.parent) n.parent.children.splice(n.parent.children.indexOf(n), 1); };
const plainAppend = FakeNode.prototype.append;
FakeNode.prototype.append = function (...n) { for (const c of n) if (c instanceof FakeNode && c.tag !== "#fragment") detach(c); plainAppend.apply(this, n); };
FakeNode.prototype.insertBefore = function (n, ref) { detach(n); n.parent = this; this.children.splice(this.children.indexOf(ref), 0, n); };
FakeNode.prototype.replaceChildren = function (...n) { this.children = []; this.append(...n); };
FakeNode.prototype.removeAttribute = function (name) { delete this[name]; };
Object.defineProperty(FakeNode.prototype, "parentElement", { get() { return this.parent || null; } });
Object.defineProperty(FakeNode.prototype, "classList", { get() {
  const n = this, list = () => n.className.split(" ").filter(Boolean);
  return { add: (c) => { if (!list().includes(c)) n.className = list().concat(c).join(" "); }, remove: (...cs) => { n.className = list().filter(c => !cs.includes(c)).join(" "); }, contains: (c) => list().includes(c) };
} });
globalThis.getComputedStyle = () => ({ fontSize: "22px" });
const stored = {};
globalThis.localStorage = { getItem: (k) => k in stored ? stored[k] : null, setItem: (k, v) => { stored[k] = String(v); } };
const state = { meta: [], items: [], reads: [], streams: [] };
const editing = new Set();
let listening = { sessions: [], home: "home" };
function drawMeters() {}
const alerts = { on: false, known: null, ctx: null };
let armed = 0, chimed = 0;
function armSound() { armed++; }
function chime() { chimed++; }
// The header as the page builds it: the title row's right part holds the last change time, the meters, the tools and
// the cog.
const headRight = document.getElementById("headRight"), menuWrap = document.getElementById("menuWrap"), tools = document.getElementById("tools"), bar = document.getElementById("bar");
headRight.append(document.getElementById("clock"), document.getElementById("meters"), tools, menuWrap);
bar.append(document.getElementById("counts")); bar.hidden = true;
const top = document.getElementById("top"), title = document.getElementById("boardTitle");
""" + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + "\n"

    def test_page_header_rows_chip_and_alerts(self):
        script = self.header_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
const rows = () => ({
  tools: tools.parentElement === bar ? "second row" : tools.parentElement === headRight ? "title row" : "lost",
  beforeCog: headRight.children.indexOf(menuWrap) - headRight.children.indexOf(tools),
  secondRowHidden: bar.hidden,
  clock: nodes.clock.children.map(textOf),
  counts: nodes.counts.children.map(c => [textOf(c), c.title]),
});
tick(); const noCountdowns = rows();
state.meta = [{ id: "board", clocks: [{ label: "daily update", utcHour: 20 }, { label: "smoke", utcHour: 22 }] }];
tick(); const countdowns = rows();
tick(); const again = rows();
applyZone("Asia/Jerusalem"); tick(); const zoned = rows().counts.map(c => c[1]); applyZone("UTC");
state.meta = []; tick(); const removed = rows();

top.scrollWidth = top.clientWidth = 1000; title.scrollWidth = title.clientWidth = 200;
const chip = () => [nodes.needChip.hidden, textOf(nodes.needChip), document.title, textOf(nodes.boardTitle), nodes.boardTitle.title];
state.streams = [{ id: "a" }, { id: "b" }, { id: "old", archived: true }];
renderBar(); const zero = chip();
state.items = [{ id: "i1", stream: "a", status: "open" }];
renderBar(); const one = chip();
state.items.push({ id: "i2", stream: "b", status: "open" }, { id: "i3", stream: "old", status: "open" }, { id: "i4", stream: "a", status: "open", askedBy: "you" }, { id: "i5", stream: "a", status: "answered" });
state.meta = [{ id: "board", title: "Indigo Board" }];
renderBar(); const two = chip();

setAlerts(true); const on = [alerts.on, stored["board-alerts"], armed, chimed];
setAlerts(false); const off = [alerts.on, stored["board-alerts"], armed, chimed];
console.log(JSON.stringify({ noCountdowns, countdowns, again, zoned, removed, zero, one, two, on, off }));
"""
        result = self.run_page_code(script)
        # No countdowns: one row, the icon buttons in the title row just left of the cog. No current time anywhere, and
        # an empty board has no last change to show.
        one_row = {"tools": "title row", "beforeCog": 1, "secondRowHidden": True, "clock": [], "counts": []}
        self.assertEqual(result["noCountdowns"], one_row)
        self.assertEqual(result["removed"], one_row)
        # Countdowns: drawn in the second row, which holds the icon buttons, and no longer in the clock.
        for drawn in [result["countdowns"], result["again"]]:
            self.assertEqual((drawn["tools"], drawn["secondRowHidden"], drawn["clock"]), ("second row", False, []))
            self.assertEqual(len(drawn["counts"]), 2)
            self.assertRegex(drawn["counts"][0][0], r"^daily update in \d+ h \d\d min$")
            self.assertRegex(drawn["counts"][1][0], r"^smoke in \d+ h \d\d min$")
        self.assertTrue(all(title.startswith("At ") for title in result["zoned"]), result["zoned"])
        # The chip: hidden at 0; the open items of live cards that Claude asked, the same number as the tab's title.
        self.assertEqual(result["zero"], [True, "0 need you", "River Board", "River Board", "River Board"])
        self.assertEqual(result["one"], [False, "1 needs you", "(1) River Board", "River Board", "River Board"])
        self.assertEqual(result["two"], [False, "2 need you", "(2) Indigo Board", "Indigo Board", "Indigo Board"])
        # Alerts in the cog keeps its stored key and its behaviour: on chimes once and arms the sound.
        self.assertEqual(result["on"], [True, "1", 1, 1])
        self.assertEqual(result["off"], [False, "0", 1, 1])
        page = PAGE.read_text()
        menu = page[page.index('<div class="menu" id="menu"'):page.index('<div class="hint" id="menuHint">')]
        self.assertIn('<label class="check"><input type="checkbox" id="alertsShow"> Alerts</label>', menu)
        self.assertIn('alerts.on = localStorage.getItem("board-alerts") === "1";', page)
        self.assertIn("alertsShow.checked = alerts.on;", page)
        for gone in ['id="alerts"', 'id="tally"', "header.top.counting"]:
            self.assertNotIn(gone, page)
        # Three icon buttons with a hover text and an accessible name, each an inline 16px SVG.
        for button_id, name in [("newStream", "New work stream"), ("collapseAll", "Collapse all"), ("expandAll", "Expand all")]:
            self.assertIn('<button class="iconbtn" id="' + button_id + '" title="' + name + '" aria-label="' + name + '"><svg viewBox="0 0 24 24"', page)
        self.assertIn(".iconbtn svg { width: 16px; height: 16px; }", page)

    def test_page_title_row_never_wraps(self):
        script = self.header_script() + """
// A title row 1000 px wide. The meter labels take 120 px, the last change time 80, the rest of the row `rest`. The
// title shows `room` px plus whatever the hidden parts free, at most its full 400 px.
const freed = () => (top.classList.contains("noml") ? 120 : 0) + (top.classList.contains("noclock") ? 80 : 0);
let rest = 0, room = 0;
top.clientWidth = 1000;
Object.defineProperty(top, "scrollWidth", { get: () => rest + 200 - freed() });
title.scrollWidth = 400;
Object.defineProperty(title, "clientWidth", { get: () => Math.min(400, room + freed()) });
const fit = (r, t) => { rest = r; room = t; fitHeader(); return top.className; };
console.log(JSON.stringify([fit(1100, 400), fit(1000, 400), fit(900, 400), fit(400, 400), fit(0, 60), fit(0, 200)]));
"""
        self.assertEqual(self.run_page_code(script), [
            "noml noclock wrapall",  # even without the last change time it does not fit: the last resort, it wraps
            "noml noclock",
            "noml",
            "",                      # a wider row takes every step back
            "noml",                  # the title cut to less than 8 em (176 px at 22 px) counts as not fitting
            "",                      # cut, but 8 em or more of it shows
        ])
        page = PAGE.read_text()
        self.assertIn("header.top { position: relative; display: flex; flex-wrap: nowrap;", page)
        self.assertIn(".headright { display: flex; flex-wrap: nowrap;", page)
        self.assertIn(".bar { display: flex; flex-wrap: nowrap;", page)
        self.assertIn("white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }", page[page.index("header.top h1 {"):])
        self.assertIn("header.top.noml .meter .ml, header.top.noclock .clock { display: none; }", page)
        # The session chip never hides: no step names it.
        self.assertNotIn("nohint", page)


    def test_page_last_change_time(self):
        script = self.header_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
const shown = () => [nodes.clock.children.map(textOf), nodes.clock.title];
const run = (streams, items) => { state.streams = streams; state.items = items; tick(); return shown(); };
const cards = [{ id: "a", updatedAt: "2026-12-08T09:00:00Z" }, { id: "b", updatedAt: "2026-12-08T09:30:00Z" }, { id: "old", archived: true, updatedAt: "2026-12-08T11:50:00Z" }];
applyZone("UTC");
const fromCards = run(cards, []);
const fromItem = run(cards, [{ id: "i1", stream: "a", status: "open", updatedAt: "2026-12-08T10:15:00Z" }]);
const fromReply = run(cards, [{ id: "i1", stream: "a", status: "open", updatedAt: "2026-12-08T10:15:00Z" },
                              { id: "i2", stream: "b", status: "answered", repliedAt: "2026-12-08T10:40:00.123Z" }]);
const archivedIgnored = run(cards, [{ id: "i3", stream: "old", status: "answered", updatedAt: "2026-12-08T11:55:00Z", repliedAt: "2026-12-08T11:56:00Z" }]);
const otherDay = run([{ id: "a", updatedAt: "2026-12-07T21:05:00Z" }, { id: "b", updated: "12-08 11:00" }], []);
applyZone("Asia/Jerusalem");
const zonedSameDay = run([{ id: "a", updatedAt: "2026-12-07T23:05:00Z" }], []);
const empty = run([], []);
applyZone("UTC");
console.log(JSON.stringify({ fromCards, fromItem, fromReply, archivedIgnored, otherDay, zonedSameDay, empty }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["fromCards"], [["changed 09:30"], "Last change 2026-12-08 09:30 UTC"])
        self.assertEqual(result["fromItem"], [["changed 10:15"], "Last change 2026-12-08 10:15 UTC"])
        self.assertEqual(result["fromReply"], [["changed 10:40"], "Last change 2026-12-08 10:40 UTC"])
        # An archived card and its items do not count, however recent.
        self.assertEqual(result["archivedIgnored"], [["changed 09:30"], "Last change 2026-12-08 09:30 UTC"])
        # Another day shows the short date; a card with only the short text `updated` has no time to count.
        self.assertEqual(result["otherDay"], [["changed 12-07 21:05"], "Last change 2026-12-07 21:05 UTC"])
        # 23:05 UTC on the 7th is 01:05 on the 8th in Jerusalem: today there, so no date.
        self.assertEqual(result["zonedSameDay"], [["changed 01:05"], "Last change 2026-12-08 01:05 GMT+2"])
        self.assertEqual(result["empty"], [[], ""])

    def test_page_sent_to_claude_pill(self):
        names = ["renderStream", "hasNumber", "numberChip", "stamp", "unseen"]
        script = self.order_script() + "\n".join(page_function(name) for name in names) + """
const expanded = {}, tabs = {}, renaming = {};
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
Object.defineProperty(FakeNode.prototype, "dataset", { get() { return this._dataset || (this._dataset = {}); } });
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
// The collapsed card's head: the pill, the title and the badges.
const head = (s) => { expanded[s.id] = false; const card = renderStream(s); return shape(card.children[0]).map(c => c.slice(0, 3)); };
const card = { id: "a", title: "A", state: "running", updatedAt: "2026-12-08T11:00:00Z", readAt: "2026-12-08T11:00:00Z" };
const reply = { id: "i1", stream: "a", status: "answered", askedBy: "claude", repliedAt: "2026-12-08T11:30:00Z" };
const note = { id: "n1", stream: "a", status: "answered", askedBy: "you", repliedAt: "2026-12-08T11:40:00Z" };
state.streams = [card];
state.items = [];                                            const plain = head(card);
state.items = [reply];                                       const replied = head(card);
state.items = [note];                                        const noted = head(card);
state.items = [Object.assign({}, reply, { seenAt: "2026-12-08T11:31:00Z" })];  const seen = head(card);
state.items = [Object.assign({}, reply, { status: "closed" })];             const closed = head(card);
const you = Object.assign({}, card, { id: "y", state: "you" });
state.streams = [you];
state.items = [{ id: "o", stream: "y", status: "open" }];    const yourMove = head(you);
state.items.push({ id: "n2", stream: "y", status: "answered", askedBy: "you", repliedAt: "2026-12-08T11:40:00Z" });
const yourMoveSent = head(you);
console.log(JSON.stringify({ plain, replied, noted, seen, closed, yourMove, yourMoveSent, storedState: [card.state, you.state] }));
"""
        result = self.run_page_code(script)
        pill = lambda cls, text: ["span", "pill " + cls, text]
        badges = ["span", "badges", "12-08 11:00"]
        self.assertEqual(result["plain"], [pill("running", "running"), ["span", "stream-title", "A"], badges])
        # A reply to an ask and the operator's own note both turn the pill, and no "sent" badge is drawn.
        self.assertEqual(result["replied"], [pill("sending", "sent to Claude"), ["span", "stream-title", "A"], badges])
        self.assertEqual(result["noted"], result["replied"])
        # Claude stamped it seen and has not closed it: "running" (see test_page_waiting_pill). Closed: the stored state.
        self.assertEqual(result["seen"][0], pill("running", "running"))
        self.assertEqual(result["closed"], result["plain"])
        self.assertEqual(result["yourMove"][0], pill("you", "your move"))
        self.assertEqual(result["yourMoveSent"][0], pill("sending", "sent to Claude"))
        self.assertEqual(result["yourMoveSent"][2], ["span", "badges", "1 needs you12-08 11:00"])
        # A display only: the page writes no state.
        self.assertEqual(result["storedState"], ["running", "you"])
        page = PAGE.read_text()
        for gone in ['" sent")', "sentp", "sent, waiting for Claude."]:
            self.assertNotIn(gone, page)
        self.assertIn('if (sent.length) { face.append(el("div", "sub", "Sent"));', page)

    def test_page_waiting_pill(self):
        names = ["renderStream", "hasNumber", "numberChip", "stamp", "unseen"]
        script = self.order_script() + "\n".join(page_function(name) for name in names) + """
const expanded = {}, tabs = {}, renaming = {};
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
Object.defineProperty(FakeNode.prototype, "dataset", { get() { return this._dataset || (this._dataset = {}); } });
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
// The collapsed card's pill as [tag, class, text, title].
const pillOf = (s) => { expanded[s.id] = false; return shape(renderStream(s).children[0])[0]; };
const read = { updatedAt: "2026-12-08T11:00:00Z", readAt: "2026-12-08T11:00:00Z" };
state.streams = [
  Object.assign({ id: "run", title: "Run", state: "running", order: 1 }, read),
  Object.assign({ id: "a", title: "A", state: "you", order: 2 }, read),
  Object.assign({ id: "b", title: "B", state: "you", order: 1 }, read),
  Object.assign({ id: "idle", title: "Idle", state: "idle", order: 1 }, read),
];
const a = state.streams[1];
const reply = { id: "i1", stream: "a", status: "answered", askedBy: "claude", repliedAt: "2026-12-08T11:30:00Z" };
const ask = { id: "o1", stream: "b", status: "open" };
const order = () => state.streams.slice().sort(streamOrder).map(s => s.id);
const cases = {
  unread: [reply],
  readAnswered: [Object.assign({}, reply, { seenAt: "2026-12-08T11:31:00Z" })],
  readSameTime: [Object.assign({}, reply, { seenAt: "2026-12-08T11:30:00Z" })],
  closed: [Object.assign({}, reply, { seenAt: "2026-12-08T11:31:00Z", status: "closed" })],
  reopened: [Object.assign({}, reply, { seenAt: "2026-12-08T11:31:00Z", status: "open", answer: "Which one?" })],
  readAndUnread: [Object.assign({}, reply, { seenAt: "2026-12-08T11:31:00Z" }), Object.assign({}, reply, { id: "i2", repliedAt: "2026-12-08T11:40:00Z" })],
};
const result = {};
for (const [name, items] of Object.entries(cases)) { state.items = items.concat([ask]); result[name] = { pill: pillOf(a), order: order() }; }
result.storedState = a.state;
console.log(JSON.stringify(result));
"""
        result = self.run_page_code(script)
        tip = "Claude has read your reply and is working on it."
        # (a) unread: "sent to Claude". (b) read at or after the reply and still answered: "running", with the look of
        # the running pill and its tooltip. (c) closed, or reopened as open: the stored state.
        self.assertEqual(result["unread"]["pill"], ["span", "pill sending", "sent to Claude", ""])
        self.assertEqual(result["readAnswered"]["pill"], ["span", "pill running", "running", tip])
        self.assertEqual(result["readSameTime"]["pill"], result["readAnswered"]["pill"])
        self.assertEqual(result["closed"]["pill"], ["span", "pill you", "your move", ""])
        self.assertEqual(result["reopened"]["pill"], result["closed"]["pill"])
        # An unread reply beside a read one: "sent to Claude" comes first.
        self.assertEqual(result["readAndUnread"]["pill"], result["unread"]["pill"])
        # (d) The card keeps its place in every case, and the page writes no state.
        orders = {name: case["order"] for name, case in result.items() if name != "storedState"}
        self.assertEqual(set(map(tuple, orders.values())), {("b", "a", "run", "idle")}, orders)
        self.assertEqual(result["storedState"], "you")

    def test_page_renders_a_resume_line(self):
        page = PAGE.read_text()
        script = self.structure_script() + "\n".join(page_function(name) for name in ["timed", "updatesFace", "talkFace"]) + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
const drafts = {}, talkAll = new Set();
const pinnable = (node) => node;
const waits = () => false;
const hostile = "<img src=x onerror=1>";
const state = { items: [], talk: [
  { id: "t1", stream: "a", who: "claude", kind: "update", text: "first update", at: "2026-12-08T11:10:00Z" },
  { id: "t2", stream: "a", who: "claude", kind: "resume", text: "Waited on " + hostile + ". Next: rerun.", at: "2026-12-08T11:20:00Z" },
  { id: "t3", stream: "a", who: "claude", kind: "update", text: "later update", at: "2026-12-08T11:30:00Z" },
] };
const s = { id: "a", title: "A", state: "running", updatedAt: "2026-12-08T11:30:00Z" };
const updates = updatesFace(s, { unread: true, readAt: "2026-12-08T11:00:00Z", rank: 1 });
const newbox = updates.querySelectorAll(".newbox")[0];
const list = newbox.children.find(c => c.tag === "ul");
const lines = talkFace(s).querySelectorAll(".said");
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
console.log(JSON.stringify({
  fresh: list.children.map(tree),
  talk: lines.map(d => [d.className, textOf(d.children[0])]),
  tags: all(updates).concat(...lines.map(all)).map(n => n.tag).filter(t => t === "img"),
}));
"""
        result = self.run_page_code(script)
        # (f) The resume line comes first in "New since you last read", with its label, and its text stays text.
        resume_text = "Waited on <img src=x onerror=1>. Next: rerun."
        self.assertEqual(result["fresh"], [["li.resume", ["time", "11:20 UTC"], " ", ["b.resumelabel", "Back from park"], " ", resume_text],
                                           ["li", ["time", "11:10 UTC"], " ", "first update"],
                                           ["li", ["time", "11:30 UTC"], " ", "later update"]])
        # In the transcript, time order, the label as its kind and the accent class.
        self.assertEqual(result["talk"], [["said claude", "Claude · 12-08 11:10 UTC · update"],
                                          ["said claude resume", "Claude · 12-08 11:20 UTC · Back from park"],
                                          ["said claude", "Claude · 12-08 11:30 UTC · update"]])
        self.assertEqual(result["tags"], [])
        self.assertIn(".newbox li.resume { list-style: none; margin-left: -18px; border-left: 3px solid var(--accent);", page)
        self.assertIn(".said.resume { background: var(--accent-soft);", page)

    def test_page_renames_a_card_from_its_title(self):
        self.start_server()
        card = {"no": 3, "title": "Old", "state": "running", "order": 2, "summary": "S", "news": "N", "blocks": [{"t": "p", "v": "B"}],
                "owner": "zed", "updated": "12-01 10:00", "updatedAt": "2026-12-01T10:00:00Z", "readAt": "2026-12-01T10:00:00Z"}
        self.write({"op": "set", "collection": "streams", "doc_id": "a", "data": card},
                   {"op": "set", "collection": "streams", "doc_id": "z", "data": {"no": 1, "title": "Gone", "state": "done", "archived": True}})
        before = self.call("GET", "/api/docs/streams/a")[1]["data"]
        page = PAGE.read_text()
        renaming_line = next(line for line in page.splitlines() if line.startswith("const renaming"))
        names = ["renderStream", "hasNumber", "numberChip", "stamp", "unseen", "titlePencil", "titleBox", "saveTitle", "fail"]
        script = self.NODE_PRELUDE + self.order_script() + renaming_line + "\n" + "\n".join(page_function(name, page) for name in names) + """
const token = process.argv[4];
const posted = [];
globalThis.fetch = (path, options) => { if (options && options.method === "POST") posted.push(JSON.parse(options.body)); return realFetch(base + path, options); };
eval(fs.readFileSync(standInPath, "utf8"));
// The stand-in document grown by what a card's head uses: listeners kept per event, focus, closest, and ids found
// in the cards last drawn.
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
FakeNode.prototype.focus = function () { document.activeElement = this; };
FakeNode.prototype.select = function () { this.selected = true; };
FakeNode.prototype.closest = function (selector) {
  const wanted = selector.split(",").map(s => s.trim().slice(1));
  for (let n = this; n; n = n.parent) if (n.className.split(" ").some(c => wanted.includes(c))) return n;
  return null;
};
Object.defineProperty(FakeNode.prototype, "dataset", { get() { return this._dataset || (this._dataset = {}); } });
function penIcon() { return new FakeNode("svg"); }
const expanded = { a: false, z: false }, tabs = {};
let cards = {};
function render() { cards = {}; for (const s of state.streams) cards[s.id] = renderStream(s); }
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const find = (id, test) => all(cards[id]).find(test);
document.getElementById = (id) => Object.keys(cards).map(k => find(k, n => n.id === id)).find(Boolean) || null;
document.activeElement = null;
const tick = () => new Promise(r => setTimeout(r, 20));
const key = (box, name) => box.on.keydown({ key: name, preventDefault() {} });
const head = () => cards.a.children[0];
const titleNode = () => find("a", n => n.className === "stream-title");
const box = () => document.getElementById("rename-a");
async function load() {
  const docs = (await (await realFetch(base + "/api/docs/streams", { headers: { "X-Board-Token": token } })).json()).docs;
  state.streams = docs.map(d => Object.assign({ id: d.id }, d.data)); render();
}
const open = (typed) => { const pen = find("a", n => n.className === "titlepen"); pen.on.click({ target: pen }); box().value = typed; box().on.input(); };
(async () => {
  state.db = await window.claude.use("db"); state.canWrite = true;
  applyZone("UTC");
  await load();
  const result = {};
  const pen = find("a", n => n.className === "titlepen");
  result.pencil = [pen.tag, pen["aria-label"], pen.title, head().tag, !!find("z", n => n.className === "titlepen")];
  // A click on the pencil opens the box in the title's place and does not open or close the card.
  const oldHead = head();
  pen.on.click({ target: pen }); oldHead.on.click({ target: pen });
  result.opened = [box().value, document.activeElement === box(), !!box().selected, head().tag, expanded.a, titleNode().children.length];
  // A re-render from the server keeps the typed text, and the old box's blur on the way saves nothing.
  box().value = "Typed"; box().on.input();
  const oldBox = box(); render(); box().focus(); oldBox.on.blur(); await tick();
  result.keptOnRender = [box().value, box() !== oldBox];
  // After each case the cards are drawn again from the server, as the page does on every snapshot.
  key(box(), "Escape"); await tick();
  result.escaped = [box(), head().tag, textOf(titleNode())];
  await load(); result.escaped.push(posted.length);
  open("   "); key(box(), "Enter"); await tick(); await load();
  result.empty = [box(), textOf(titleNode()), posted.length];
  open("  Old "); key(box(), "Enter"); await tick(); await load();
  result.unchanged = [box(), textOf(titleNode()), posted.length];
  open("  New title  "); key(box(), "Enter"); await tick();
  await load();
  result.saved = state.streams.find(s => s.id === "a");
  result.readAfterRename = [facts(result.saved).unread, !!find("a", n => n.className === "pill new")];
  // Claude writes news on the card: it is unread, and a rename keeps it unread.
  await new Promise(r => setTimeout(r, 5));
  await realFetch(base + "/api/write", { method: "POST", headers: { "Content-Type": "application/json", "X-Board-Token": token },
    body: JSON.stringify({ writes: [{ op: "update", collection: "streams", doc_id: "a", data: { news: "N2", updatedAt: new Date().toISOString() } }] }) });
  await load();
  const unreadBefore = facts(state.streams.find(s => s.id === "a")).unread;
  // Leaving the field saves, here with hostile text: stored as text, drawn as a text node.
  open("<img src=x onerror=1>"); document.activeElement = null; box().on.blur(); await tick();
  await load();
  const hostileCard = state.streams.find(s => s.id === "a");
  result.unreadKept = [unreadBefore, facts(hostileCard).unread, hostileCard.readAt === result.saved.readAt];
  result.hostile = [hostileCard.title, titleNode().children.map(c => typeof c === "string" ? c : c.tag)];
  result.writes = posted.map(b => b.writes.map(w => [w.op, w.collection, w.doc_id, Object.keys(w.data).sort()]));
  console.log(JSON.stringify(result));
})();
"""
        result = self.run_node(script, self.info["token"])
        # A pencil button after the live card's title, none on the archived card.
        self.assertEqual(result["pencil"], ["button", "Edit the title", "Edit the title", "button", False])
        # The box holds the title, focused and selected, the head is no longer a button, and the card stayed closed.
        self.assertEqual(result["opened"], ["Old", True, True, "div", False, 2])
        self.assertEqual(result["keptOnRender"], ["Typed", True])
        # Escape, an empty title and an unchanged title write nothing and show the heading again.
        self.assertEqual(result["escaped"], [None, "button", "W3Old", 0])
        self.assertEqual(result["empty"], [None, "W3Old", 0])
        self.assertEqual(result["unchanged"], [None, "W3Old", 0])
        # The save writes title, updatedAt and updated, and readAt at the same time on a card that was read, so the
        # rename is not news. Every other field is kept.
        saved = result["saved"]
        self.assertEqual(saved["title"], "New title")
        self.assertRegex(saved["updatedAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertGreater(saved["updatedAt"], card["updatedAt"])
        self.assertEqual(saved["updated"], saved["updatedAt"][5:16].replace("T", " "))
        self.assertEqual(saved["readAt"], saved["updatedAt"])
        self.assertEqual(saved["titleBy"], "you")
        self.assertNotIn("titleBy", before)
        self.assertEqual(result["readAfterRename"], [False, False])
        self.assertEqual({k: v for k, v in saved.items() if k not in ("id", "title", "titleBy", "updatedAt", "updated", "readAt")},
                         {k: v for k, v in before.items() if k not in ("title", "updatedAt", "updated", "readAt")})
        # A card with unread news keeps it: no readAt in that write.
        self.assertEqual(result["unreadKept"], [True, True, True])
        self.assertEqual(result["hostile"], ["<img src=x onerror=1>", ["span", "<img src=x onerror=1>", "button"]])
        self.assertEqual(result["writes"], [[["update", "streams", "a", ["readAt", "title", "titleBy", "updated", "updatedAt"]]],
                                            [["update", "streams", "a", ["title", "titleBy", "updated", "updatedAt"]]]])
        self.assertIn(".stream-head:hover .titlepen, .titlepen:focus-visible { opacity: 1; }", page)
        self.assertIn("@media (hover: none) { .titlepen { opacity: 1; } }", page)

    def test_page_session_chip(self):
        script = self.header_script() + """
applyZone("UTC");
top.scrollWidth = top.clientWidth = 1000; title.scrollWidth = title.clientWidth = 200;
const chip = () => [nodes.listening.className, textOf(nodes.listening), nodes.listening.title];
const run = (streams, items, sessions) => { state.streams = streams; state.items = items; listening = { sessions, home: "home" }; renderBar(); return chip(); };
const seenReply = { id: "i1", stream: "a", status: "answered", repliedAt: "2026-12-08T11:30:00Z", seenAt: "2026-12-08T11:31:00Z" };
console.log(JSON.stringify({
  away: run([{ id: "a", state: "idle" }], [], []),
  otherListens: run([{ id: "a", state: "idle" }], [], ["other"]),
  listening: run([{ id: "a", state: "idle" }], [], ["home"]),
  runningCard: run([{ id: "a", state: "idle" }, { id: "b", state: "running", owner: "other" }], [], ["home"]),
  archivedRunning: run([{ id: "a", state: "idle" }, { id: "b", state: "running", archived: true }], [], []),
  workingOnReply: run([{ id: "a", state: "idle" }], [seenReply], []),
  unseenReply: run([{ id: "a", state: "idle" }], [Object.assign({}, seenReply, { seenAt: "" })], []),
  closedReply: run([{ id: "a", state: "idle" }], [Object.assign({}, seenReply, { status: "closed" })], []),
  otherOwnersReply: run([{ id: "a", state: "idle", owner: "other" }], [seenReply], []),
}));
"""
        result = self.run_page_code(script)
        away = ["sessionchip away", "away", "No session is listening. Replies are read at Claude's next turn."]
        listening = ["sessionchip listening", "listening", ""]
        running = ["sessionchip running", "running", ""]
        self.assertEqual(result["away"], away)
        # Only the home session's waiter counts for the chip.
        self.assertEqual(result["otherListens"], away)
        self.assertEqual(result["listening"], listening)
        # Running wins over listening: any running card on the board, whoever owns it.
        self.assertEqual(result["runningCard"], running)
        self.assertEqual(result["archivedRunning"], away)
        # An answered item on a home card that Claude has seen and not closed: the session works on it.
        self.assertEqual(result["workingOnReply"], running)
        self.assertEqual(result["unseenReply"], away)
        self.assertEqual(result["closedReply"], away)
        self.assertEqual(result["otherOwnersReply"], away)
        page = PAGE.read_text()
        # The chip sits right after the need-you chip, outside the part of the row that fitHeader() trims.
        self.assertIn('<span class="needchip" id="needChip" hidden></span>\n    <span class="sessionchip" id="listening"></span>\n    <div class="headright" id="headRight">', page)
        self.assertIn(".sessionchip.running { background: var(--accent-soft); color: var(--accent); }", page)
        self.assertIn(".pill.running { background: var(--accent-soft); color: var(--accent); }", page)
        self.assertIn('const FIT_STEPS = ["noml", "noclock", "wrapall"];', page)
        self.assertNotIn("Claude reads replies at its next turn", page)

    def test_page_mirror_chip(self):
        script = self.header_script() + """
applyZone("UTC");
top.scrollWidth = top.clientWidth = 1000; title.scrollWidth = title.clientWidth = 200;
const chip = () => { const c = nodes.mirrorChip; return [c.hidden, c.className, textOf(c), c.title, c.href || "", c.target || ""]; };
const run = (mirror, sessions) => { state.meta = mirror ? [Object.assign({ id: "mirror" }, mirror)] : []; listening = { sessions: sessions || ["home"], home: "home" }; renderBar(); return chip(); };
const published = { wanted: true, wantedAt: "2026-12-09T09:00:00Z", state: "published", url: "https://claude.ai/artifact/abc", slug: "abc", version: "v1", publishedAt: "2026-12-09T09:05:00Z", handledWanted: true };
const result = {
  none: run(null),
  publishing: run({ wanted: true, wantedAt: "2026-12-09T09:00:00Z" }),
  published: run(published),
  wantedFalse: run(Object.assign({}, published, { wanted: false })),
  notHttps: run(Object.assign({}, published, { url: "javascript:alert(1)" })),
  refusedPublish: run({ wanted: true, state: "off", handledWanted: true, error: "no publishing tool in this session" }),
};
mirrorRefused = true; run(published, ["home"]); result.hintWhileHomeListens = nodes.mirrorHint.hidden;
mirrorRefused = true; run(published, []); result.hintWhileAway = [nodes.mirrorHint.hidden, textOf(nodes.mirrorHint)];
console.log(JSON.stringify(result));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["none"][0], True)
        self.assertEqual(result["publishing"], [False, "mirrorchip", "publishing", "", "", ""])
        self.assertEqual(result["published"], [False, "mirrorchip published", "published", "Read-only copy on claude.ai, as of 09:05 UTC. Click to open.",
                                               "https://claude.ai/artifact/abc", "_blank"])
        self.assertEqual(result["wantedFalse"][0], True)
        self.assertEqual(result["notHttps"], [False, "mirrorchip", "publishing", "", "", ""])
        self.assertEqual(result["refusedPublish"], [False, "mirrorchip", "not published", "no publishing tool in this session", "", ""])
        self.assertTrue(result["hintWhileHomeListens"])
        self.assertEqual(result["hintWhileAway"], [False, "No session is listening. Your choice is kept for the home session."])
        page = PAGE.read_text()
        self.assertIn('<h1 id="boardTitle">River Board</h1>\n    <a class="mirrorchip" id="mirrorChip" hidden></a>', page)
        self.assertIn("a.mirrorchip.published { background: var(--bad); color: var(--bg); }", page)
        self.assertIn('<label class="check"><input type="checkbox" id="mirrorWanted"> Publish a read-only copy to claude.ai</label>', page)
        self.assertIn("Claude publishes a private page with the open cards and refreshes it after changes. Answers still go through the session.", page)

    def test_page_mirror_box_change_says_when_nobody_listens(self):
        page = PAGE.read_text()
        script = self.header_script() + "\n".join(page_function(name, page) for name in ["showMirror", "setMirrorWanted", "mirrorChanged"]) + """
const mirrorBox = { checked: true, disabled: false }, menuHint = { textContent: "" }, writes = [];
state.db = { doc: (path) => ({ get: async () => ({ exists: writes.length > 0 }),
  set: async (data) => { writes.push(["set", path, Object.keys(data).sort(), data.wanted]); },
  update: async (data) => { writes.push(["update", path, Object.keys(data).sort(), data.wanted]); } }) };
(async () => {
  listening = { sessions: [], home: "home" };
  await mirrorChanged();
  const away = [nodes.mirrorHint.hidden, textOf(nodes.mirrorHint), menuHint.textContent, mirrorBox.disabled];
  listening = { sessions: ["home"], home: "home" };
  mirrorBox.checked = false;
  await mirrorChanged();
  const home = [nodes.mirrorHint.hidden, menuHint.textContent];
  console.log(JSON.stringify({ away, home, writes }));
})();
"""
        result = self.run_page_code(script)
        # Nobody listens: the wish is stored all the same, and the hint says so beside the box.
        self.assertEqual(result["away"], [False, "No session is listening. Your choice is kept for the home session.", "Saved.", False])
        self.assertEqual(result["home"], [True, "Saved."])
        self.assertEqual(result["writes"], [["set", "meta/mirror", ["wanted", "wantedAt"], True], ["update", "meta/mirror", ["wanted", "wantedAt"], False]])

    def test_page_session_choice_on_new_work_stream(self):
        page = PAGE.read_text()
        script = self.page_helpers(page) + """
const nodes = {};
document.getElementById = (id) => nodes[id] || (nodes[id] = new FakeNode(id === "nsSession" ? "select" : "div"));
FakeNode.prototype.replaceChildren = function (...n) { this.children = []; this.append(...n); };
Object.defineProperty(FakeNode.prototype, "dataset", { get() { return this._dataset || (this._dataset = {}); } });
// A select's value as a browser gives it: the chosen option's value, else the first option's, else "".
const select = document.getElementById("nsSession");
Object.defineProperty(select, "value", { get() { const values = this.children.map(o => o.value); return values.includes(this.chosen) ? this.chosen : values.length ? values[0] : ""; }, set(v) { this.chosen = v; } });
const state = { streams: [] };
let listening = { sessions: [], home: "home" };
""" + "\n".join(page_function(name, page) for name in ["sessionNames", "drawSessionChoice", "newStreamOwner"]) + """
const run = (streams, sessions) => {
  state.streams = streams; listening = { sessions, home: "home" }; drawSessionChoice();
  return { hidden: nodes.nsSessionRow.hidden, options: select.children.map(o => [o.value, textOf(o)]), value: select.value, owner: newStreamOwner() };
};
const alone = run([{ id: "a" }], ["home"]);
const two = run([{ id: "a" }, { id: "b", owner: "zed" }, { id: "c", owner: "old", archived: true }], ["home", "alpha"]);
select.value = "zed"; const chosen = newStreamOwner();
const keptOnRedraw = run([{ id: "a" }, { id: "b", owner: "zed" }, { id: "x" }], ["home", "alpha"]);
select.value = ""; const homeChosen = newStreamOwner();
select.value = "alpha";
const backToOne = run([{ id: "a" }], ["home"]);
console.log(JSON.stringify({ alone, two, chosen, keptOnRedraw: [keptOnRedraw.value, keptOnRedraw.owner], homeChosen, backToOne }));
"""
        result = self.run_page_code(script)
        # One known session: no selector, no owner.
        self.assertEqual(result["alone"], {"hidden": True, "options": [], "value": "", "owner": {}})
        # Two or more: the home session first and chosen (no owner), then the others; an archived card's owner is not
        # a known session.
        self.assertEqual(result["two"], {"hidden": False, "options": [["", "home"], ["alpha", "alpha"], ["zed", "zed"]], "value": "", "owner": {}})
        self.assertEqual(result["chosen"], {"owner": "zed"})
        self.assertEqual(result["keptOnRedraw"], ["zed", {"owner": "zed"}])
        self.assertEqual(result["homeChosen"], {})
        self.assertEqual(result["backToOne"], {"hidden": True, "options": [], "value": "", "owner": {}})
        # The new card takes the owner the form gives, and the form holds the labelled select.
        self.assertIn('updatedAt: at, readAt: at }, newStreamOwner()));', page)
        self.assertIn('<label class="sub" for="nsSession">Session</label>', page)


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

    def test_check_reports_blocks_behind_the_transcript(self):
        self.start_server()
        stamp = "2026-12-08T10:00:00.000Z"
        cards = {"five": {"no": 1, "title": "Five", "state": "running"}, "four": {"no": 2, "title": "Four", "state": "running"},
                 "done": {"no": 3, "title": "Done", "state": "done"}, "parked": parked("Parked", "2099-01-01T08:00:00Z", no=4),
                 "shelved": {"no": 5, "title": "Shelved", "state": "running", "archived": True}, "bare": {"no": 6, "title": "Bare", "state": "idle"}}
        writes = [{"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 6}}]
        for doc_id, data in cards.items():
            writes.append({"op": "set", "collection": "streams", "doc_id": doc_id, "data": dict(data, blocksAt=stamp) if doc_id != "bare" else data})
            count = 4 if doc_id == "four" else 5
            for n in range(count):
                writes.append({"op": "set", "collection": "talk", "doc_id": doc_id + str(n), "data": {"stream": doc_id, "who": "claude", "text": "x", "at": "2026-12-08T10:00:0" + str(n + 1) + "Z"}})
            # Lines that do not count: the person's, and Claude's before the stamp.
            writes.append({"op": "set", "collection": "talk", "doc_id": doc_id + "you", "data": {"stream": doc_id, "who": "you", "text": "x", "at": "2026-12-08T11:00:00Z"}})
            writes.append({"op": "set", "collection": "talk", "doc_id": doc_id + "old", "data": {"stream": doc_id, "who": "claude", "text": "x", "at": "2026-12-08T09:00:00Z"}})
        self.restore_write(*writes)
        findings = [line for line in self.cli("check").stdout.splitlines() if "Updates and findings were" in line]
        # Cards come in id order.
        self.assertEqual(findings, ["W6 Bare: its Updates and findings were last rewritten at never stamped, 6 transcript lines ago. Rewrite them as the current state.",
                                    "W1 Five: its Updates and findings were last rewritten at " + stamp + ", 5 transcript lines ago. Rewrite them as the current state."])

    def test_check_reports_a_parked_card_with_an_open_ask(self):
        self.start_server()
        due = "2099-01-01T08:00:00Z"
        writes = [{"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 4}},
                  {"op": "set", "collection": "streams", "doc_id": "open", "data": parked("Open", due, no=1)},
                  {"op": "set", "collection": "streams", "doc_id": "answered", "data": parked("Answered", due, no=2)},
                  {"op": "set", "collection": "streams", "doc_id": "closed", "data": parked("Closed", due, no=3)},
                  {"op": "set", "collection": "streams", "doc_id": "shelved", "data": parked("Shelved", due, no=4, archived=True)}]
        for doc_id, status in [("open", "open"), ("answered", "answered"), ("closed", "closed"), ("shelved", "open")]:
            writes.append({"op": "set", "collection": "items", "doc_id": "i-" + doc_id, "data": {"stream": doc_id, "status": status}})
        self.restore_write(*writes)
        findings = [line for line in self.cli("check").stdout.splitlines() if "open ask" in line]
        self.assertEqual(findings, ["W1 Open is parked with an open ask. Close it, or take the card out of parking."])
        wrote = [line for line in self.cli("check").stdout.splitlines() if "the person wrote" in line]
        self.assertEqual(wrote, ["W2 Answered is parked and the person wrote on it. Read it, then take the card out of parking or park it again."])

    def test_writes_print_check_findings_for_their_cards(self):
        self.start_server()
        # "mine" is owned by another session: the findings on a write cover the cards it touched, whoever owns them.
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 3}},
                           {"op": "set", "collection": "streams", "doc_id": "mine", "data": {"no": 1, "title": "Mine", "state": "running", "owner": "other"}},
                           {"op": "set", "collection": "streams", "doc_id": "asks", "data": {"no": 2, "title": "Asks", "state": "running"}},
                           {"op": "set", "collection": "streams", "doc_id": "bare", "data": {"title": "No number"}},
                           {"op": "set", "collection": "items", "doc_id": "ask1", "data": {"stream": "asks", "status": "open"}})

        def batch(*writes):
            path = self.project / "writes.json"
            path.write_text(json.dumps(list(writes)))
            return self.cli("batch", str(path))

        # (a) A card set to "you" with no open item: the finding on stderr, stdout the one JSON line as before.
        result = self.cli("update", "streams", "mine", "--data", json.dumps({"state": "you"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [{"id": "mine", "version": 2}])
        self.assertEqual(result.stderr, "Check on what you just wrote:\nW1 Mine waits on the person but has no open item.\n")

        # (b) The card and its open item in one batch: nothing on stderr. The board-wide finding on "bare" is left to check.
        result = batch({"op": "update", "collection": "streams", "doc_id": "mine", "data": {"state": "you", "next": "Pick one"}},
                       {"op": "set", "collection": "items", "doc_id": "pick", "data": {"stream": "mine", "status": "open"}})
        self.assertEqual((result.returncode, len(result.stdout.splitlines()), result.stderr), (0, 2, ""))

        # (c) Closing the last open item of a card in state "you": an items write, the finding names its card.
        result = self.cli("update", "items", "pick", "--data", json.dumps({"status": "closed"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "Check on what you just wrote:\nW1 Mine waits on the person but has no open item.\n")

        # (d) A batch of transcript lines only: nothing on stderr.
        result = batch({"op": "set", "collection": "talk", "doc_id": "t1", "data": {"stream": "mine", "who": "claude", "text": "x"}})
        self.assertEqual((result.returncode, result.stderr), (0, ""))

        # (e) Parking a card that has an open ask.
        result = self.cli("update", "streams", "asks", "--data", json.dumps(parked("Asks", "2099-01-01T08:00:00Z")))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "Check on what you just wrote:\nW2 Asks is parked with an open ask. Close it, or take the card out of parking.\n")

        # check's own output keeps its shape: findings on stdout, then the closing line.
        check = self.cli("check").stdout.splitlines()
        self.assertEqual(check[0], "Card bare has no number.")
        self.assertTrue(check[-1].startswith("Still yours:"))

    def test_check_and_write_findings_for_a_card_back_from_park(self):
        self.start_server()
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 2}})
        for doc_id, no in [("bare", 1), ("told", 2)]:
            self.write({"op": "set", "collection": "streams", "doc_id": doc_id, "data": parked(doc_id.title(), utc_in(3600), no=no)})

        def batch(*writes):
            path = self.project / "writes.json"
            path.write_text(json.dumps(list(writes)))
            return self.cli("batch", str(path))

        # (c) Parked to running without a resume line: named on stderr after the write, and by check.
        result = self.cli("update", "streams", "bare", "--data", json.dumps({"state": "running"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        stamped = self.call("GET", "/api/docs/streams/bare")[1]["data"]["unparkedAt"]
        finding = "W1 Bare left parking at " + stamped + " without a resume line. Add a talk line of kind resume: what it waited on, what happened, where it stands, the next move."
        self.assertEqual(result.stderr, "Check on what you just wrote:\n" + finding + "\n")
        self.assertEqual([line for line in self.cli("check").stdout.splitlines() if "left parking" in line], [finding])

        # (d) The same write with a resume line in the batch, its time written before the server's stamp: no finding.
        result = batch({"op": "update", "collection": "streams", "doc_id": "told", "data": {"state": "running"}},
                       {"op": "set", "collection": "talk", "doc_id": "r1", "data": {"stream": "told", "who": "claude", "kind": "resume", "text": "Back.", "at": utc_in(-1)}})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([line for line in self.cli("check").stdout.splitlines() if "left parking" in line], [finding])

        # A resume line from long before the stamp, or of another kind, does not count.
        self.write({"op": "set", "collection": "talk", "doc_id": "old", "data": {"stream": "bare", "who": "claude", "kind": "resume", "text": "x", "at": "2026-01-01T00:00:00Z"}},
                   {"op": "set", "collection": "talk", "doc_id": "upd", "data": {"stream": "bare", "who": "claude", "kind": "update", "text": "x", "at": utc_in(0)}})
        self.assertEqual([line for line in self.cli("check").stdout.splitlines() if "left parking" in line], [finding])
        # A resume line after the stamp clears it.
        self.write({"op": "set", "collection": "talk", "doc_id": "r2", "data": {"stream": "bare", "who": "claude", "kind": "resume", "text": "Back.", "at": utc_in(0)}})
        self.assertEqual([line for line in self.cli("check").stdout.splitlines() if "left parking" in line], [])

    def test_write_findings_read_nothing_for_talk_only(self):
        writes = [{"op": "set", "collection": "talk", "doc_id": "t1", "data": {"stream": "mine"}}]
        with mock.patch.object(board, "read_board") as read:
            board.print_write_findings(None, writes, [{"id": "t1", "version": 1}])
        read.assert_not_called()

    def test_write_findings_never_fail_the_command(self):
        writes = [{"op": "set", "collection": "streams", "doc_id": "mine", "data": {"state": "you"}}]
        errors = io.StringIO()
        with mock.patch.object(board, "read_board", side_effect=SystemExit("Refused (500)")), contextlib.redirect_stderr(errors):
            board.print_write_findings(None, writes, [{"id": "mine", "version": 2}])
        self.assertEqual(errors.getvalue(), "")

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


def status_line_json(project, session="sess-a", **fields):
    """A status line input shaped as Claude Code sends it, for a session in the given project folder."""
    status = {"session_id": session, "cwd": str(project), "workspace": {"current_dir": str(project), "project_dir": str(project)},
              "model": {"id": "claude-opus-4-5", "display_name": "Opus 4.5"},
              "context_window": {"used_percentage": 42.4},
              "rate_limits": {"five_hour": {"used_percentage": 13, "resets_at": 1796745600}, "seven_day": {"used_percentage": 61.2}}}
    status.update(fields)
    return status


def without_session_id():
    """This environment without CLAUDE_CODE_SESSION_ID, which a session's shell has and a waiter would send."""
    return {key: value for key, value in os.environ.items() if key != "CLAUDE_CODE_SESSION_ID"}


class MetersFeedTest(BoardTest):
    """board_meters.py, as the status line runs it."""

    def meters_dir(self, project=None):
        return (project or self.project) / ".claude" / "board" / "meters"

    def test_writes_only_in_a_project_with_a_board(self):
        written = board_meters.feed(status_line_json(self.project))
        self.assertEqual(written, self.meters_dir() / "sess-a.json")
        no_board = Path(tempfile.mkdtemp(prefix="board-test-"))
        self.assertIsNone(board_meters.feed(status_line_json(no_board)))
        self.assertFalse((no_board / ".claude").exists())
        # workspace.project_dir counts before cwd
        self.assertIsNotNone(board_meters.feed(dict(status_line_json(self.project, "sess-b"), cwd=str(no_board))))
        self.assertTrue((self.meters_dir() / "sess-b.json").exists())

    def test_values_and_reset_time(self):
        before = datetime.now(timezone.utc).replace(microsecond=0)
        meters = json.loads(board_meters.feed(status_line_json(self.project)).read_text())
        at = board.parse_time(meters.pop("at"))
        self.assertEqual(meters, {"session": "sess-a", "ctx": 42.4, "h5": 13, "h5reset": "2026-12-08T16:00:00Z", "d7": 61.2})
        self.assertTrue(before <= at <= datetime.now(timezone.utc))

    def test_null_numbers_and_no_rate_limits(self):
        status = status_line_json(self.project, context_window={"used_percentage": None})
        del status["rate_limits"]
        meters = json.loads(board_meters.feed(status).read_text())
        self.assertEqual({key: meters[key] for key in ("ctx", "h5", "h5reset", "d7")}, {"ctx": None, "h5": None, "h5reset": None, "d7": None})

    def test_garbage_exits_0_silently_and_writes_nothing(self):
        script = SKILL / "board_meters.py"
        for given in ["not json", "[1, 2]", "", json.dumps(status_line_json(self.project, "../escape"))]:
            result = subprocess.run([sys.executable, str(script)], input=given, capture_output=True, text=True, timeout=10)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""), given)
        self.assertFalse(self.meters_dir().exists())
        self.assertFalse((self.project / ".claude" / "escape.json").exists())

    def test_two_sessions_two_files(self):
        board_meters.feed(status_line_json(self.project, "sess-a"))
        board_meters.feed(status_line_json(self.project, "sess-b", context_window={"used_percentage": 7}))
        self.assertEqual(sorted(p.name for p in self.meters_dir().iterdir()), ["sess-a.json", "sess-b.json"])
        self.assertEqual(json.loads((self.meters_dir() / "sess-b.json").read_text())["ctx"], 7)

    def test_a_failed_write_leaves_no_file(self):
        real_replace = board_meters.os.replace

        def broken(*args):
            raise OSError("disk full")
        board_meters.os.replace = broken
        try:
            with self.assertRaises(OSError):
                board_meters.feed(status_line_json(self.project))
        finally:
            board_meters.os.replace = real_replace
        self.assertEqual(list(self.meters_dir().iterdir()), [])


class MetersSetupTest(BoardTest):
    """board.py meters-setup, always with HOME pointed at a temporary folder."""

    def setUp(self):
        super().setUp()
        self.home = Path(tempfile.mkdtemp(prefix="board-home-"))
        self.assertNotEqual(self.home.resolve(), Path.home().resolve())
        self.claude = self.home / ".claude"
        self.settings = self.claude / "settings.json"
        self.folder = self.claude / "river-board"

    def setup_cli(self, *args, answer=None):
        return subprocess.run([sys.executable, str(CLI), "--project", str(self.project), "meters-setup", *args], input=answer,
                              capture_output=True, text=True, timeout=30, env=dict(without_session_id(), HOME=str(self.home)))

    def given_settings(self, text):
        self.claude.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(text)

    def dumped(self, text):
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False) + "\n"

    def backups(self):
        return sorted(self.claude.glob("settings.json.before-river-board-*"))

    def run_status_line(self, status, cwd=None):
        """A draw as Claude Code makes it: the exact command written in settings.json, through sh, with HOME set."""
        command = json.loads(self.settings.read_text())["statusLine"]["command"]
        return subprocess.run(["sh", "-c", command], input=json.dumps(status).encode(), capture_output=True,
                              timeout=10, env=dict(without_session_id(), HOME=str(self.home)), cwd=cwd or self.project)

    def setup_in_process(self, undo, change_to):
        """meters_setup in this process with HOME pointed at the temporary folder. The prompt answers yes, after it has
        changed settings.json to change_to, as a person editing the file meanwhile would."""
        def answer(prompt):
            self.settings.write_text(change_to)
            return "y"
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), mock.patch("builtins.input", answer), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(Path.home(), self.home)
            with self.assertRaises(SystemExit) as stop:
                board.meters_setup(self.project, undo, False)
        return str(stop.exception.code)

    def test_no_settings_file(self):
        result = self.setup_cli("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.settings.read_text()), {"statusLine": {"type": "command", "command": board.OUR_COMMAND}})
        self.assertTrue((self.folder / "board_meters.py").exists() and (self.folder / "statusline.py").exists())
        self.assertFalse((self.folder / "wrapped.json").exists())
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.setup_cli("--undo", "--yes").returncode, 0)
        self.assertEqual(self.settings.read_text(), self.dumped("{}"))

    def test_settings_without_status_line(self):
        original = '{"model": "opus", "permissions": {"allow": ["Bash(ls)"]}, "env": {"A": "1"}}'
        self.given_settings(original)
        result = self.setup_cli("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        after = json.loads(self.settings.read_text())
        self.assertEqual(list(after), ["model", "permissions", "env", "statusLine"])
        self.assertEqual(after["statusLine"], {"type": "command", "command": board.OUR_COMMAND})
        self.assertTrue(self.settings.read_text().endswith("}\n") and '\n  "model": "opus",' in self.settings.read_text())
        self.assertEqual([b.read_text() for b in self.backups()], [original])
        self.assertIn("  from: none", result.stdout)
        self.setup_cli("--undo", "--yes")
        self.assertEqual(self.settings.read_text(), self.dumped(original))

    def test_existing_status_line_is_wrapped_with_its_keys(self):
        original = '{"a": 1, "statusLine": {"type": "command", "command": "echo hi", "padding": 2}, "z": [1, {"b": "é"}]}'
        self.given_settings(original)
        result = self.setup_cli("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        after = json.loads(self.settings.read_text())
        self.assertEqual(list(after), ["a", "statusLine", "z"])
        self.assertEqual(after["statusLine"], {"type": "command", "command": board.OUR_COMMAND, "padding": 2})
        self.assertEqual((after["a"], after["z"]), (1, [1, {"b": "é"}]))
        self.assertEqual(json.loads((self.folder / "wrapped.json").read_text()), {"type": "command", "command": "echo hi", "padding": 2})
        self.assertIn(board.OLD_LINE_NOTE, result.stdout)
        self.assertEqual(len(self.backups()), 1)
        self.setup_cli("--undo", "--yes")
        self.assertEqual(self.settings.read_text(), self.dumped(original))
        self.assertFalse((self.folder / "wrapped.json").exists())
        self.assertTrue((self.folder / "statusline.py").exists())
        # Two runs within a second keep two backups.
        self.assertEqual(len(self.backups()), 2)

    def test_already_set_up_changes_nothing_but_the_scripts(self):
        self.given_settings('{"statusLine": {"type": "command", "command": "echo hi"}}')
        self.setup_cli("--yes")
        settings_before, backups_before = self.settings.read_text(), self.backups()
        (self.folder / "statusline.py").write_text("old")
        again = self.setup_cli("--yes")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("set up already", again.stdout)
        self.assertEqual((self.settings.read_text(), self.backups()), (settings_before, backups_before))
        self.assertEqual((self.folder / "statusline.py").read_text(), board.STATUS_LINE_SCRIPT)
        self.assertEqual(json.loads((self.folder / "wrapped.json").read_text())["command"], "echo hi")

    def test_any_spelling_of_ours_is_never_wrapped(self):
        spellings = ["python3 $HOME/.claude/river-board/statusline.py", "python3 " + str(self.home) + "/.claude/river-board/statusline.py",
                     board.OUR_COMMAND + " | head -1"]
        for command in spellings:
            with self.subTest(command=command):
                original = json.dumps({"statusLine": {"type": "command", "command": command}})
                self.given_settings(original)
                result = self.setup_cli("--yes")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("set up already", result.stdout)
                self.assertEqual(self.settings.read_text(), original)
                self.assertFalse((self.folder / "wrapped.json").exists())
                self.assertEqual(self.run_status_line(status_line_json(self.project)).stdout, b"Opus 4.5 | ctx 42% | 5h 13% | 7d 61%\n")
        # A wrapped.json left from before that names our own script is dropped.
        (self.folder / "wrapped.json").write_text(json.dumps({"type": "command", "command": "python3 ~/.claude/river-board/statusline.py"}))
        result = self.setup_cli("--yes")
        self.assertIn("Dropped " + str(self.folder / "wrapped.json"), result.stdout)
        self.assertFalse((self.folder / "wrapped.json").exists())

    def test_marker_stops_a_wrapper_calling_itself(self):
        self.assertEqual(self.setup_cli("--yes").returncode, 0)
        # Written by hand: the wrapped command calls the wrapper again. Without the marker this never ends.
        (self.folder / "wrapped.json").write_text(json.dumps({"command": "python3 \"$HOME/.claude/river-board/statusline.py\"; printf 'after the inner call'"}))
        result = self.run_status_line(status_line_json(self.project))
        self.assertEqual((result.stdout, result.returncode), (b"after the inner call", 0))
        marked = subprocess.run([sys.executable, str(self.folder / "statusline.py")], input=json.dumps(status_line_json(self.project, "marked")).encode(),
                                capture_output=True, timeout=10, env=dict(without_session_id(), HOME=str(self.home), RIVER_BOARD_STATUSLINE="1"))
        self.assertEqual((marked.stdout, marked.stderr, marked.returncode), (b"", b"", 0))
        self.assertFalse((self.project / ".claude/board/meters/marked.json").exists())

    def test_wrapper_errors_print_nothing_and_no_traceback(self):
        self.assertEqual(self.setup_cli("--yes").returncode, 0)
        for command, code in [("/nonexistent/statusline.sh", 127), ("printf x\u0000y", 1)]:
            with self.subTest(command=command):
                (self.folder / "wrapped.json").write_text(json.dumps({"command": command}))
                result = self.run_status_line(status_line_json(self.project))
                self.assertEqual((result.stdout, result.returncode), (b"", code))
                self.assertNotIn(b"Traceback", result.stderr)

    def test_invalid_json_changes_nothing(self):
        self.given_settings('{"statusLine": ')
        result = self.setup_cli("--yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not a valid JSON object", result.stderr)
        self.assertEqual(self.settings.read_text(), '{"statusLine": ')
        self.assertEqual((self.backups(), self.folder.exists()), ([], False))

    def test_answer_no_changes_nothing(self):
        original = '{"statusLine": {"type": "command", "command": "echo hi"}}'
        self.given_settings(original)
        result = self.setup_cli(answer="n\n")
        self.assertIn("Proceed? [y/N]", result.stdout)
        self.assertIn("Nothing changed.", result.stdout)
        self.assertEqual((self.settings.read_text(), self.backups(), self.folder.exists()), (original, [], False))
        self.assertEqual(self.setup_cli(answer="y\n").returncode, 0)
        changed = self.settings.read_text()
        self.assertIn(board.OUR_COMMAND, changed)
        self.assertIn("Nothing changed.", self.setup_cli("--undo", answer="\n").stdout)
        self.assertEqual(self.settings.read_text(), changed)

    def test_a_change_while_prompting_is_not_lost(self):
        self.given_settings('{"a": 1}')
        self.assertIn("changed while you were answering", self.setup_in_process(False, '{"a": 2}'))
        self.assertEqual((self.settings.read_text(), self.backups(), self.folder.exists()), ('{"a": 2}', [], False))
        self.assertEqual(self.setup_cli("--yes").returncode, 0)
        changed = json.dumps({"a": 3, "statusLine": {"type": "command", "command": board.OUR_COMMAND}})
        self.assertIn("changed while you were answering", self.setup_in_process(True, changed))
        self.assertEqual((self.settings.read_text(), len(self.backups())), (changed, 1))

    def test_read_only_settings_or_folder(self):
        self.given_settings('{"a": 1}')
        for read_only, mode in [(self.settings, 0o444), (self.claude, 0o555)]:
            with self.subTest(path=str(read_only)):
                os.chmod(read_only, mode)
                try:
                    result = self.setup_cli("--yes")
                finally:
                    os.chmod(read_only, 0o755 if read_only.is_dir() else 0o644)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Cannot write " + str(read_only.resolve()) + ": it is read-only. Nothing was changed.", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual((self.settings.read_text(), self.backups(), self.folder.exists()), ('{"a": 1}', [], False))

    def test_linked_settings_stay_linked_with_their_mode(self):
        real = self.home / "dotfiles" / "settings.json"
        real.parent.mkdir()
        real.write_text('{"a": 1}')
        os.chmod(real, 0o600)
        self.claude.mkdir()
        self.settings.symlink_to(real)
        self.assertEqual(self.setup_cli("--yes").returncode, 0)
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(real.read_text())["statusLine"]["command"], board.OUR_COMMAND)
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(real.parent.iterdir()), [real])

    def test_undo_when_not_set_up(self):
        original = '{"statusLine": {"type": "command", "command": "echo hi"}}'
        self.given_settings(original)
        result = self.setup_cli("--undo", "--yes")
        self.assertEqual(result.returncode, 0)
        self.assertIn("not set up", result.stdout)
        self.assertEqual((self.settings.read_text(), self.backups()), (original, []))

    def test_wrapped_status_line_output_unchanged_and_board_fed(self):
        seen = self.home / "seen.json"
        command = "cat > \"$HOME/seen.json\"; printf 'mine:  two  spaces\\nsecond line'; exit 3"
        self.given_settings(json.dumps({"statusLine": {"type": "command", "command": command}}))
        self.assertEqual(self.setup_cli("--yes").returncode, 0)
        status = status_line_json(self.project)
        result = self.run_status_line(status)
        self.assertEqual((result.stdout, result.returncode), (b"mine:  two  spaces\nsecond line", 3))
        self.assertEqual(seen.read_bytes(), json.dumps(status).encode())
        self.assertEqual(json.loads((self.project / ".claude/board/meters/sess-a.json").read_text())["ctx"], 42.4)

    def test_default_line(self):
        self.assertEqual(self.setup_cli("--yes").returncode, 0)
        self.assertEqual(self.run_status_line(status_line_json(self.project)).stdout, b"Opus 4.5 | ctx 42% | 5h 13% | 7d 61%\n")
        partial = status_line_json(self.project, context_window={"used_percentage": None})
        del partial["rate_limits"]
        self.assertEqual(self.run_status_line(partial).stdout, b"Opus 4.5\n")
        self.assertTrue((self.project / ".claude/board/meters/sess-a.json").exists())

    def test_project_settings_note(self):
        (self.project / ".claude" / "settings.local.json").write_text(json.dumps({"statusLine": {"type": "command", "command": "echo project"}}))
        result = self.setup_cli("--yes")
        self.assertIn("Note: " + str(self.project.resolve() / ".claude" / "settings.local.json") + " sets its own statusLine", result.stdout)
        self.assertNotIn("settings.json sets", result.stdout)

    def test_real_payload_end_to_end(self):
        """The real setup, a status line draw through the command written in settings, and the board's server reading it."""
        original = '{"theme": "dark", "statusLine": {"type": "command", "command": "printf \'my own line\'"}}'
        self.given_settings(original)
        setup = self.setup_cli("--yes")
        drawn = self.run_status_line(status_line_json(self.project, "4f6c-real"))
        self.start_server()
        meters = self.call("GET", "/api/meters")[1]
        undo = self.setup_cli("--undo", "--yes")
        print("\nmeters-setup --yes:\n" + setup.stdout + "statusline.py output: " + drawn.stdout.decode() + "\nGET /api/meters: " + json.dumps(meters)
              + "\nmeters-setup --undo --yes:\n" + undo.stdout + "settings.json after undo:\n" + self.settings.read_text())
        self.assertEqual(drawn.stdout, b"my own line")
        self.assertEqual({key: meters[key] for key in ("ctx", "h5", "h5reset", "d7", "ctxSession", "source")},
                         {"ctx": 42.4, "h5": 13, "h5reset": "2026-12-08T16:00:00Z", "d7": 61.2, "ctxSession": "newest", "source": "meters/4f6c-real.json"})
        self.assertEqual(self.settings.read_text(), self.dumped(original))


class MetersServerTest(BoardTest):
    """GET /api/meters."""

    def meters_file(self, name, at, **values):
        folder = self.project / ".claude" / "board" / ("meters" if name != "meters.json" else "")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name if name == "meters.json" else name + ".json")).write_text(json.dumps(dict({"ctx": None, "h5": None, "h5reset": None, "d7": None, "at": at}, **values)))

    def meters(self):
        status, answer = self.call("GET", "/api/meters")
        self.assertEqual(status, 200)
        return answer

    def start_waiter(self, session, claude_id=None):
        env = without_session_id() if claude_id is None else dict(without_session_id(), CLAUDE_CODE_SESSION_ID=claude_id)
        waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", session], stdout=subprocess.PIPE, text=True, env=env)
        self.processes.append(waiter)
        self.assertTrue(wait_until(lambda: session in self.call("GET", "/api/ping")[1]["sessions"], 5), "the waiter did not connect")
        return waiter

    def test_empty_and_one_file(self):
        self.start_server()
        self.assertEqual(self.meters(), {})
        self.meters_file("a", "2026-12-08T10:00:00Z", ctx=30, h5=10, h5reset="2026-12-08T12:00:00Z", d7=20)
        self.assertEqual(self.meters(), {"ctx": 30, "h5": 10, "h5reset": "2026-12-08T12:00:00Z", "d7": 20, "at": "2026-12-08T10:00:00Z",
                                         "ctxAt": "2026-12-08T10:00:00Z", "ctxSession": "newest", "source": "meters/a.json"})

    def test_newest_for_quotas_home_file_for_context(self):
        self.start_server()
        self.meters_file("a", "2026-12-08T10:00:00Z", ctx=30, h5=10, d7=20)
        self.meters_file("b", "2026-12-08T10:05:00Z", ctx=50, h5=11, d7=21)
        self.assertEqual({k: self.meters()[k] for k in ("ctx", "h5", "d7", "at", "ctxSession")}, {"ctx": 50, "h5": 11, "d7": 21, "at": "2026-12-08T10:05:00Z", "ctxSession": "newest"})
        # A waiter with no id, and another session's waiter with id a: still the newest file's context.
        plain = self.start_waiter("home")
        self.start_waiter("other", "a")
        self.assertEqual(self.meters()["ctx"], 50)
        plain.kill()
        plain.wait()
        self.assertTrue(wait_until(lambda: "home" not in self.call("GET", "/api/ping")[1]["sessions"], 15), "the first waiter still counts")
        # The home session's waiter sends id a: the context comes from a's file and its time, the quotas still from the newest.
        self.start_waiter("home", "a")
        self.assertEqual({k: self.meters()[k] for k in ("ctx", "h5", "d7", "at", "ctxAt", "ctxSession", "source")},
                         {"ctx": 30, "h5": 11, "d7": 21, "at": "2026-12-08T10:05:00Z", "ctxAt": "2026-12-08T10:00:00Z", "ctxSession": "home", "source": "meters/a.json"})

    def test_home_id_survives_a_server_restart(self):
        server = self.start_server()
        self.meters_file("a", "2026-12-08T10:00:00Z", ctx=30)
        self.meters_file("b", "2026-12-08T10:05:00Z", ctx=50)
        waiter = self.start_waiter("home", "a")
        waiter.kill()
        waiter.wait()
        server.kill()
        server.wait()
        self.start_server()
        self.assertEqual(self.call("GET", "/api/ping")[1]["waiters"], 0)
        self.assertEqual({k: self.meters()[k] for k in ("ctx", "ctxSession")}, {"ctx": 30, "ctxSession": "home"})

    def test_old_file_counts_and_broken_files_are_skipped(self):
        self.start_server()
        self.meters_file("a", "2026-12-08T10:00:00Z", ctx=30, h5=10, d7=20)
        self.meters_file("meters.json", "2026-12-08T10:10:00Z", ctx=60, h5=12, d7=22)
        (self.project / ".claude/board/meters/broken.json").write_text("{")
        (self.project / ".claude/board/meters/no-time.json").write_text(json.dumps({"ctx": 99, "h5": 99, "d7": 99}))
        (self.project / ".claude/board/meters/text.json").write_text(json.dumps({"ctx": "99", "h5": True, "d7": 99, "at": "2026-12-08T09:00:00Z"}))
        self.assertEqual(self.meters(), {"ctx": 60, "h5": 12, "h5reset": None, "d7": 22, "at": "2026-12-08T10:10:00Z",
                                         "ctxAt": "2026-12-08T10:10:00Z", "ctxSession": "newest", "source": "meters.json"})
        (self.project / ".claude/board/meters.json").unlink()
        (self.project / ".claude/board/meters/a.json").unlink()
        # Never a number from a value that is not one.
        self.assertEqual({k: self.meters()[k] for k in ("ctx", "h5", "d7")}, {"ctx": None, "h5": None, "d7": 99})

    def test_auth_as_other_reads(self):
        self.start_server()
        for token in ["wrong", ""]:
            self.assertEqual(self.call("GET", "/api/meters", token=token)[0], 403)
        self.assertEqual(self.call("GET", "/api/meters", headers={"Origin": "http://localhost:3000"})[0], 403)
        self.assertTrue(self.call("GET", "/api/ping")[1]["board"].endswith("skills/board/board.py"))


class CompactWakeTest(BoardTest):
    """The page's Compact button wakes the home session's waiter."""

    def start_waiter(self, session):
        waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", session], stdout=subprocess.PIPE, text=True, env=without_session_id())
        self.processes.append(waiter)
        self.assertTrue(wait_until(lambda: session in self.call("GET", "/api/ping")[1]["sessions"], 5), "the waiter did not connect")
        return waiter

    @unittest.skipUnless(NODE, "needs node to run the page's code")
    def test_a_click_ends_the_home_waiter_only(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                   {"op": "set", "collection": "meta", "doc_id": "compact", "data": {"request": 4, "handled": 4, "state": "ready", "note": "earlier"}})
        home, other = self.start_waiter("home"), self.start_waiter("other")
        # The page's own click handler, through the stand-in, against this server.
        script = PageCodeTest.NODE_PRELUDE + """
globalThis.fetch = (path, options) => realFetch(base + path, options);
eval(fs.readFileSync(standInPath, "utf8"));
(async () => {
  const state = { db: await window.claude.use("db") };
  eval(""" + json.dumps(page_function("counter") + "\n" + page_function("requestCompact")) + """);
  const button = { disabled: false, textContent: "Compact" };
  await requestCompact(button);
  console.log(JSON.stringify({ label: button.textContent, disabled: button.disabled }));
})();
"""
        self.assertEqual(self.run_node(script), {"label": "Preparing…", "disabled": True})
        compact = self.call("GET", "/api/docs/meta/compact")[1]["data"]
        self.assertEqual((compact["request"], compact["handled"]), (5, 4))
        output, _ = home.communicate(timeout=10)
        self.assertEqual(home.returncode, 0)
        self.assertEqual(output.splitlines(), ["A compact is requested. echoReplies: off.", json.dumps({"compact": True, "request": 5, "requestedAt": compact["requestedAt"]})])
        time.sleep(1)
        self.assertIsNone(other.poll(), "another session's waiter woke for the compact request")

    def test_handled_or_old_requests_keep_waiting_and_status_says_so(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "compact", "data": {"request": 2, "requestedAt": utc_in(-60), "handled": 2, "handledAt": utc_in(-30), "state": "ready"}})
        waiter = self.start_waiter("home")
        time.sleep(1.5)
        self.assertIsNone(waiter.poll(), "the waiter woke for a request already handled")
        self.assertNotIn("compact", self.cli("status").stdout)
        # An open request older than 30 minutes is dropped, not acted on.
        old = utc_in(-31 * 60)
        self.write({"op": "update", "collection": "meta", "doc_id": "compact", "data": {"request": 3, "requestedAt": old}})
        time.sleep(1.5)
        self.assertIsNone(waiter.poll(), "the waiter woke for an old request")
        self.assertIn("An old compact request was dropped (request 3, " + old + "). Do not act on it.", self.cli("status").stdout)
        fresh = utc_in(0)
        self.write({"op": "update", "collection": "meta", "doc_id": "compact", "data": {"request": 4, "requestedAt": fresh}})
        self.assertIn("A compact is requested (request 4, since " + fresh + ").", self.cli("status").stdout)
        self.assertNotIn("compact", self.cli("status", "--session", "other").stdout)
        self.assertEqual(waiter.wait(timeout=10), 0)


class MirrorWakeTest(BoardTest):
    """The cog's read-only copy box wakes the home session's waiter."""

    start_waiter = CompactWakeTest.start_waiter

    def test_a_request_ends_the_home_waiter_only(self):
        self.start_server()
        home, other = self.start_waiter("home"), self.start_waiter("other")
        self.write({"op": "set", "collection": "meta", "doc_id": "mirror", "data": {"wanted": True, "wantedAt": utc_in(0)}})
        output, _ = home.communicate(timeout=10)
        self.assertEqual(home.returncode, 0)
        self.assertEqual(output.splitlines(), ["The mirror is requested. echoReplies: off."])
        time.sleep(1)
        self.assertIsNone(other.poll(), "another session's waiter woke for the mirror request")
        self.assertIn("other", self.call("GET", "/api/ping")[1]["sessions"], "the other waiter no longer listens")

    def test_switch_off_wakes_and_a_handled_wish_does_not(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "mirror", "data": {"wanted": True, "state": "published", "handledWanted": True}})
        waiter = self.start_waiter("home")  # returns once the server lists the waiter's session
        time.sleep(1.5)
        self.assertIsNone(waiter.poll(), "the waiter woke for a wish already handled")
        self.assertIn("home", self.call("GET", "/api/ping")[1]["sessions"], "the waiter no longer listens")
        self.write({"op": "update", "collection": "meta", "doc_id": "mirror", "data": {"wanted": False, "wantedAt": utc_in(0)}})
        output, _ = waiter.communicate(timeout=10)
        self.assertEqual(output.splitlines(), ["The mirror is switched off. echoReplies: off."])
        # The session handled the switch-off: the next waiter keeps waiting.
        self.write({"op": "update", "collection": "meta", "doc_id": "mirror", "data": {"state": "off", "handledWanted": False}})
        again = self.start_waiter("home")
        time.sleep(1.5)
        self.assertIsNone(again.poll(), "the waiter woke after handledWanted matched")
        self.assertIn("home", self.call("GET", "/api/ping")[1]["sessions"], "the waiter no longer listens")


class JoinTest(BoardTest):
    """The registry of boards, board.py boards and join, and a folder that works on another folder's board."""

    def local_board(self, title, session):
        folder = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        (folder / ".claude").mkdir()
        (folder / ".claude" / "board.json").write_text(json.dumps({"mode": "local", "title": title, "session": session}))
        return folder

    def cli_in(self, folder, *args, timeout=30):
        return subprocess.run([sys.executable, str(CLI), "--project", str(folder), *args], capture_output=True, text=True, timeout=timeout)

    def registry_files(self):
        return sorted((self.board_home / "boards").glob("*.json"))

    def test_server_lists_its_board_in_the_registry(self):
        self.start_server()
        files = self.registry_files()
        self.assertEqual(len(files), 1)
        entry = json.loads(files[0].read_text())
        self.assertEqual(sorted(entry), ["project", "session", "startedAt", "title"])
        self.assertEqual((entry["project"], entry["title"], entry["session"]), (str(self.project.resolve()), "Test", "home"))
        self.assertIsNotNone(board.parse_time(entry["startedAt"]))
        self.assertNotIn(self.info["token"], files[0].read_text())

    def test_boards_lists_the_other_boards_and_starts_no_server(self):
        self.start_server()
        resting = self.local_board("Resting", "rest-home")
        board_server.register(resting, resting / ".claude" / "board.json")
        gone = self.local_board("Gone", "gone-home")
        board_server.register(gone, gone / ".claude" / "board.json")
        (gone / ".claude" / "board.json").unlink()
        # Title and session are read from the pointer, not from the registry entry.
        (resting / ".claude" / "board.json").write_text(json.dumps({"mode": "local", "title": "Resting, renamed", "session": "rest-home"}))
        self.assertEqual(len(self.registry_files()), 3)

        listed = self.cli("boards")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual([json.loads(line) for line in listed.stdout.splitlines()],
                         [{"project": str(resting), "title": "Resting, renamed", "session": "rest-home", "running": False}])
        self.assertEqual(len(self.registry_files()), 2, "the entry of the folder that lost its pointer was not removed")

        from_resting = [json.loads(line) for line in self.cli_in(resting, "boards").stdout.splitlines()]
        self.assertEqual(from_resting, [{"project": str(self.project.resolve()), "title": "Test", "session": "home", "running": True}])
        for folder in (resting, gone):
            self.assertFalse((folder / ".claude" / "board" / "server.json").exists(), "boards started a server")

    def test_join_writes_the_pointer_and_refuses_four_cases(self):
        home = self.project.resolve()
        joining = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        pointer = joining / ".claude" / "board.json"
        no_board = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        has_pointer = self.local_board("Own", "own-home")
        own_pointer = (has_pointer / ".claude" / "board.json").read_text()

        refusals = [(has_pointer, (str(home), "--session", "side"), "has a .claude/board.json already"),
                    (joining, (str(no_board), "--session", "side"), "has no local board to join"),
                    (joining, (str(joining), "--session", "side"), "cannot join its own board"),
                    (joining, (str(home), "--session", " "), "Give this session a name"),
                    (joining, (str(home), "--session", "home"), "home is the home session of that board")]
        for folder, args, reason in refusals:
            with self.subTest(reason=reason):
                refused = self.cli_in(folder, "join", *args)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(reason, refused.stderr)
        self.assertFalse(pointer.exists())
        self.assertFalse((no_board / ".claude").exists())
        self.assertEqual((has_pointer / ".claude" / "board.json").read_text(), own_pointer)

        joined = self.cli_in(joining, "join", str(home), "--session", "side")
        self.assertEqual(joined.returncode, 0, joined.stderr)
        self.assertEqual(json.loads(pointer.read_text()), {"mode": "joined", "board": str(home), "session": "side"})
        self.assertFalse((home / ".claude" / "board" / "server.json").exists(), "join started a server")

    def test_a_joined_folder_works_on_the_home_board(self):
        self.start_server()
        home = self.project.resolve()
        joining = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        self.assertEqual(self.cli_in(joining, "join", str(home), "--session", "side").returncode, 0)

        made = self.cli_in(joining, "new-card", "side-card", "Side card", "--owner", "side")
        self.assertEqual(json.loads(made.stdout), {"id": "side-card", "no": 1}, made.stderr)
        self.assertTrue((home / ".claude" / "board" / "data" / "streams" / "side-card.json").exists())
        self.assertEqual(json.loads(self.cli_in(joining, "get", "streams", "side-card").stdout)["data"]["owner"], "side")
        self.write({"op": "set", "collection": "streams", "doc_id": "home-card", "data": {"no": 2, "title": "Home card", "state": "idle", "updatedAt": utc_in(0)}},
                   {"op": "set", "collection": "items", "doc_id": "ask-side", "data": {"stream": "side-card", "status": "open", "askedBy": "claude"}},
                   {"op": "set", "collection": "items", "doc_id": "ask-home", "data": {"stream": "home-card", "status": "open", "askedBy": "claude"}})

        side_status = self.cli_in(joining, "status").stdout
        self.assertIn("session side: 1 open cards", side_status)
        self.assertIn("W1 Side card: idle, 1 open, 0 answered", side_status)
        self.assertNotIn("Home card", side_status)
        self.assertNotIn("Side card", self.cli("status").stdout)

        side_waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(joining), "wait", "--session", "side"], stdout=subprocess.PIPE, text=True)
        home_waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(home), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes += [side_waiter, home_waiter]
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["sessions"] == ["home", "side"], 5), "the waiters did not connect")
        self.write({"op": "update", "collection": "items", "doc_id": "ask-side", "data": {"status": "answered", "reply": "go", "repliedAt": utc_in(0)}})
        output, _ = side_waiter.communicate(timeout=10)
        self.assertEqual(side_waiter.returncode, 0)
        self.assertIn('"item": "ask-side"', output)
        time.sleep(1)
        self.assertIsNone(home_waiter.poll(), "the home session's waiter woke for a reply on the joined session's card")
        self.assertFalse((joining / ".claude" / "board").exists(), "a command in the joined folder wrote board files there")

        (home / ".claude" / "board.json").unlink()
        gone = self.cli_in(joining, "status")
        self.assertNotEqual(gone.returncode, 0)
        self.assertEqual(gone.stderr.strip(), "The board this folder joined (" + str(home) + ") is gone. Delete .claude/board.json here to open a new board.")

    def test_a_joined_waiter_exits_when_the_home_board_is_gone(self):
        for removed in ("pointer", "folder"):
            with self.subTest(removed=removed):
                home = self.local_board("Home", "alpha")
                joining = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
                self.assertEqual(self.cli_in(joining, "join", str(home), "--session", "beta").returncode, 0)
                self.assertEqual(self.cli_in(home, "list", "meta").returncode, 0)
                server = json.loads((home / ".claude" / "board" / "server.json").read_text())
                self.addCleanup(lambda pid=server["pid"]: subprocess.run(["kill", str(pid)], capture_output=True))
                waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(joining), "wait", "--session", "beta"],
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.processes.append(waiter)
                self.assertTrue(wait_until(lambda: (board.ping(server) or {}).get("waiters") == 1, 5), "the waiter did not connect")

                if removed == "pointer":
                    (home / ".claude" / "board.json").unlink()
                else:
                    shutil.rmtree(home)
                os.kill(server["pid"], signal.SIGTERM)
                _, errors = waiter.communicate(timeout=15)
                self.assertNotEqual(waiter.returncode, 0)
                self.assertIn("The board this folder joined (" + str(home) + ") is gone.", errors)
                if removed == "pointer":
                    # The data folder stays. A new server would have rewritten server.json with its own pid.
                    self.assertEqual(json.loads((home / ".claude" / "board" / "server.json").read_text())["pid"], server["pid"], "the waiter started a new server")
                    self.assertIsNone(board.ping(server))
                else:
                    self.assertFalse(home.exists(), "the waiter brought the home folder back")

    def test_a_join_of_a_joined_folder_says_so(self):
        home = self.project.resolve()
        middle = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        self.assertEqual(self.cli_in(middle, "join", str(home), "--session", "beta").returncode, 0)
        last = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        (last / ".claude").mkdir()
        (last / ".claude" / "board.json").write_text(json.dumps({"mode": "joined", "board": str(middle), "session": "gamma"}))
        result = self.cli_in(last, "status")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.strip(), "The board this folder joined (" + str(middle) + ") is itself joined to another board. Write the home board's folder as \"board\" in .claude/board.json here.")
        self.assertFalse((home / ".claude" / "board").exists(), "a server was started")

    def test_boards_lists_past_broken_files(self):
        empty_server = self.local_board("Empty server file", "one")
        list_server = self.local_board("List server file", "two")
        list_pointer = self.local_board("List pointer", "three")
        for folder, text in ((empty_server, "{}"), (list_server, "[]")):
            (folder / ".claude" / "board").mkdir()
            (folder / ".claude" / "board" / "server.json").write_text(text)
        (list_pointer / ".claude" / "board.json").write_text("[]")
        for folder in (empty_server, list_server, list_pointer):
            board_server.register(folder, folder / ".claude" / "board.json")

        listed = self.cli("boards")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        expected = sorted([{"project": str(empty_server), "title": "Empty server file", "session": "one", "running": False},
                           {"project": str(list_server), "title": "List server file", "session": "two", "running": False}], key=lambda entry: entry["project"])
        self.assertEqual([json.loads(line) for line in listed.stdout.splitlines()], expected)
        self.assertEqual(len(self.registry_files()), 2, "the entry whose pointer is not an object was not removed")

    def test_a_folder_under_two_spellings_is_listed_once(self):
        home = self.project.resolve()
        other_case = home.parent / home.name.swapcase()
        if not other_case.exists():
            self.skipTest("the temp file system is case-sensitive")
        other = self.local_board("Other", "other-home")
        for folder in (home, other_case, other):
            board_server.register(folder, home / ".claude" / "board.json")
        board_server.register(other.parent / other.name.swapcase(), other / ".claude" / "board.json")
        self.assertEqual(len(self.registry_files()), 4)

        from_home = [json.loads(line)["project"] for line in self.cli("boards").stdout.splitlines()]
        self.assertEqual(len(from_home), 1)
        self.assertTrue(os.path.samefile(from_home[0], other))
        from_other = [json.loads(line)["project"] for line in self.cli_in(other, "boards").stdout.splitlines()]
        self.assertEqual(from_other, [min(str(home), str(other_case))])


if __name__ == "__main__":
    unittest.main()
