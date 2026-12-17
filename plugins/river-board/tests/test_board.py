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
import re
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


# The page's helpers that decide a card's session and draw its session chip.
SESSION_FUNCTIONS = ["cardSession", "sessionNames", "sessionLabels", "sessionLabel", "ownerChip", "waits", "isBusy", "notListening", "notListeningTip"]
# The state the page's notListening reads: the minute, the time the page opened, and when each session's waiter left.
LISTENING_CONSTS = ("const NOT_LISTENING_AFTER_MS", "const BUSY_AWAY_MS", "const pageOpenedAt", "const leftAt")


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

    def test_card_order_holds_only_ids(self):
        """meta/order, the page's manual order of the cards, takes `ids`, a list of card ids, and nothing else."""
        self.start_server()
        order = {"op": "set", "collection": "meta", "doc_id": "order", "data": {"ids": ["b", "a"]}}
        self.assertEqual(self.write(order)[0], 200)
        self.assertEqual(self.write(dict(order, data={"ids": []}))[0], 200)
        self.assertEqual(self.write(dict(order, data={"ids": ["b", "a"]}))[0], 200)
        for data in [{"ids": "b,a"}, {"ids": ["b", 1]}, {"ids": ["b"], "by": "you"}, {}]:
            status, answer = self.write(dict(order, data=data))
            self.assertEqual((status, answer), (400, {"error": "meta/order holds only ids, a list of card ids"}), data)
        # An update is checked after the merge, so it cannot add a field either.
        self.assertEqual(self.write({"op": "update", "collection": "meta", "doc_id": "order", "data": {"by": "you"}})[0], 400)
        self.assertEqual(self.call("GET", "/api/docs/meta/order")[1]["data"], {"ids": ["b", "a"]})
        # The other meta documents keep their own fields.
        self.assertEqual(self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "T", "ids": 3}})[0], 200)

    def test_session_labels_hold_only_labels(self):
        """meta/sessionLabels, the labels the person gave the session tabs, takes `labels`: session name -> 1 to 20 characters."""
        self.start_server()
        labels = {"op": "set", "collection": "meta", "doc_id": "sessionLabels", "data": {"labels": {"home": "Main", "zed": "x" * 20}}}
        self.assertEqual(self.write(labels)[0], 200)
        self.assertEqual(self.write(dict(labels, data={"labels": {}}))[0], 200)
        self.assertEqual(self.write(dict(labels, data={"labels": {"s%d" % n: "x" for n in range(200)}}))[0], 200)
        self.assertEqual(self.write(dict(labels, data={"labels": {}}))[0], 200)
        refused = (400, {"error": "meta/sessionLabels holds only labels, at most 200 session names each with a label of 1 to 20 characters"})
        for data in [{"labels": {"s%d" % n: "x" for n in range(201)}}, {"labels": {"zed": "x" * 21}}, {"labels": {"zed": ""}}, {"labels": {"zed": 5}}, {"labels": {"zed": None}},
                     {"labels": ["zed"]}, {"labels": "zed"}, {"labels": {"zed": "Z"}, "by": "you"}, {}]:
            self.assertEqual(self.write(dict(labels, data=data)), refused, data)
        # An update is checked after the merge: a bad label cannot slip in beside good ones.
        self.assertEqual(self.write({"op": "update", "collection": "meta", "doc_id": "sessionLabels", "data": {"labels": {"zed": 1}}})[0], 400)
        self.assertEqual(self.call("GET", "/api/docs/meta/sessionLabels")[1]["data"], {"labels": {}})

    def test_the_pages_park_is_accepted_and_one_without_waiting_on_refused(self):
        self.start_server()
        self.write({"op": "set", "collection": "streams", "doc_id": "s1", "data": {"no": 1, "title": "T", "state": "idle"}},
                   {"op": "set", "collection": "streams", "doc_id": "s2", "data": {"no": 2, "title": "T2", "state": "blocked"}})
        at = utc_in(0)
        park = {"state": "parked", "waitingOn": "Dany's numbers", "due": utc_in(86400)[:19] + "Z", "dueHandled": None, "atDue": "ask", "parkedBy": "you",
                "updatedAt": at, "updated": at[5:16].replace("T", " "), "readAt": at}
        note = {"op": "add", "collection": "talk", "data": {"stream": "s1", "item": "", "who": "you", "kind": "note", "text": "Parked from the page.", "at": at}}
        status, _ = self.write({"op": "update", "collection": "streams", "doc_id": "s1", "data": park}, note)
        self.assertEqual(status, 200)
        self.assertEqual(self.call("GET", "/api/docs/streams/s1")[1]["data"], dict(park, no=1, title="T"))
        status, answer = self.write({"op": "update", "collection": "streams", "doc_id": "s2", "data": dict(park, waitingOn=None)}, dict(note, data=dict(note["data"], stream="s2")))
        self.assertEqual(status, 400)
        self.assertIn("a parked card needs waitingOn", answer["error"])
        # The batch is refused whole: the card stays as it was and its note is not written.
        self.assertEqual(self.call("GET", "/api/docs/streams/s2")[1]["data"]["state"], "blocked")
        self.assertEqual([line["data"]["stream"] for line in self.call("GET", "/api/docs/talk")[1]["docs"]], ["s1"])

    def test_one_server_per_project(self):
        self.start_server()
        second = subprocess.run([sys.executable, str(SERVER), "--project", str(self.project)], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("already runs", second.stderr)


class AttachmentTest(BoardTest):
    """Files pasted or dropped into a reply box: POST /api/attach keeps them, GET /api/attachments/<id> serves them."""

    SAMPLES = [("image/png", "shot.png", b"\x89PNG\r\n\x1a\n" + bytes(range(256))),
               ("image/jpeg", "photo.jpeg", b"\xff\xd8\xff\xe0" + bytes(range(200))),
               ("image/gif", "anim.gif", b"GIF89a" + bytes(100)),
               ("image/webp", "pic.webp", b"RIFF\x00\x00\x00\x00WEBPVP8 " + bytes(50)),
               ("application/pdf", "résumé final.pdf", b"%PDF-1.4 tiny"),
               ("text/csv", "rows.csv", b"a,b\n1,2\n"),
               ("application/zip", "bundle.zip", b"PK\x03\x04" + bytes(30)),
               ("", "no type", b"plain bytes")]
    IMAGES = {"image/png", "image/jpeg", "image/gif", "image/webp"}

    def attach(self, body, content_type, name="", token=None, headers=None):
        """A raw upload as the page sends it: the file's bytes as the body, its name percent-encoded in X-File-Name."""
        connection = http.client.HTTPConnection("127.0.0.1", self.info["port"], timeout=30)
        sent = {"X-Board-Token": self.info["token"] if token is None else token, "X-File-Name": quote(name)}
        if content_type:
            sent["Content-Type"] = content_type
        sent.update(headers or {})
        connection.request("POST", "/api/attach", body=body, headers=sent)
        response = connection.getresponse()
        answer = json.loads(response.read() or b"{}")
        connection.close()
        return response.status, answer

    def fetch(self, file_id, token=None):
        """GET an attachment with the token in the query only, as an img tag or a link sends it."""
        connection = http.client.HTTPConnection("127.0.0.1", self.info["port"], timeout=30)
        connection.request("GET", "/api/attachments/" + file_id + "?token=" + quote(self.info["token"] if token is None else token, safe=""))
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, dict(response.getheaders()), body

    def raw_attach(self, declared_length, body):
        """An upload over a bare socket, so the Content-Length can differ from the bytes sent. Returns the status."""
        connection = socket.create_connection(("127.0.0.1", self.info["port"]), timeout=30)
        head = ("POST /api/attach HTTP/1.1\r\nHost: 127.0.0.1:" + str(self.info["port"]) + "\r\nX-Board-Token: " + self.info["token"] +
                "\r\nContent-Type: image/png\r\nContent-Length: " + str(declared_length) + "\r\n\r\n")
        connection.sendall(head.encode() + body)
        connection.shutdown(socket.SHUT_WR)
        status_line = connection.makefile("rb").readline()
        connection.close()
        return int(status_line.split()[1])

    def stored(self):
        folder = self.project / ".claude/board/attachments"
        return sorted(path.name for path in folder.iterdir()) if folder.exists() else []

    def test_every_type_is_stored_and_served_back_byte_equal(self):
        self.start_server()
        for content_type, name, body in self.SAMPLES:
            status, answer = self.attach(body, content_type, name)
            self.assertEqual(status, 200, (content_type, answer))
            self.assertEqual((answer["name"], answer["type"], answer["size"]), (name, content_type or "application/octet-stream", len(body)))
            self.assertRegex(answer["id"], r"^[a-z0-9]{20}(\.[a-z0-9]{1,8})?$")
            self.assertEqual((self.project / ".claude/board/attachments" / answer["id"]).read_bytes(), body)
            status, headers, served = self.fetch(answer["id"])
            self.assertEqual((status, served), (200, body), content_type)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            if content_type in self.IMAGES:
                # Images keep their type's extension and are served inline as that type.
                self.assertTrue(answer["id"].endswith("." + {"image/jpeg": "jpg"}.get(content_type, content_type[6:])), answer["id"])
                self.assertEqual(headers["Content-Type"], content_type)
                self.assertNotIn("Content-Disposition", headers)
            else:
                self.assertEqual((headers["Content-Type"], headers["Content-Disposition"]), ("application/octet-stream", "attachment"))
        ids = self.stored()
        self.assertEqual(len(ids), len(self.SAMPLES))
        self.assertEqual(sorted(i.rsplit(".", 1)[1] for i in ids if "." in i), ["csv", "gif", "jpg", "pdf", "png", "webp", "zip"])
        # A name with a path keeps only its last part.
        self.assertEqual(self.attach(b"x", "text/plain", "../../evil.txt")[1]["name"], "evil.txt")

    def test_html_and_svg_come_back_as_attachments(self):
        self.start_server()
        for content_type, name, body in [("text/html", "page.html", b"<script>fetch('/api/docs/items')</script>"),
                                         ("image/svg+xml", "logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>')]:
            status, answer = self.attach(body, content_type, name)
            self.assertEqual(status, 200)
            status, headers, served = self.fetch(answer["id"])
            self.assertEqual((status, served), (200, body))
            self.assertEqual(headers["Content-Type"], "application/octet-stream", name)
            self.assertEqual(headers["Content-Disposition"], "attachment", name)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff", name)

    def test_size_limit(self):
        self.start_server()
        limit = board_server.MAX_ATTACHMENT
        self.assertEqual(limit, 25 * 1024 * 1024)
        status, answer = self.attach(bytes(limit), "application/octet-stream", "full.bin")
        self.assertEqual((status, answer["size"]), (200, limit))
        self.assertEqual(self.raw_attach(limit + 1, b"\x89PNG"), 413)
        self.assertEqual(len(self.stored()), 1)

    def test_refused_uploads_write_nothing(self):
        self.start_server()
        self.assertEqual(self.raw_attach(1000, b"\x89PNG only part"), 400)   # shorter than its Content-Length
        self.assertEqual(self.attach(b"", "image/png", "empty.png")[0], 400)
        for token in ["", "wrong"]:
            self.assertEqual(self.attach(b"\x89PNG", "image/png", "a.png", token=token)[0], 403)
        self.assertEqual(self.attach(b"\x89PNG", "image/png", "a.png", headers={"Origin": "http://localhost:3000"})[0], 403)
        self.assertEqual(self.stored(), [])

    def test_bad_content_length_is_refused(self):
        self.start_server()
        for path in ["/api/write", "/api/attach"]:
            for length in ["-1", "abc", None]:
                connection = socket.create_connection(("127.0.0.1", self.info["port"]), timeout=5)
                head = "POST " + path + " HTTP/1.1\r\nHost: 127.0.0.1:" + str(self.info["port"]) + "\r\nX-Board-Token: " + self.info["token"] + "\r\nContent-Type: image/png\r\n"
                connection.sendall((head + ("Content-Length: " + length + "\r\n" if length else "") + "\r\n").encode())
                status_line = connection.makefile("rb").readline()   # a server stuck on the read would time out here
                connection.close()
                self.assertIn(b" 400 ", status_line, (path, length))
        self.assertEqual(self.stored(), [])

    def test_only_ids_the_server_gave_are_served(self):
        self.start_server()
        status, answer = self.attach(b"\x89PNG", "image/png", "a.png")
        self.assertEqual(self.fetch(answer["id"], token="")[0], 403)
        self.assertEqual(self.fetch(answer["id"], token="wrong")[0], 403)
        (self.project / ".claude/board/attachments/notes.txt").write_text("not an id the server gave")
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "T"}})
        for bad in ["..%2Fserver.json", "..%2Fdata%2Fmeta%2Fboard.json", "../server.json", "%2E%2E", "notes.txt",
                    answer["id"].upper(), answer["id"] + "%00", "%2Fetc%2Fpasswd"]:
            status, _, body = self.fetch(bad)
            self.assertEqual(status, 404, bad)
            self.assertNotIn(b"token", body)
            self.assertNotIn(b'"title"', body)


class AppTest(BoardTest):
    """The files that let the browser install the page as an app: served without the token, nothing else is."""

    APP_FILES = {"/manifest.webmanifest": "application/manifest+json", "/sw.js": "text/javascript",
                 "/offline.html": "text/html; charset=utf-8", "/icon.svg": "image/svg+xml", "/icon-180.png": "image/png",
                 "/icon-192.png": "image/png", "/icon-512.png": "image/png"}

    def fetch(self, path, host=None, site=None):
        """A GET with no token header at all. Returns the status, the headers and the body."""
        connection = http.client.HTTPConnection("127.0.0.1", self.info["port"], timeout=10)
        headers = {"Host": host or "127.0.0.1:" + str(self.info["port"])}
        if site:
            headers["Sec-Fetch-Site"] = site
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, response.headers, body

    def test_app_files_are_served_without_the_token(self):
        self.start_server()
        for path, kind in self.APP_FILES.items():
            status, headers, body = self.fetch(path)
            self.assertEqual((status, headers["Content-Type"], headers["Cache-Control"]), (200, kind, "no-cache"), path)
            self.assertNotIn(self.info["token"].encode(), body, path)
            if kind == "image/png":
                self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"), path)

        # The manifest names the app after the board's title as the page shows it, "River Board" until one is set.
        manifest = json.loads(self.fetch("/manifest.webmanifest")[2])
        self.assertEqual((manifest["name"], manifest["short_name"]), ("River Board", "River Board"))
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Indigo Board of the week"}})
        manifest = json.loads(self.fetch("/manifest.webmanifest")[2])
        self.assertEqual((manifest["name"], manifest["short_name"]), ("Indigo Board of the week", "Indigo Board"))
        self.assertEqual((manifest["id"], manifest["start_url"], manifest["scope"], manifest["display"]), ("/", "/", "/", "standalone"))
        for icon in manifest["icons"]:
            self.assertEqual(self.fetch(icon["src"])[0], 200, icon["src"])
        self.assertIn("maskable", [icon["purpose"] for icon in manifest["icons"]])

        # The page's head points the browser at them.
        page = self.fetch("/")[2].decode()
        head = page[:page.index("<script>")]
        for tag in ['<link rel="manifest" href="/manifest.webmanifest">', '<link rel="icon" href="/icon.svg" type="image/svg+xml">',
                    '<link rel="apple-touch-icon" href="/icon-180.png">', '<meta name="theme-color" content="#f3f4f7">']:
            self.assertIn(tag, head)

    def test_every_other_path_keeps_the_token_rule(self):
        self.start_server()
        for path in ["/api/ping", "/icon-../board.py", "/board.py", "/board_server.py", "/icon-64.png", "/sw.js/../board.py",
                     "/offline.html/", "/%2Fsw.js", "/server.json", "/api/docs/meta"]:
            status, _, body = self.fetch(path)
            self.assertEqual(status, 403, path)
            self.assertNotIn(b"import", body)
        # With the token, a file name outside the fixed list is still no address.
        for path in ["/board.py", "/icon-../board.py", "/SKILL.md"]:
            self.assertEqual(self.call("GET", path)[0], 404, path)
        # A wrong Host is refused on the token-free paths too.
        for path in self.APP_FILES:
            self.assertEqual(self.fetch(path, host="evil.example:" + str(self.info["port"]))[0], 403, path)

    def test_app_files_are_refused_to_another_site(self):
        self.start_server()
        for path in ["/manifest.webmanifest"] + sorted(self.APP_FILES):
            self.assertEqual(self.fetch(path, site="cross-site")[0], 403, path)
            self.assertEqual(self.fetch(path, site="same-site")[0], 403, path)
            self.assertEqual(self.fetch(path, site="same-origin")[0], 200, path)
            self.assertEqual(self.fetch(path, site="none")[0], 200, path)

    def test_icon_sizes_match_their_names(self):
        for size in [180, 192, 512]:
            data = (SKILL / ("icon-" + str(size) + ".png")).read_bytes()
            # The IHDR chunk follows the 8 byte signature: length, "IHDR", then width and height, 4 bytes each.
            self.assertEqual(data[12:16], b"IHDR")
            self.assertEqual((int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")), (size, size))

    def test_service_worker_keeps_only_the_offline_page(self):
        # The worker's code, without its comment lines.
        worker = "\n".join(line for line in (SKILL / "sw.js").read_text().splitlines() if not line.lstrip().startswith("//"))
        # Every path the worker names is /offline.html: it caches nothing else and never stores the board page.
        self.assertEqual(set(re.findall(r"""["'`](/[^"'`]*)["'`]""", worker)), {"/offline.html"})
        self.assertNotIn("token", worker.lower())
        self.assertNotIn("/api/", worker)
        self.assertNotIn(".put(", worker)
        self.assertIn('event.request.mode !== "navigate"', worker)
        offline = (SKILL / "offline.html").read_text()
        self.assertIn("/river-board:board", offline)
        self.assertIn('fetch("/"', offline)
        self.assertIn("setTimeout(tryAgain, 5000);", offline)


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
  remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
  cloneNode() { const copy = Object.assign(new FakeNode(this.tag), this, { children: [] }); copy.append(...this.children.map(c => c instanceof FakeNode ? c.cloneNode() : c)); return copy; }
}
globalThis.document = { createElement: (tag) => new FakeNode(tag), createDocumentFragment: () => new FakeNode("#fragment"), createTextNode: (text) => String(text) };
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

    def test_page_explain_shows_the_summary_then_the_terms_in_a_remembered_fold(self):
        page = PAGE.read_text()
        remembered = next(line for line in page.splitlines() if line.startswith("let explainTermsOpen = "))
        script = self.page_helpers(page) + "\n".join(page_function(name, page) for name in ["storedOn", "saveOn", "drawExplain"]) + """
const stored = {};
globalThis.localStorage = { getItem: (key) => key in stored ? stored[key] : null, setItem: (key, value) => { stored[key] = String(value); } };
FakeNode.prototype.replaceChildren = function (...nodes) { this.children = []; this.append(...nodes); };
FakeNode.prototype.addEventListener = function (type, handler) { this[type] = handler; };
const body = new FakeNode("div"), ask = new FakeNode("button");
document.getElementById = (id) => ({ explainBody: body, explainAsk: ask })[id];
""" + remembered + """
const answer = { summary: "The gate stopped the change.", cached: false,
  terms: [{ term: "canary", meaning: "A small early run." }, { term: "FMA", meaning: "A failure analysis." }] };
const draw = (terms) => {
  drawExplain({ answer: Object.assign({}, answer, { terms }) });
  const fold = body.children.find(c => c.tag === "details");
  return { parts: body.children.map(c => c.tag + ":" + textOf(c)), label: fold ? textOf(fold.children[0]) : null, open: fold ? fold.open : null, fold };
};
const reload = () => { explainTermsOpen = undefined; """ + remembered.replace("let ", "", 1) + """ };
const first = draw(answer.terms), none = draw([]);
first.fold.open = true; first.fold.toggle();
const reopened = draw(answer.terms);
reload();
const afterReload = draw(answer.terms);
afterReload.fold.open = false; afterReload.fold.toggle();
reload();
const closedAgain = draw(answer.terms);
console.log(JSON.stringify({ first: { parts: first.parts, label: first.label, open: first.open }, none: none.parts,
  reopened: reopened.open, afterReload: afterReload.open === true, closedAgain: closedAgain.open, stored }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["first"], {"parts": ["div:What this says", "p:The gate stopped the change.",
                                                     "details:Terms (2)canaryA small early run.FMAA failure analysis."],
                                           "label": "Terms (2)", "open": False})
        self.assertEqual(result["none"], ["div:What this says", "p:The gate stopped the change."])
        self.assertIs(result["reopened"], True)
        self.assertIs(result["afterReload"], True)
        self.assertIs(result["closedAgain"], False)
        self.assertEqual(result["stored"], {"board-explain-terms": "off"})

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
        consts = [line for line in page.splitlines() if line.startswith(("const STATE_ORDER",) + LISTENING_CONSTS)]
        names = ["isRecurring", "parkedNote", "markParked", "facts", "rankOf", "streamOrder", "archiveOrder", "scrollShift", "chooseAnchor"] + SESSION_FUNCTIONS
        return self.page_helpers() + "let heldRead = null, manualOn = false;\nlet listening = { sessions: [], home: \"home\" };\nconst state = { items: [], reads: [], streams: [] };\nconst editing = new Set();\n" + "\n".join(consts) + "\n" + "\n".join(page_function(name) for name in names) + "\n"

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
                                           "soon", "mid", "lateNew", "noDue", "done"])
        self.assertEqual(result["you"], [["you1Asks", "you3", "you2"]] * 2)
        self.assertEqual(result["running"], [["run2Asks", "run1", "run3"]] * 2)
        # The scroll that puts the card being read back where it was, and none when the card is gone.
        self.assertEqual(result["shift"], [220, -200, 0, 0])
        # The focused card first, then the clicked one (B opened right after "Mark read" in A), then the first open
        # card shown, then the first card shown.
        self.assertEqual(result["anchor"], ["B", "B", "y", "x", None])

    def test_page_orders_parked_cards_by_due_only(self):
        script = self.order_script() + """
Date.now = () => Date.UTC(2026, 11, 16, 12, 0);
// "a" has news (updated after its last read), "b" was read after its last update.
const news = { updatedAt: "2026-12-16T11:00:00Z", readAt: "2026-12-16T10:00:00Z" };
const read = { updatedAt: "2026-12-16T09:00:00Z", readAt: "2026-12-16T10:00:00Z" };
const parked = [
  Object.assign({ id: "a", state: "parked", order: 1, due: "2026-12-21T09:00:00Z" }, news),
  Object.assign({ id: "b", state: "parked", order: 2, due: "2026-12-17T09:00:00Z" }, read),
];
const idle = [
  Object.assign({ id: "c", state: "idle", order: 1 }, read),
  Object.assign({ id: "d", state: "idle", order: 2 }, { updatedAt: "2026-12-16T08:00:00Z", readAt: "2026-12-16T07:00:00Z" }),
];
const ids = (list) => list.sort(streamOrder).map(s => s.id);
console.log(JSON.stringify({ parked: ids(parked), idle: ids(idle) }));
"""
        result = self.run_page_code(script)
        # Parked: the sooner due first, though the later one has the "new" pill.
        self.assertEqual(result["parked"], ["b", "a"])
        # Idle: the card with news first, though it was updated earlier and comes later in the session's order.
        self.assertEqual(result["idle"], ["d", "c"])

    def test_page_scheduled_pill(self):
        page = PAGE.read_text()
        names = [name for name in self.RECURRING_NAMES if name not in ("isRecurring", "scheduleWords", "recurringNote", "markSchedule")]
        script = self.card_script(page) + self.recurring_consts(page) + "\n".join(page_function(name, page) for name in names + ["parkedNote", "markParked"]) + """
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
Date.now = () => Date.UTC(2026, 11, 16, 12, 0);
const pillOf = (s) => { expanded[s.id] = false; return shape(renderStream(s).children[0])[0].slice(0, 3); };
const repeat = { every: "daily", at: "09:00", tz: "UTC" };
const recurring = { id: "r", title: "R", state: "parked", repeat, due: "2026-12-17T09:00:00Z", waitingOn: "the next run", atDue: "check" };
const plain = { id: "p", title: "P", state: "parked", due: "2026-12-18T09:00:00Z", waitingOn: "Eyal's reply", atDue: "ask" };
const recurringRunning = Object.assign({}, recurring, { id: "rr", state: "running" });
state.streams = [recurring, plain, recurringRunning];
const scheduled = pillOf(recurring), parked = pillOf(plain), running = pillOf(recurringRunning);
const archived = pillOf(Object.assign({}, recurring, { id: "ra", archived: true }));
state.items = [{ id: "n1", stream: "r", status: "answered", askedBy: "you", repliedAt: "2026-12-16T11:40:00Z" }];
const replied = pillOf(recurring);
console.log(JSON.stringify({ scheduled, parked, running, archived, replied, storedState: recurring.state }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["scheduled"], ["span", "pill scheduled", "scheduled"])
        self.assertEqual(result["parked"], ["span", "pill parked", "parked"])
        # Only a parked recurring card: one that runs now keeps its state.
        self.assertEqual(result["running"], ["span", "pill running", "running"])
        # An archived recurring card no longer runs: it reads "parked".
        self.assertEqual(result["archived"], ["span", "pill parked", "parked"])
        # A reply waiting for Claude still wins.
        self.assertEqual(result["replied"], ["span", "pill sending", "sent to Claude"])
        # A display only: the stored state stays parked.
        self.assertEqual(result["storedState"], "parked")

    def test_page_puts_the_card_updated_last_first_in_its_group(self):
        script = self.order_script() + """
Date.now = () => Date.UTC(2026, 11, 13, 12, 0);
// All read, none asks: only the update time and the session's order tell them apart.
state.reads = ["older", "newer", "never"].map(id => ({ id, at: ["2026-12-13T11:00:00Z", "x"] }));
const cards = [
  { id: "older", state: "you", order: 1, updatedAt: "2026-12-13T09:00:00Z" },
  { id: "never", state: "you", order: 0 },
  { id: "newer", state: "you", order: 2, updatedAt: "2026-12-13T09:50:00Z" },
];
console.log(JSON.stringify(cards.sort(streamOrder).map(s => s.id)));
"""
        self.assertEqual(self.run_page_code(script), ["newer", "older", "never"])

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
        names = ["richText", "rich", "structured", "inlineText", "codeBox", "copyButton", "pathAtStart", "trimUrl", "webLink",
                 "pathChip", "freshLine", "replyText", "splitChoice", "said", "firstSentence", "endsSentence", "chatOf", "chatLines", "chatStart", "revealLine", "chatLinks", "chatMatches", "chatJump", "jumpInChat", "chatFind"]
        consts = [line for line in page.splitlines() if line.startswith(("const FILE_EXT", "const WORD", "const PATH_START", "const LOG_LINE_MAX", "const CHAT_LAST", "const chats"))]
        return self.page_helpers(page) + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + self.TREE

    def test_page_renders_a_multi_line_paragraph_block_as_structured_text(self):
        """A paragraph block written with line breaks keeps its numbered list and its command box; a one-line
        paragraph block stays a plain paragraph."""
        page = PAGE.read_text()
        script = self.structure_script(page) + page_function("renderBlocks", page) + page_function("blockText", page) + page_function("tableParts", page) + """
const box = renderBlocks([
  { t: "p", v: "Steps:\\n1. commit\\n2. install\\n```\\ngit status\\n```\\nthen wait" },
  { t: "p", v: "one line" },
]);
console.log(JSON.stringify(box.children.map(tree)));
"""
        result = self.run_page_code(script)
        multi, single = result
        self.assertEqual(multi[0], "div.ptext")
        tags = [child[0] if isinstance(child, list) else child for child in multi[1:]]
        self.assertIn("ol", tags)
        self.assertIn("div.codebox", tags)
        self.assertEqual(single, ["p", "one line"])

    def test_page_draws_a_pin_the_way_its_source_is_drawn(self):
        """A pin from a code block is a code box, from its saved type or, on an older pin, from its source block while
        that still holds; a pin from a chat line keeps its structure; a selection stays plain text."""
        page = PAGE.read_text()
        script = self.structure_script(page) + page_function("pinnedBlock", page) + page_function("pinBody", page) + """
const card = { id: "s1", blocks: [{ t: "p", v: "intro" }, { t: "code", v: "# step\\nmake update" }] };
const state = { items: [] };
const draw = (pin, holds) => JSON.stringify(tree(pinBody(card, pin, holds)));
console.log(JSON.stringify({
  saved: draw({ from: "block", block: 0, blockType: "code", text: "# step\\nmake update" }, false),
  older: draw({ from: "block", block: 1, text: "# step\\nmake update" }, true),
  olderGone: draw({ from: "block", block: 1, text: "# step\\nmake update" }, false),
  chat: draw({ from: "talk", talk: "t1", text: "Steps:\\n1. commit\\n2. install" }, true),
  selection: draw({ from: "selection", block: 1, blockType: "code", text: "make update" }, true),
}));
"""
        result = self.run_page_code(script)
        self.assertIn("div.codebox", result["saved"])
        self.assertIn("make update", result["saved"])
        self.assertIn("div.codebox", result["older"])
        self.assertNotIn("div.codebox", result["olderGone"])
        self.assertIn('"ol"', result["chat"])
        self.assertNotIn("div.codebox", result["selection"])
        self.assertIn("make update", result["selection"])

    def test_page_keeps_what_claude_wrote_on_a_settled_item(self):
        """A settled item's text is folded under "What Claude wrote", for the item and for a transcript line about it;
        an item with no text has no fold."""
        page = PAGE.read_text()
        script = self.structure_script(page) + page_function("renderBlocks", page) + page_function("blockText", page) + page_function("tableParts", page) + page_function("fold", page) + page_function("askedFold", page) + """
const openFolds = new Set();
const pinnable = (node) => node;
const item = { id: "i1", stream: "s1", status: "closed", blocks: [{ t: "p", v: "run the update" }, { t: "code", v: "make update" }] };
const shown = askedFold(item, "talk-t1");
console.log(JSON.stringify({ fold: tree(shown), none: askedFold({ id: "i2", stream: "s1", blocks: [] }, "i2"), missing: askedFold(null, "x") }));
"""
        result = self.run_page_code(script)
        self.assertIsNone(result["none"])
        self.assertIsNone(result["missing"])
        text = json.dumps(result["fold"])
        self.assertTrue(result["fold"][0].startswith("details"))
        self.assertIn("What Claude wrote", text)
        self.assertIn("run the update", text)
        self.assertIn("make update", text)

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

    def test_page_reads_bold_headings_tables_and_written_links(self):
        script = self.structure_script() + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("Asia/Jerusalem");
const run = (text) => rendered(structured(text));
// Every link in what was drawn, as [shown text, href, title, target].
const links = (node) => node.tag === "a" ? [[textOf(node), node.href, node.title, node.target]] : (node.children || []).filter(c => typeof c !== "string").flatMap(links);
console.log(JSON.stringify({
  bold: run("a **b** c\\nnext"),
  boldItem: run("- **x** y\\n- z"),
  boldInside: run("**/tmp/a.py at 13:54 UTC**"),
  boldNotInCode: run("`**x**` and **y**\\nnext"),
  boldAcrossLines: run("**a\\nb**"),
  lone: [run("2 ** 3 and a ** b\\nx"), run("**x"), run("** x **")],
  headings: run("# One\\n## Two\\n### Three\\n#### Four\\n##### Five\\n#x"),
  headingEnds: run("para\\n## Head\\n- a\\n- b\\n### **Next** step"),
  headingAlone: run("## Only"),
  hashInCode: [run("```\\n# not a heading\\n```\\nafter"), run("`# x`")],
  table: run("Before\\n| A | B |\\n|---|:---:|\\n| **x** | `y` |\\n| only |\\n| a \\\\| b | c | extra |\\nAfter"),
  noSeparator: run("| A | B |\\n| x | y |"),
  link: [run("see [docs](https://x.io/a)\\nnext"), links(structured("see [docs](https://x.io/a)\\nnext"))],
  parens: [run("[wiki](https://en.wikipedia.org/wiki/Foo_(bar)) after"), links(structured("[wiki](https://en.wikipedia.org/wiki/Foo_(bar)) after"))],
  notWeb: ["[x](javascript:alert(1))", "[x](data:text/html,hi)"].map(text => [run(text), links(structured(text))]),
  linkInBold: run("**see [docs](https://x.io)**"),
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["bold"], [["p", "a ", ["strong", "b"], " c", ["br"], "next"]])
        self.assertEqual(result["boldItem"], [["ul", ["li", ["strong", "x"], " y"], ["li", "z"]]])
        # The inside of bold still reads paths and times.
        self.assertEqual(result["boldInside"], [["strong", ["span.pathchip", ["code", "/tmp/a.py"], ["button", "Copy path"]], " at ", ["span.ztime", "15:54 GMT+2"]]])
        self.assertEqual(result["boldNotInCode"], [["p", ["code.inline", "**x**"], " and ", ["strong", "y"], ["br"], "next"]])
        self.assertEqual(result["boldAcrossLines"], [["p", "**a", ["br"], "b**"]])
        self.assertEqual(result["lone"], [[["p", "2 ** 3 and a ** b", ["br"], "x"]], ["**x"], ["** x **"]])
        self.assertEqual(result["headings"], [["h4.texthead", "One"], ["h4.texthead", "Two"], ["h5.texthead", "Three"],
                                              ["h5.texthead", "Four"], ["p", "##### Five", ["br"], "#x"]])
        self.assertEqual(result["headingEnds"], [["p", "para"], ["h4.texthead", "Head"], ["ul", ["li", "a"], ["li", "b"]],
                                                 ["h5.texthead", ["strong", "Next"], " step"]])
        # A text of one line gets the inline marks only.
        self.assertEqual(result["headingAlone"], ["## Only"])
        self.assertEqual(result["hashInCode"], [[["div.codebox", ["pre", "# not a heading"], ["button.small.copy", "Copy"]], ["p", "after"]],
                                                [["code.inline", "# x"]]])
        # Head and body, the alignment row dropped, short rows padded to the widest, an escaped bar kept in its cell.
        self.assertEqual(result["table"], [["p", "Before"],
                                           ["div.tablebox", ["table",
                                                             ["tr", ["th", "A"], ["th", "B"], ["th"]],
                                                             ["tr", ["td", ["strong", "x"]], ["td", ["code.inline", "y"]], ["td"]],
                                                             ["tr", ["td", "only"], ["td"], ["td"]],
                                                             ["tr", ["td", "a | b"], ["td", "c"], ["td", "extra"]]]],
                                           ["p", "After"]])
        self.assertEqual(result["noSeparator"], [["p", "| A | B |", ["br"], "| x | y |"]])
        self.assertEqual(result["link"], [[["p", "see ", ["a", "docs"], ["br"], "next"]], [["docs", "https://x.io/a", "https://x.io/a", "_blank"]]])
        self.assertEqual(result["parens"], [[["a", "wiki"], " after"], [["wiki", "https://en.wikipedia.org/wiki/Foo_(bar)", "https://en.wikipedia.org/wiki/Foo_(bar)", "_blank"]]])
        for (shown, found), written in zip(result["notWeb"], ["[x](javascript:alert(1))", "[x](data:text/html,hi)"]):
            self.assertEqual(shown, [written])
            self.assertEqual(found, [])
        self.assertEqual(result["linkInBold"], [["strong", "see ", ["a", "docs"]]])

    def test_page_bold_reads_like_github_and_stays_quick(self):
        script = self.structure_script() + """
applyZone("UTC");
const run = (text) => rendered(structured(text));
// Milliseconds to draw one line of about 50 KB.
const timed = (line) => { const start = Date.now(); structured(line); return Date.now() - start; };
console.log(JSON.stringify({
  kwargs: run("f(**kwargs) and g(**opts)"),
  inUrl: run("https://example.com/a**b**c"),
  urlInBold: run("**https://x.io/a** next"),
  afterPunct: run("(**x**), **y**."),
  idn: rendered(structured("[shop](https://bücher.example/a)")).map(a => [a[0], a[1]]).concat([structured("[shop](https://bücher.example/a)").children.find(c => c.tag === "a").title]),
  badUrl: run("[a](http://[)"),
  oneLine: [run("# Done"), run("   "), run("| a |"), tree(freshLine({ at: "2026-12-08T10:00:00Z", text: "# Done" })).slice(2)],
  log: ["**Stream:** W32 is done. More", "f(**kwargs) runs. More", "2 ** 3 is 8. More"].map(firstSentence),
  ms: [timed("`c` **a ".repeat(6250)), timed("**a ".repeat(12500)), timed("*".repeat(50000))],
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["kwargs"], ["f(**kwargs) and g(**opts)"])
        # No bold inside a bare web address: it links whole, as before bold was read.
        self.assertEqual(result["inUrl"], [["a", "https://example.com/a**b**c"]])
        self.assertEqual(result["urlInBold"], [["strong", ["a", "https://x.io/a"]], " next"])
        self.assertEqual(result["afterPunct"], ["(", ["strong", "x"], "), ", ["strong", "y"], "."])
        # The title holds the address the link opens, its host in punycode.
        self.assertEqual(result["idn"], [["a", "shop"], "https://xn--bcher-kva.example/a"])
        self.assertEqual(result["badUrl"], ["[a](http://[)"])
        self.assertEqual(result["oneLine"], [["# Done"], ["   "], ["| a |"], [" ", "# Done"]])
        self.assertEqual(result["log"], ["Stream: W32 is done.", "f(**kwargs) runs.", "2 ** 3 is 8."])
        for ms in result["ms"]:
            self.assertLess(ms, 200)

    # A final message as Claude wrote it in the terminal (from the board's turns, names taken out), with a heading and a
    # written link added so that it holds all four marks.
    FINAL_MESSAGE = """## Review of the feedback
**Stream:** W32 Custom evaluation wizard
**Context:** a new note from you with the reviewer's late feedback on the first mocks

Nothing the reviewer asks conflicts in structure with what is built or approved. One wording call is yours (`w32rev1215`).

| Their point | Where we stand | What changes |
|---|---|---|
| Gallery: names that say what is evaluated | One group is "Outcome of the run" | Your call below |
| Step 3: "Eval Name", not "Name" | The box is labelled "Name" | Label it **"Evaluator name"** |
| Attribute filter on nested JSON | A filter takes one flat key (`gen_ai.tool.name`) | Nothing |

**Decision for you: "run" or "trajectory"**
- I recommend "trajectory" everywhere, as the [API document](https://example.com/api(v2)/doc) does.
- Build 2a is unaffected either way."""

    def test_page_final_message_and_chat_search_show_no_raw_marks(self):
        script = self.structure_script() + """
applyZone("UTC");
const drawn = structured(""" + json.dumps(self.FINAL_MESSAGE) + """);
// The chat search reads a line's drawn text less its Copy buttons, as the transcript does.
const line = replyText("", "**Stream:** W32\\n**Reply:** ok, go");
const read = line.cloneNode(true); read.querySelectorAll(".copy").forEach(b => b.remove());
console.log(JSON.stringify({ text: textOf(drawn), tree: rendered(drawn), search: read.textContent }));
"""
        result = self.run_page_code(script)
        for mark in ["**", "|---|", "## ", "](http"]:
            self.assertNotIn(mark, result["text"])
        tags = [part[0] for part in result["tree"]]
        self.assertEqual(tags, ["h4.texthead", "p", "p", "div.tablebox", "p", "ul"])
        self.assertIn("Review of the feedback", result["text"])
        self.assertNotIn("**", result["search"])
        self.assertIn("Stream: W32", result["search"])

    def test_page_chat_search_reads_the_terminal_fold_as_drawn(self):
        """The search finds "foo bar" in a line whose folded terminal text says "**foo** bar"."""
        page = PAGE.read_text()
        script = self.structure_script(page) + "\n".join(page_function(name, page) for name in ["timed", "talkFace", "lineItem", "chatStatus", "unseen", "fold", "turnOf", "cardSession"]) + """
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
applyZone("UTC");
const pinnable = (node) => node, askedFold = () => null, openFolds = new Set();
let listening = { sessions: [], home: "home" };
const waits = (session) => listening.sessions.includes(session);
globalThis.window = globalThis; window.board = { turns: true };
let fullOn = true;
const turns = [{ id: "u1", lines: ["t1"], end: "2026-12-08T10:05:00Z", text: "## Result\\n**foo** bar\\n```\\nnpm test\\n```" }];
const fullTextBox = () => el("div"), cardTurns = () => turns;
const state = { items: [], talk: [{ id: "t1", stream: "a", who: "claude", kind: "update", item: "", text: "done", at: "2026-12-08T10:00:00Z" }] };
const found = (find) => { chatOf("a").find = find; talkFace({ id: "a", owner: "zed" }); return chatOf("a").matches.length; };
console.log(JSON.stringify({ plain: found("foo bar"), marks: found("**"), heading: found("## "), copy: found("copy"), code: found("npm test") }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result, {"plain": 1, "marks": 0, "heading": 0, "copy": 0, "code": 1})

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

    def test_page_menu_shows_the_running_servers_version(self):
        script = self.page_helpers() + page_function("showVersion") + """
const menuVersion = { hidden: true, textContent: "" };
const settle = () => new Promise(r => setTimeout(r, 10));
(async () => {
  globalThis.window = { board: { ping: async () => ({ version: "0.22.1" }) } };
  showVersion(); await settle();
  const older = { hidden: menuVersion.hidden, text: menuVersion.textContent };
  globalThis.window = { board: { ping: async () => ({ version: null }) } };
  showVersion(); await settle();
  const unknown = { hidden: menuVersion.hidden, text: menuVersion.textContent };
  globalThis.window = {};
  menuVersion.hidden = true; showVersion(); await settle();
  console.log(JSON.stringify({ older, unknown, noServer: menuVersion.hidden }));
})();
"""
        self.assertEqual(self.run_page_code(script), {"older": {"hidden": False, "text": "river-board 0.22.1"},
                                                      "unknown": {"hidden": True, "text": ""}, "noServer": True})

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
        consts = [line for line in page.splitlines() if line.startswith(("const FIT_STEPS", "const NOBODY_LISTENS", "let mirrorRefused") + LISTENING_CONSTS)]
        names = ["pad", "nextUtc", "untilUtc", "boardMeta", "boardTitle", "lastChange", "drawLastChange", "tick", "placeTools", "fitHeader", "facts",
                 "unseen", "sessionStatus", "cardSession", "renderBar", "waits", "isBusy", "notListening", "notListeningTip", "setAlerts", "mirrorDoc", "mirrorView", "drawMirror"]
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

    def test_page_app_badge_shows_the_need_you_count(self):
        script = self.header_script() + """
top.scrollWidth = top.clientWidth = 1000; title.scrollWidth = title.clientWidth = 200;
const calls = [];
const badging = { setAppBadge: async (n) => { calls.push(n); }, clearAppBadge: async () => { calls.push("clear"); } };
Object.defineProperty(globalThis, "navigator", { value: badging, configurable: true, writable: true });
state.streams = [{ id: "a" }, { id: "b" }, { id: "old", archived: true }];
state.items = [{ id: "i1", stream: "a", status: "open" }, { id: "i2", stream: "b", status: "open" }, { id: "i3", stream: "old", status: "open" }];
renderBar(); const two = calls.slice();
state.items = []; renderBar(); const zero = calls.slice();
// A browser without the Badging API, and one whose calls fail: the title row is still drawn.
globalThis.navigator = {}; state.items = [{ id: "i1", stream: "a", status: "open" }]; renderBar(); const without = document.title;
globalThis.navigator = { setAppBadge: () => Promise.reject(new Error("no")), clearAppBadge: () => Promise.reject(new Error("no")) };
renderBar(); state.items = []; renderBar();
setTimeout(() => console.log(JSON.stringify({ two, zero, without, failed: document.title })), 10);
"""
        result = self.run_page_code(script)
        self.assertEqual(result, {"two": [2], "zero": [2, "clear"], "without": "(1) River Board", "failed": "River Board"})
        # The page registers the service worker only where the browser has one.
        self.assertIn('if (navigator.serviceWorker) navigator.serviceWorker.register("/sw.js").catch(() => {});', PAGE.read_text())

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
        names = ["renderStream", "statePill", "newsPills", "hasNumber", "cardLabel", "numberChip", "markSchedule", "recurringNote", "scheduleWords", "isRecurring", "stamp", "unseen"]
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

    def test_page_card_session_chip(self):
        names = ["renderStream", "statePill", "newsPills", "hasNumber", "cardLabel", "numberChip", "markSchedule", "recurringNote", "scheduleWords", "isRecurring", "stamp", "unseen"]
        script = self.order_script() + "\n".join(page_function(name) for name in names) + """
const expanded = {}, tabs = {}, renaming = {};
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
Object.defineProperty(FakeNode.prototype, "dataset", { get() { return this._dataset || (this._dataset = {}); } });
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
// The session chips in a collapsed card's head, each as [text, title].
const chips = (s) => {
  expanded[s.id] = false;
  const badges = renderStream(s).children[0].children.find(c => c.className === "badges");
  return badges.children.filter(c => c.className === "chip owner").map(c => [textOf(c), c.title || ""]);
};
const home = { id: "h", title: "H", state: "idle" }, homeNamed = { id: "n", title: "N", state: "idle", owner: "home" };
const zed = { id: "z", title: "Z", state: "idle", owner: "zed" };
state.streams = [home, homeNamed]; listening = { sessions: ["home"], home: "home" };
const single = [chips(home), chips(homeNamed)];
state.streams = [home, homeNamed, zed];
const two = [chips(home), chips(homeNamed), chips(zed)];
state.meta = [{ id: "sessionLabels", labels: { home: "Main", zed: "Build" } }];
const labelled = [chips(home), chips(homeNamed), chips(zed)];
console.log(JSON.stringify({ single, two, labelled }));
"""
        result = self.run_page_code(script)
        # One session: no chip on any card, also not on one stored with the home session's name.
        self.assertEqual(result["single"], [[], []])
        # Two sessions: every card has one, a home-named card the home chip.
        self.assertEqual(result["two"], [[["home", ""]], [["home", ""]], [["zed", ""]]])
        # A label shows on the chips, with the session's name as the tooltip.
        self.assertEqual(result["labelled"], [[["Main", "home"]], [["Main", "home"]], [["Build", "zed"]]])

    def test_page_every_card_starts_closed(self):
        names = ["renderStream", "statePill", "newsPills", "hasNumber", "cardLabel", "numberChip", "markSchedule", "recurringNote", "scheduleWords", "isRecurring", "stamp", "unseen"]
        script = self.order_script() + "\n".join(page_function(name) for name in names) + """
const expanded = {}, tabs = {}, renaming = {};
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
Object.defineProperty(FakeNode.prototype, "dataset", { get() { return this._dataset || (this._dataset = {}); } });
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
state.streams = [{ id: "a", title: "A", state: "you", order: 1, updatedAt: "2026-12-08T11:00:00Z" }];
state.items = [{ id: "o1", stream: "a", status: "open" }];
const view = () => { const card = renderStream(state.streams[0]); return { open: card.children[0]["aria-expanded"], parts: card.children.length, pill: shape(card.children[0]).map(c => c[2]).join(" | ") }; };
const closed = view();
expanded.a = false;
console.log(JSON.stringify({ closed, chosenClosed: view() }));
"""
        result = self.run_page_code(script)
        # A card that needs the person, never opened by them, is closed and keeps its pill, as one they closed.
        self.assertEqual(result["closed"]["open"], "false")
        self.assertEqual(result["closed"]["parts"], 1)
        self.assertIn("needs you", result["closed"]["pill"])
        self.assertEqual(result["chosenClosed"], result["closed"])

    def test_page_waiting_pill(self):
        names = ["renderStream", "statePill", "newsPills", "hasNumber", "cardLabel", "numberChip", "markSchedule", "recurringNote", "scheduleWords", "isRecurring", "stamp", "unseen"]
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

    def test_page_updates_side_names_another_sessions_listening(self):
        script = self.structure_script() + "\n".join(page_function(name) for name in ["timed", "updatesFace", "acceptFiles", "pendingFiles", "cardSession"]) + """
applyZone("UTC");
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
const drafts = {};
const render = () => {};
globalThis.window = globalThis;
const pinnable = (node) => node;
const listening = { sessions: ["zed"], home: "home" };
const waits = (session) => listening.sessions.includes(session);
let fullOn = false;
const turnOf = () => null, fullTextBox = () => el("div"), cardTurns = () => [];
const state = { items: [], talk: [] };
const read = { unread: false, readAt: "", rank: 1 };
// The Updates side's session lines, as text.
const waitLines = (s) => updatesFace(s, read).children.filter(c => c.className === "wait").map(textOf);
console.log(JSON.stringify({
  zed: waitLines({ id: "z", title: "Z", state: "idle", owner: "zed" }),
  away: waitLines({ id: "y", title: "Y", state: "idle", owner: "yon" }),
  homeNamed: waitLines({ id: "n", title: "N", state: "idle", owner: "home" }),
  noOwner: waitLines({ id: "h", title: "H", state: "idle" }),
}));
"""
        result = self.run_page_code(script)
        # Another session's card says whether that session listens.
        self.assertEqual(result["zed"], ["Session zed is listening."])
        self.assertEqual(result["away"], ["Session yon reads replies at its next turn."])
        # A home card has no such line, also when it is stored with the home session's name.
        self.assertEqual(result["homeNamed"], [])
        self.assertEqual(result["noOwner"], [])

    def test_page_renders_a_resume_line(self):
        page = PAGE.read_text()
        script = self.structure_script() + "\n".join(page_function(name) for name in ["timed", "updatesFace", "talkFace", "acceptFiles", "pendingFiles", "cardSession"]) + """
Date.now = () => Date.UTC(2026, 11, 8, 12, 0);
applyZone("UTC");
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
const drafts = {};
const render = () => {};
globalThis.window = globalThis;  // no board server here, so the reply box takes no files
const pinnable = (node) => node;
const waits = () => false;
const listening = { sessions: [], home: "home" };
const hostile = "<img src=x onerror=1>";
let fullOn = false;
const turnOf = () => null, fullTextBox = () => el("div"), cardTurns = () => [];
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

    def test_page_layout_choices_are_off_by_default(self):
        page = PAGE.read_text()
        script = """
const stored = {};
globalThis.localStorage = { getItem: (k) => k in stored ? stored[k] : null, setItem: (k, v) => { stored[k] = String(v); } };
""" + page_function("storedOn", page) + page_function("saveOn", page) + """
const keys = ["board-session-tabs", "board-manual-order", "board-pins"];
const first = keys.map(storedOn);
stored["board-pins"] = "yes";
const unknown = storedOn("board-pins");
saveOn("board-pins", true); const on = [storedOn("board-pins"), stored["board-pins"]];
saveOn("board-pins", false); const off = [storedOn("board-pins"), stored["board-pins"]];
console.log(JSON.stringify({ first, unknown, on, off }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result, {"first": [False, False, False], "unknown": False, "on": [True, "on"], "off": [False, "off"]})
        self.assertIn('id="sessionTabsShow"> Group sessions in tabs</label>', page)
        self.assertIn('<label class="check" title="On: cards stay where you put them, and a new card goes to the top. Off: cards are ordered by state and latest change."><input type="checkbox" id="manualShow"> Order cards manually</label>', page)
        self.assertIn('id="pinsShow"> Show pins</label>', page)

    def card_script(self, page):
        """renderStream on an open card, with every face but the note box stood in for, so a test sees the card's
        frame: its head, its tabs and its note box."""
        names = ["renderStream", "statePill", "newsPills", "hasNumber", "cardLabel", "numberChip", "markSchedule", "recurringNote", "scheduleWords", "isRecurring", "stamp", "unseen", "timed", "cardTabs", "noteBox", "remindOffered", "whyNoReminder", "enterSends", "pendingFiles", "acceptFiles", "dragHandle", "pinnable", "sourceKey"]
        return self.order_script() + "\n".join(page_function(name, page) for name in names) + """
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
Object.defineProperty(FakeNode.prototype, "dataset", { get() { return this._dataset || (this._dataset = {}); } });
const expanded = {}, tabs = {}, renaming = {}, drafts = {}, reminding = {}, scheduling = {};
let flipId = "", pinsOn = false;
applyZone("UTC");
globalThis.window = globalThis;  // no board server here, so the note box takes no files
state.talk = []; state.pins = []; state.canWrite = true;
const face = () => el("div", "face");
const updatesFace = face, needsFace = face, talkFace = face, pinsFace = face;
function gripIcon() { return new FakeNode("svg"); }
function pinIcon() { return new FakeNode("svg"); }
function titlePencil() { return new FakeNode("button"); }
function render() {}
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const card = { id: "a", no: 3, title: "A", state: "running", updatedAt: "2026-12-08T11:00:00Z", readAt: "2026-12-08T11:00:00Z" };
state.streams = [card];
const drawn = () => { expanded.a = true; return renderStream(card); };
"""

    def test_page_card_tabs_chat_label_and_pins_switch(self):
        page = PAGE.read_text()
        script = self.card_script(page) + """
state.talk = [{ stream: "a" }, { stream: "a" }, { stream: "b" }]; state.pins = [{ stream: "a" }];
const labels = () => all(drawn()).filter(n => n.className.split(" ")[0] === "tab").map(n => textOf(n));
const pinButtons = () => all(pinnable(el("p", null, "x"), "a", { from: "block", block: 0 }, "x")).filter(n => n.className === "pinbtn").length;
const off = { tabs: labels(), pin: pinButtons() };
tabs.a = "pins"; const offTab = all(drawn()).filter(n => n["aria-selected"] === "true").map(n => textOf(n));
pinsOn = true;
const on = { tabs: labels(), pin: pinButtons() };
console.log(JSON.stringify({ off, offTab, on, storedPins: state.pins.length }));
"""
        result = self.run_page_code(script)
        # Off by default: no Pins tab and no pin control. A card left on its Pins tab shows Updates instead.
        self.assertEqual(result["off"], {"tabs": ["Updates and findings", "Needs you", "Chat2"], "pin": 0})
        self.assertEqual(result["offTab"], ["Updates and findings"])
        # On: both come back, and the stored pin was never touched.
        self.assertEqual(result["on"], {"tabs": ["Updates and findings", "Needs you", "Chat2", "Pins1"], "pin": 1})
        self.assertEqual(result["storedPins"], 1)
        self.assertNotIn('"Transcript"', page)
        self.assertNotIn("talkAll", page)

    def test_page_one_note_box_per_card_on_every_tab(self):
        page = PAGE.read_text()
        script = self.card_script(page) + """
pinsOn = true;
const boxes = {};
for (const key of ["updates", "needs", "talk", "pins"]) {
  tabs.a = key;
  if (key === "needs") drafts["ask:a"].reply = "half a thought";
  const shown = drawn();
  const notes = all(shown).filter(n => n.tag === "textarea");
  boxes[key] = { ids: notes.map(n => n.id), values: notes.map(n => n.value), last: shown.children[shown.children.length - 1].className };
}
// With "Order cards manually": the handle, named after its card, only for a viewer who can write.
manualOn = true;
const grip = all(drawn()).filter(n => n.className === "grip").map(n => n["aria-label"]);
state.canWrite = false;
const readOnly = { grip: all(drawn()).filter(n => n.className === "grip").length, notes: all(drawn()).filter(n => n.tag === "textarea").length };
console.log(JSON.stringify({ boxes, grip, readOnly }));
"""
        result = self.run_page_code(script)
        boxes = result["boxes"]
        # One box per card on each of the four tabs, last on the card, and the draft typed on one tab is kept.
        self.assertEqual(boxes["updates"], {"ids": ["ask-a"], "values": [""], "last": "notebar"})
        for key in ["needs", "talk", "pins"]:
            self.assertEqual(boxes[key], {"ids": ["ask-a"], "values": ["half a thought"], "last": "notebar"}, key)
        self.assertEqual(result["grip"], ["Move W3 A"])
        self.assertEqual(result["readOnly"], {"grip": 0, "notes": 0})

    def test_page_manual_order(self):
        page = PAGE.read_text()
        script = page_function("manualOrder", page) + page_function("placeShown", page) + """
const cards = [{ id: "a", no: 1 }, { id: "b", no: 2 }, { id: "c", no: 3 }, { id: "old", no: 4, updatedAt: "2026-12-01T10:00:00Z" }, { id: "new", no: 6 }];
const ids = (list) => list.map(s => s.id);
console.log(JSON.stringify({
  stored: ids(manualOrder(cards.slice(0, 3), ["c", "a", "b", "gone"])),
  unknownOnTop: ids(manualOrder(cards, ["c", "a", "b"])),
  nothingStored: ids(manualOrder(cards.slice(0, 3), [])),
  // b and d are shown (one session's tab) and swap; a, c and e keep their places.
  shownSwap: placeShown(["a", "b", "c", "d", "e"], ["d", "b"]),
  allShown: placeShown(["a", "b", "c"], ["c", "a", "b"]),
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["stored"], ["c", "a", "b"])
        self.assertEqual(result["unknownOnTop"], ["new", "old", "c", "a", "b"])
        self.assertEqual(result["nothingStored"], ["c", "b", "a"])
        self.assertEqual(result["shownSwap"], ["a", "d", "c", "b", "e"])
        self.assertEqual(result["allShown"], ["c", "a", "b"])

    def test_page_chat_shows_the_last_five_and_a_status(self):
        page = PAGE.read_text()
        script = self.structure_script(page) + "\n".join(page_function(name, page) for name in ["timed", "talkFace", "lineItem", "chatStatus", "unseen", "cardSession"]) + """
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
applyZone("UTC");
const pinnable = (node) => node, askedFold = () => null;
let listening = { sessions: [], home: "home" };
const waits = (session) => listening.sessions.includes(session);
const answered = { status: "answered", repliedAt: "2026-12-08T11:00:00Z" };
const statuses = [chatStatus(answered, false), chatStatus(answered, true), chatStatus(Object.assign({}, answered, { seenAt: "2026-12-08T11:01:00Z" }), false),
  chatStatus(Object.assign({}, answered, { status: "closed" }), true), chatStatus(Object.assign({}, answered, { status: "open", seenAt: "2026-12-08T11:01:00Z" }), true), chatStatus(null, true)];
const state = { items: [
  { id: "i1", stream: "a", askedBy: "claude", status: "answered", repliedAt: "2026-12-08T11:00:00Z" },
  { id: "n1", stream: "a", askedBy: "you", reply: "hello", status: "closed", repliedAt: "2026-12-08T10:00:00Z" },
  { id: "n2", stream: "a", askedBy: "you", reply: "hello", status: "answered", repliedAt: "2026-12-08T11:30:00Z" },
  { id: "x", stream: "b", askedBy: "you", reply: "hello", status: "answered", repliedAt: "2026-12-08T11:40:00Z" },
], talk: [] };
globalThis.window = globalThis;
let fullOn = false;
const turnOf = () => null, fullTextBox = () => el("div"), cardTurns = () => [];
const items = [lineItem({ stream: "a", item: "i1", text: "go" }).id, lineItem({ stream: "a", item: "", text: "hello" }).id, lineItem({ stream: "a", item: "", text: "other" })];
// Thirty lines, the person's newest a note on an item Claude has not read.
for (let n = 0; n < 29; n++) state.talk.push({ id: "t" + n, stream: "a", who: n % 2 ? "you" : "claude", kind: n % 2 ? "reply" : "update", item: n % 2 ? "i1" : "", text: "line " + n, at: "2026-12-08T10:" + String(n).padStart(2, "0") + ":00Z" });
state.talk.push({ id: "t29", stream: "a", who: "you", kind: "note", item: "", text: "hello", at: "2026-12-08T11:30:01Z" });
for (let n = 0; n < 7; n++) state.talk.push({ id: "b" + n, stream: "b", who: "claude", kind: "update", item: "", text: "b line " + n, at: "2026-12-08T10:" + String(n).padStart(2, "0") + ":00Z" });
const shown = (id = "a") => { const face = talkFace({ id, owner: "zed" }), box = face.querySelectorAll(".talk")[0];
  return { lines: box.querySelectorAll(".said").map(n => textOf(n.children[1])), links: face.querySelectorAll(".linkbtn").map(n => textOf(n)).filter(t => t !== "Newest"), waits: box.querySelectorAll(".wait").map(n => textOf(n)) }; };
const away = shown();
listening = { sessions: ["zed"], home: "home" };
const zedListens = shown();
chats.a.first = "t15"; const fifteen = shown();
chats.a.first = "all"; const all = shown();
const otherCard = shown("b");
state.items[2].status = "closed"; chats.a.first = "";
const closed = shown();
// Search: "LINE 1" (case ignored) matches lines 1 and 10 to 19, all hidden behind the last five.
const search = (find, at) => { chats.a.find = find; chats.a.at = at; const face = talkFace({ id: "a", owner: "zed" }), box = face.querySelectorAll(".talk")[0];
  return { count: textOf(face.querySelectorAll(".chatfind")[0].children[1]), hits: box.querySelectorAll(".hit").map(n => textOf(n.children[1])), current: box.querySelectorAll(".current").map(n => textOf(n.children[1])), matches: chats.a.matches.length, total: chats.a.total }; };
const counted = search("LINE 1", -1);
// Enter, as the search box runs it: the newest match, line 19, shown with the lines after it.
const render = () => {}, scrollToTarget = () => {}; document.querySelector = () => null;
const enter = () => { jumpInChat("a", -1); return Object.assign(search("LINE 1", chats.a.at), { first: chats.a.first, lines: talkFace({ id: "a", owner: "zed" }).querySelectorAll(".said").length }); };
const revealed = enter(), older = enter();
jumpInChat("a", 1); const newer = chats.a.matches[chats.a.at];
const none = search("zebra", -1), header = search("update", -1), cleared = search("", -1);
// A new line: with a first line set, or all, the lines above stay; the last five move on.
const addLine = (n) => state.talk.push({ id: "t" + n, stream: "a", who: "claude", kind: "update", item: "", text: "line " + n, at: "2026-12-08T12:" + n + ":00Z" });
addLine(30); const keptFirst = shown();
chats.a.first = "all"; addLine(31); const keptAll = shown();
chats.a.first = ""; addLine(32); const lastFive = shown();
// A code box's Copy button is not text the search reads.
state.talk.push({ id: "b9", stream: "b", who: "claude", kind: "update", item: "", text: ["Run:", "```", "npm test", "```"].join(String.fromCharCode(10)), at: "2026-12-08T10:30:00Z" });
const codeLine = shown("b"); chats.b.find = "copy"; const copyFound = (talkFace({ id: "b", owner: "zed" }), chats.b.matches.length);
chats.b.find = "npm"; const npmFound = (talkFace({ id: "b", owner: "zed" }), chats.b.matches.length); chats.b.find = "";
const copyButtons = talkFace({ id: "b", owner: "zed" }).querySelectorAll(".copy").length;
const shortChat = talkFace({ id: "b", owner: "zed" }).querySelectorAll(".chatfind").length;
state.talk = state.talk.filter(t => t.stream !== "b" || t.id < "b5");
const fiveLines = talkFace({ id: "b", owner: "zed" }).querySelectorAll(".chatfind").length;
const jumps = [chatJump(-1, 4, -1), chatJump(-1, 4, 1), chatJump(3, 4, -1), chatJump(0, 4, -1), chatJump(3, 4, 1)];
const ids = (n) => Array.from({ length: n }, (_, k) => ({ id: "l" + k }));
console.log(JSON.stringify({ statuses, items, away, zedListens, fifteen, all, otherCard, closed, counted, revealed, older, newer, none, header, cleared, keptFirst, keptAll, lastFive, copyFound, npmFound, copyButtons, shortChat, fiveLines, jumps,
  matches: chatMatches(["Alpha one", "beta", "ALPHA two"], "alpha"), blank: chatMatches(["a"], "  "),
  starts: [chatStart(ids(12), ""), chatStart(ids(12), "all"), chatStart(ids(12), "l3"), chatStart(ids(12), "gone"), chatStart(ids(3), "")],
  links: [chatLinks(ids(5), 0), chatLinks(ids(6), 1), chatLinks(ids(12), 7), chatLinks(ids(12), 0), chatLinks(ids(60), 25)] }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["statuses"], ["Waiting for Claude's next turn", "Claude's session is listening", "Claude is working on this", "", "", ""])
        # A line names its item; a note finds the person's latest item on its card with the same text.
        self.assertEqual(result["items"], ["i1", "n2", None])
        # The last five lines, with both links above them, and the status under the person's newest line, by the
        # owner's waiter.
        last_five = ["line 25", "line 26", "line 27", "line 28", "hello"]
        self.assertEqual(result["away"], {"lines": last_five, "links": ["Show 10 earlier", "Show all 30"], "waits": ["Waiting for Claude's next turn"]})
        self.assertEqual(result["zedListens"]["waits"], ["Claude's session is listening"])
        self.assertEqual((len(result["fifteen"]["lines"]), result["fifteen"]["lines"][0]), (15, "line 15"))
        self.assertEqual(result["fifteen"]["links"], ["Show 10 earlier", "Show all 30"])
        self.assertEqual((len(result["all"]["lines"]), result["all"]["links"]), (30, ["Show the last five"]))
        # What a card shows is kept per card: another card still shows its last five.
        self.assertEqual(result["otherCard"]["lines"], ["b line 2", "b line 3", "b line 4", "b line 5", "b line 6"])
        self.assertEqual(result["closed"], {"lines": last_five, "links": ["Show 10 earlier", "Show all 30"], "waits": []})
        # Search: the count of matching lines, marks only on the lines shown, none of them current before a jump.
        self.assertEqual(result["counted"], {"count": "11 matches", "hits": [], "current": [], "matches": 11})
        # The first Enter goes to the newest match (line 19), hidden before, and shows the lines from it on; the next
        # Enter goes to the older line 18, Shift+Enter back to line 19.
        self.assertEqual((result["revealed"]["count"], result["revealed"]["current"]), ("1 of 11 matches", ["line 19"]))
        self.assertEqual((result["revealed"]["first"], result["revealed"]["lines"], len(result["revealed"]["hits"])), ("t19", 11, 1))
        self.assertEqual((result["older"]["count"], result["older"]["current"], result["older"]["first"]), ("2 of 11 matches", ["line 18"], "t18"))
        self.assertEqual(result["newer"], 19)
        self.assertEqual(result["none"]["count"], "No match")
        # The line's header (who, time, kind) is not searched, nor a code box's Copy button.
        self.assertEqual(result["header"]["count"], "No match")
        self.assertEqual((result["copyButtons"], result["copyFound"], result["npmFound"]), (1, 0, 1))
        # A new line keeps the first line shown, or all; under the last five it pushes the oldest out.
        self.assertEqual((len(result["keptFirst"]["lines"]), result["keptFirst"]["lines"][0], result["keptFirst"]["lines"][-1]), (13, "line 18", "line 30"))
        self.assertEqual((len(result["keptAll"]["lines"]), result["keptAll"]["links"]), (32, ["Show the last five"]))
        self.assertEqual(result["lastFive"]["lines"], ["line 28", "hello", "line 30", "line 31", "line 32"])
        self.assertEqual((result["cleared"]["count"], result["cleared"]["hits"]), ("", []))
        self.assertEqual(result["matches"], [0, 2])
        self.assertEqual(result["blank"], [])
        # The search box shows on a chat of more than five lines only.
        self.assertEqual((result["shortChat"], result["fiveLines"]), (1, 0))
        # The first jump lands on the newest match either way; Enter goes older, Shift+Enter newer, both wrap.
        self.assertEqual(result["jumps"], [3, 3, 2, 3, 0])
        self.assertEqual(result["starts"], [7, 0, 3, 7, 0])
        # Five lines or fewer: no link. Fewer than ten hidden: the link names how many and sets the first line.
        self.assertEqual(result["links"], [[], [["Show 1 earlier", "l0"], ["Show all 6", "all"]], [["Show 7 earlier", "l0"], ["Show all 12", "all"]], [["Show the last five", ""]], [["Show 10 earlier", "l15"], ["Show all 60", "all"]]])

    def test_page_tab_change_scrolls_back_when_the_card_no_longer_fills_the_window(self):
        page = PAGE.read_text()
        script = page_function("headScroll", page) + """
// Header bottom 60, window bottom 900.
console.log(JSON.stringify([
  headScroll(-2000, 1400, 60, 900),  // the card still reaches below the window: no scroll
  headScroll(-2000, 900, 60, 900),   // it ends exactly at the window's bottom: no scroll
  headScroll(-2000, 500, 60, 900),   // it ends mid-window: back up until its bottom is at the window's bottom
  headScroll(-200, 300, 60, 900),    // a short card: back up until its top is under the header
  headScroll(-2000, -900, 60, 900),  // the whole card is above the window
  headScroll(300, 420, 0, 900),      // a short card whose top is in view: no scroll
]));
"""
        self.assertEqual(self.run_page_code(script), [0, 0, -400, -260, -1800, 0])

    def test_page_order_and_tab_edge_cases(self):
        page = PAGE.read_text()
        names = ["storedOn", "saveOn", "storedOrder", "manualOrder", "liveOrder", "placeShown", "moveCards", "saveOrder", "sessionNames", "cardSession", "tabSessions", "chosenSession"]
        script = "\n".join(page_function(name, page) for name in names) + """
const stored = {};
globalThis.localStorage = { getItem: (k) => k in stored ? stored[k] : null, setItem: (k, v) => { stored[k] = String(v); } };
const streamOrder = (a, b) => a.id.localeCompare(b.id);
const state = { meta: [], streams: [], error: "" };
let manualOn = true, sessionTabsOn = true, renders = 0;
const manualShow = { checked: true };
function render() { renders++; }
globalThis.setTimeout = () => {};
(async () => {
  // A drag drops with a card archived meanwhile (x) still in the page.
  const writes = [];
  state.db = { doc: () => ({ set: async (data) => { writes.push(data.ids); } }) };
  state.streams = [{ id: "a" }, { id: "b" }, { id: "c" }, { id: "x", archived: true }];
  state.meta = [{ id: "order", ids: ["a", "b", "c", "x"] }];
  moveCards(["b", "x", "a", "c"]);
  await new Promise(r => queueMicrotask(r));
  const stale = writes[0];
  // The first order write is refused: manual order goes off again.
  stored["board-manual-order"] = "on"; state.meta = [];
  state.db = { doc: () => ({ set: async () => { throw new Error("no"); } }) };
  await saveOrder(["c", "b", "a"]);
  const firstRefused = { manualOn, box: manualShow.checked, stored: stored["board-manual-order"], order: state.meta, error: state.error };
  // A refusal with an order stored before keeps manual order on.
  manualOn = true; manualShow.checked = true; state.meta = [{ id: "order", ids: ["a", "b", "c"] }];
  await saveOrder(["c", "b", "a"]);
  const laterRefused = { manualOn, order: state.meta[0].ids, error: state.error };
  // The home tab chosen before the server named the home session stays chosen once it has.
  globalThis.listening = { sessions: [], home: "" };
  state.streams = [{ id: "h" }, { id: "z", owner: "zed" }];
  stored["board-session-tab"] = "";
  const beforeNamed = chosenSession();
  globalThis.listening = { sessions: [], home: "home" };
  const afterNamed = chosenSession();
  stored["board-session-tab"] = "gone";
  const unknown = chosenSession();
  console.log(JSON.stringify({ stale, firstRefused, laterRefused, beforeNamed, afterNamed, unknown }));
})();
"""
        result = self.run_page_code(script)
        # Every live card stays, and the archived one is not written.
        self.assertEqual(result["stale"], ["b", "a", "c"])
        self.assertEqual(result["firstRefused"], {"manualOn": False, "box": False, "stored": "off", "order": [],
            "error": "Could not save the order of the cards: no. Order cards manually is off again, and the cards are back in their places."})
        self.assertEqual(result["laterRefused"], {"manualOn": True, "order": ["a", "b", "c"], "error": "Could not save the order of the cards: no. The cards are back in their places."})
        self.assertEqual((result["beforeNamed"], result["afterNamed"], result["unknown"]), ("", "home", None))

    def test_page_refused_pin_leaves_the_rest_writable(self):
        page = PAGE.read_text()
        script = self.card_script(page) + page_function("pinFail", page) + """
globalThis.setTimeout = () => {};
pinsOn = true; manualOn = true;
pinFail(new Error("refused"));
const shown = drawn();
console.log(JSON.stringify({ canWrite: state.canWrite, error: state.error, notes: all(shown).filter(n => n.tag === "textarea").length, grips: all(shown).filter(n => n.className === "grip").length,
  pins: all(pinnable(el("p", null, "x"), "a", { from: "block", block: 0 }, "x")).filter(n => n.className === "pinbtn").length }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result, {"canWrite": True, "error": "Could not save the pin: refused. Pins are read-only for the rest of this visit.", "notes": 1, "grips": 1, "pins": 0})

    def test_page_renames_a_card_from_its_title(self):
        self.start_server()
        card = {"no": 3, "title": "Old", "state": "running", "order": 2, "summary": "S", "news": "N", "blocks": [{"t": "p", "v": "B"}],
                "owner": "zed", "updated": "12-01 10:00", "updatedAt": "2026-12-01T10:00:00Z", "readAt": "2026-12-01T10:00:00Z"}
        self.write({"op": "set", "collection": "streams", "doc_id": "a", "data": card},
                   {"op": "set", "collection": "streams", "doc_id": "z", "data": {"no": 1, "title": "Gone", "state": "done", "archived": True}})
        before = self.call("GET", "/api/docs/streams/a")[1]["data"]
        page = PAGE.read_text()
        renaming_line = next(line for line in page.splitlines() if line.startswith("const renaming"))
        server_down = next(line for line in page.splitlines() if line.startswith("const SERVER_DOWN"))
        names = ["renderStream", "statePill", "newsPills", "hasNumber", "cardLabel", "numberChip", "markSchedule", "recurringNote", "scheduleWords", "isRecurring", "stamp", "unseen", "titlePencil", "titleBox", "saveTitle", "fail", "clearSendFailure"]
        script = self.NODE_PRELUDE + self.order_script() + renaming_line + "\n" + server_down + "\n" + "\n".join(page_function(name, page) for name in names) + """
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
  state.db = await window.claude.use("db"); state.canWrite = true; state.error = "";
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
  homeNamedReply: run([{ id: "a", state: "idle", owner: "home" }], [seenReply], []),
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
        # A card stored with the home session's name is a home card.
        self.assertEqual(result["homeNamedReply"], running)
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
""" + "\n".join(page_function(name, page) for name in ["sessionNames", "cardSession", "drawSessionChoice", "newStreamOwner", "sessionLabels", "sessionLabel", "sessionChoiceLabel"]) + """
const run = (streams, sessions) => {
  state.streams = streams; listening = { sessions, home: "home" }; drawSessionChoice();
  return { hidden: nodes.nsSessionRow.hidden, options: select.children.map(o => [o.value, textOf(o)]), value: select.value, owner: newStreamOwner() };
};
const alone = run([{ id: "a" }], ["home"]);
const two = run([{ id: "a" }, { id: "b", owner: "zed" }, { id: "c", owner: "old", archived: true }], ["home", "alpha"]);
select.value = "zed"; const chosen = newStreamOwner();
const keptOnRedraw = run([{ id: "a" }, { id: "b", owner: "zed" }, { id: "x" }], ["home", "alpha"]);
select.value = ""; const homeChosen = newStreamOwner();
state.meta = [{ id: "sessionLabels", labels: { zed: "Build", home: "Main" } }];
const labelled = run([{ id: "a" }, { id: "b", owner: "zed" }], ["home", "alpha"]);
state.meta = [];
select.value = "alpha";
const backToOne = run([{ id: "a" }], ["home"]);
const homeNamed = run([{ id: "a" }, { id: "n", owner: "home" }, { id: "b", owner: "zed" }], ["home"]);
select.value = "home"; const homeByName = newStreamOwner();
// The form drawn before the server named the home session, then again once it has.
state.streams = [{ id: "a" }, { id: "n", owner: "home" }, { id: "b", owner: "zed" }];
listening = { sessions: ["zed"], home: "" }; drawSessionChoice();
const homeUnknown = select.children.map(o => [o.value, textOf(o)]);
listening = { sessions: ["zed"], home: "home" }; drawSessionChoice();
const homeKnown = select.children.map(o => [o.value, textOf(o)]);
console.log(JSON.stringify({ alone, two, chosen, keptOnRedraw: [keptOnRedraw.value, keptOnRedraw.owner], homeChosen, labelled, backToOne,
  homeNamed: homeNamed.options, homeByName, homeUnknown, homeKnown }));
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
        # A labelled session shows "label (name)", and a new label rebuilds the options. The value stays the name.
        self.assertEqual(result["labelled"]["options"], [["", "Main (home)"], ["alpha", "alpha"], ["zed", "Build (zed)"]])
        self.assertEqual(result["backToOne"], {"hidden": True, "options": [], "value": "", "owner": {}})
        # A card stored with the home session's name adds no second home option, and choosing the home session by its
        # name stores no owner.
        self.assertEqual(result["homeNamed"], [["", "home"], ["zed", "zed"]])
        self.assertEqual(result["homeByName"], {})
        # Before the server names the home session, its name on a card reads as another session; once named, the
        # options are rebuilt and offer it once.
        self.assertEqual(result["homeUnknown"], [["", "home session"], ["home", "home"], ["zed", "zed"]])
        self.assertEqual(result["homeKnown"], [["", "home"], ["zed", "zed"]])
        # The new card takes the owner the form gives, and the form holds the labelled select.
        self.assertIn('updatedAt: at, readAt: at }, recurring ? recurring.card : {}, newStreamOwner());', page)
        self.assertIn('<label class="sub" for="nsSession">Session</label>', page)


    def session_tabs_script(self, page):
        """The session tabs row with the stand-in document: handlers kept per event, focus, and ids found in the row."""
        consts = [line for line in page.splitlines() if line.startswith(("const SESSION_LABEL_MAX", "const relabeling", "const SERVER_DOWN", "let closingTab") + LISTENING_CONSTS)]
        names = ["facts", "unseen", "logTime", "sessionNames", "cardSession", "tabSessions", "chosenSession", "inSession", "drawSessionTabs", "sessionLabels", "waits", "isBusy", "notListening", "notListeningTip",
                 "sessionLabel", "tabPencil", "tabLabelBox", "saveTabLabel", "fail", "clearSendFailure", "tabCloser", "openCardsOf", "closeTabQuestion",
                 "closeTabAsk", "closeSessionTab"]
        return self.page_helpers(page) + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
FakeNode.prototype.replaceChildren = function (...n) { this.children = []; this.append(...n); };
FakeNode.prototype.focus = function () { document.activeElement = this; };
FakeNode.prototype.select = function () { this.selected = true; };
const stored = {};
globalThis.localStorage = { getItem: (k) => k in stored ? stored[k] : null, setItem: (k, v) => { stored[k] = String(v); }, removeItem: (k) => { delete stored[k]; } };
const row = new FakeNode("div");
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
document.getElementById = (id) => id === "sessionTabs" ? row : all(row).find(n => n.id === id) || null;
document.activeElement = null;
function penIcon() { return new FakeNode("svg"); }
const state = { canWrite: true, streams: [{ id: "a" }, { id: "b", owner: "zed" }], items: [], reads: [], meta: [], error: "" };
const editing = new Set();
let heldRead = null, sessionTabsOn = true;
let listening = { sessions: ["home", "zed"], home: "home" };
function render() { drawSessionTabs(); }
// Each entry of the row as [tag, class, id, text, title], a session's tab and its pencil side by side.
const drawn = () => row.children.map(c => (c.className === "sessiontab" ? c.children : [c]).map(n => [n.tag, n.className, n.id || "", textOf(n), n.title]));
const wrapOf = (name) => row.children.find(w => w.children.some(n => n.id === "sessiontab-" + name || n.id === "sessionlabel-" + name));
const pen = (name) => wrapOf(name).children.find(n => n.className === "titlepen");
const box = (name) => document.getElementById("sessionlabel-" + name);
"""

    def test_page_session_tab_shows_its_label_and_a_pencil(self):
        page = PAGE.read_text()
        script = self.session_tabs_script(page) + """
render(); const plain = drawn();
state.meta = [{ id: "sessionLabels", labels: { zed: "Build" } }];
stored["board-session-tab"] = "zed";
render(); const labelled = drawn(); const chosen = row.children.flatMap(c => c.children || []).filter(n => n["aria-selected"] === "true").map(n => n.id);
state.canWrite = false; render(); const readOnly = drawn(); state.canWrite = true; render();
pen("zed").on.click();
const zedBox = [drawn()[2], box("zed").value, box("zed").maxLength, document.activeElement === box("zed"), !!box("zed").selected];
pen("home").on.click();
const homeBox = box("home").value;
console.log(JSON.stringify({ plain, labelled, chosen, readOnly, zedBox, homeBox }));
"""
        result = self.run_page_code(script)
        pencil = ["button", "titlepen", "", "", "Rename the tab"]
        closer = ["button", "titlepen tabclose", "", "\u00d7", "Close the tab"]
        self.assertEqual(result["plain"], [[["button", "tab", "sessiontab-*", "All", ""]],
                                           [["button", "tab", "sessiontab-home", "home", ""], pencil],
                                           [["button", "tab", "sessiontab-zed", "zed", ""], pencil, closer]])
        # The label in the tab, the session's name as its tooltip, and the id and the chosen tab keep the name.
        self.assertEqual(result["labelled"][2], [["button", "tab", "sessiontab-zed", "Build", "zed"], pencil, closer])
        self.assertEqual(result["chosen"], ["sessiontab-zed"])
        # No pencil or x where the page cannot write, and none on the tab of all sessions.
        self.assertEqual(result["readOnly"], [[["button", "tab", "sessiontab-*", "All", ""]], [["button", "tab", "sessiontab-home", "home", ""]],
                                              [["button", "tab", "sessiontab-zed", "Build", "zed"]]])
        # The pencil puts a box of at most 20 characters in the tab's place, holding the label shown, focused and selected.
        self.assertEqual(result["zedBox"], [[["input", "line tabbox", "sessionlabel-zed", "", ""]], "Build", 20, True, True])
        self.assertEqual(result["homeBox"], "home")
        self.assertIn(".sessiontab:hover .titlepen { opacity: 1; }", page)

    def test_page_not_listening_shows_after_a_minute(self):
        page = PAGE.read_text()
        script = self.header_script() + page_function("listeningChanged", page) + """
applyZone("UTC");
top.scrollWidth = top.clientWidth = 1000; title.scrollWidth = title.clientWidth = 200;
const timers = []; globalThis.setTimeout = (callback, ms) => { timers.push(ms); };
function render() { renderBar(); }
// The page's clock, counted from when it opened.
let offset = 0; Date.now = () => pageOpenedAt + offset;
const chip = () => { renderBar(); return [nodes.listening.className, textOf(nodes.listening), nodes.listening.title]; };
state.streams = [{ id: "a", state: "idle" }, { id: "z", state: "idle", owner: "zed" }];
listening = { sessions: [], home: "home" };
const r = {};
// Never seen listening: absent since the page opened.
offset = 59999; r.before = [chip(), notListening("zed")];
offset = 60000; r.after = [chip(), notListening("zed")];
// Both listen.
listeningChanged({ sessions: ["home", "zed"], home: "home" }); r.listening = [chip(), notListening("zed")];
// zed's waiter leaves: the page draws again a minute later, and the mark shows from then.
offset = 100000; listeningChanged({ sessions: ["home"], home: "home" }); r.timer = timers.slice(-2);
offset = 159999; r.zedGap = notListening("zed");
offset = 160000; r.zedGone = notListening("zed");
listeningChanged({ sessions: ["home", "zed"], home: "home" }); r.zedBack = notListening("zed");
// The stream drops (no session listens) and comes back within the minute: no mark at any point.
offset = 200000; listeningChanged({ sessions: [], home: "home" });
offset = 259999; r.reconnectGap = [chip(), notListening("zed")];
listeningChanged({ sessions: ["home", "zed"], home: "home" });
offset = 400000; r.afterReconnect = [chip(), notListening("zed")];
// A session that owns no live card is never marked, and the home session's chip then says away.
listeningChanged({ sessions: [], home: "home" }); offset = 500000;
state.streams = [{ id: "a", state: "idle", archived: true }, { id: "z", state: "idle", owner: "zed", archived: true }];
r.noLiveCards = [chip(), notListening("zed")];
// A running home card makes the home session busy: within ten minutes of its waiter leaving, the chip says running.
state.streams = [{ id: "a", state: "running" }];
r.running = chip();
console.log(JSON.stringify(r));
"""
        result = self.run_page_code(script)
        away = ["sessionchip away", "away", "No session is listening. Replies are read at Claude's next turn."]
        listening = ["sessionchip listening", "listening", ""]
        deaf = ["sessionchip notlistening", "not listening", "No waiter of home is connected: replies wait until it listens again."]
        self.assertEqual(result["before"], [away, False])
        self.assertEqual(result["after"], [deaf, True])
        self.assertEqual(result["listening"], [listening, False])
        self.assertEqual(result["timer"], [60000, 600000])
        self.assertEqual((result["zedGap"], result["zedGone"], result["zedBack"]), (False, True, False))
        self.assertEqual(result["reconnectGap"], [away, False])
        self.assertEqual(result["afterReconnect"], [listening, False])
        self.assertEqual(result["noLiveCards"], [away, False])
        self.assertEqual(result["running"], ["sessionchip running", "running", ""])
        self.assertIn(".sessionchip.notlistening { background: var(--bad-soft); color: var(--bad); }", page)
        self.assertIn("if (window.board) window.board.onListening(listeningChanged);", page)

    def test_page_a_busy_session_is_not_marked_for_ten_minutes(self):
        page = PAGE.read_text()
        script = self.header_script() + page_function("listeningChanged", page) + page_function("ownerChip", page) + page_function("sessionLabel", page) + page_function("sessionLabels", page) + """
applyZone("UTC");
top.scrollWidth = top.clientWidth = 1000; title.scrollWidth = title.clientWidth = 200;
const timers = []; globalThis.setTimeout = (callback, ms) => { timers.push(ms); };
function render() { renderBar(); }
let offset = 0; Date.now = () => pageOpenedAt + offset;
const header = () => { renderBar(); return textOf(nodes.listening); };
const view = () => [header(), ownerChip("home").className, notListening("zed")];
state.streams = [{ id: "a", state: "idle" }, { id: "z", state: "idle", owner: "zed" }];
listening = { sessions: ["home", "zed"], home: "home" }; renderBar();
const reply = (stream, extra) => Object.assign({ id: "r-" + stream, stream, status: "answered", askedBy: "claude", repliedAt: "2026-12-16T12:00:00Z" }, extra);
// A reply wakes both sessions: their waiters end, and the replies are answered and not closed.
state.items = [reply("a"), reply("z")];
offset = 1000; listeningChanged({ sessions: [], home: "home" });
const r = { timers: timers.slice() };
offset = 1000 + 61000; r.unseenAt61 = view();
// They read the replies (seenAt) and work on them.
state.items = [reply("a", { seenAt: "2026-12-16T12:01:00Z" }), reply("z", { seenAt: "2026-12-16T12:01:00Z" })];
r.seenAt61 = view();
offset = 1000 + 599999; r.beforeCap = view();
offset = 1000 + 600000; r.atCap = view();
// A running card counts as busy too.
state.items = []; state.streams = [{ id: "a", state: "running" }, { id: "z", state: "running", owner: "zed" }];
offset = 1000 + 300000; r.runningCards = view();
// Closed: idle again, and a minute away is enough.
state.items = [reply("a", { status: "closed" }), reply("z", { status: "closed" })]; state.streams = [{ id: "a", state: "idle" }, { id: "z", state: "idle", owner: "zed" }];
r.closed = view();
console.log(JSON.stringify(r));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["timers"], [60000, 600000])
        # At 61 s after the wake, read or not: no mark on the busy home session or on zed. The header says away while
        # the reply is unread and running once it is read, as before.
        self.assertEqual(result["unseenAt61"], ["away", "chip owner", False])
        self.assertEqual(result["seenAt61"], ["running", "chip owner", False])
        self.assertEqual(result["beforeCap"], ["running", "chip owner", False])
        # Ten minutes after the waiter left, still unclosed and no waiter: marked, header, chip and tab alike.
        self.assertEqual(result["atCap"], ["not listening", "chip owner notlistening", True])
        self.assertEqual(result["runningCards"], ["running", "chip owner", False])
        self.assertEqual(result["closed"], ["not listening", "chip owner notlistening", True])

    def test_page_not_listening_owner_chip(self):
        page = PAGE.read_text()
        script = self.order_script() + """
let offset = 60000; Date.now = () => pageOpenedAt + offset;
state.streams = [{ id: "a" }, { id: "z", owner: "zed" }, { id: "y", owner: "yan" }];
listening = { sessions: ["yan"], home: "home" };
const chip = (name) => { const c = ownerChip(name); return [c.className, textOf(c), c.title || ""]; };
const after = [chip("home"), chip("zed"), chip("yan")];
state.meta = [{ id: "sessionLabels", labels: { zed: "Build" } }];
const labelled = chip("zed");
offset = 59000; const before = [chip("home"), chip("zed")];
console.log(JSON.stringify({ after, labelled, before }));
"""
        result = self.run_page_code(script)
        tip = "No waiter of {} is connected: replies wait until it listens again."
        self.assertEqual(result["after"], [["chip owner notlistening", "home", tip.format("home")],
                                           ["chip owner notlistening", "zed", tip.format("zed")],
                                           ["chip owner", "yan", ""]])
        # A labelled session keeps its label on the chip; the tooltip names the session.
        self.assertEqual(result["labelled"], ["chip owner notlistening", "Build", tip.format("zed")])
        self.assertEqual(result["before"], [["chip owner", "home", ""], ["chip owner", "Build", "zed"]])
        self.assertIn(".chip.owner.notlistening { background: var(--bad-soft); color: var(--bad); }", page)

    def test_page_not_listening_session_tab(self):
        page = PAGE.read_text()
        script = self.session_tabs_script(page) + """
let offset = 60000; Date.now = () => pageOpenedAt + offset;
state.streams = [{ id: "a" }, { id: "b", owner: "zed" }, { id: "c", owner: "yan" }];
state.items = [{ id: "i1", stream: "b", status: "open" }];
listening = { sessions: ["home", "yan"], home: "home" };
const tabOf = (name) => wrapOf(name).children[0];
const marks = () => ["home", "zed", "yan"].map(name => tabOf(name).children.filter(c => c.className === "deafmark").map(c => [textOf(c), c.title]));
render(); const after = marks(); const zedTab = tabOf("zed").children.map(textOf);
offset = 59000; render(); const before = marks();
offset = 60000; listening = { sessions: ["yan"], home: "home" }; render(); const homeToo = marks()[0];
sessionTabsOn = false; render(); const off = [row.hidden, row.children.length];
console.log(JSON.stringify({ after, zedTab, before, homeToo, off }));
"""
        result = self.run_page_code(script)
        tip = "No waiter of {} is connected: replies wait until it listens again."
        self.assertEqual(result["after"], [[], [["not listening", tip.format("zed")]], []])
        # The mark comes after the name and before the count of items that need the person.
        self.assertEqual(result["zedTab"], ["zed", "not listening", "1"])
        self.assertEqual(result["before"], [[], [], []])
        self.assertEqual(result["homeToo"], [["not listening", tip.format("home")]])
        self.assertEqual(result["off"], [True, 0])
        self.assertIn(".tab .deafmark { font-family: var(--mono); font-size: 11px; margin-left: 6px; color: var(--bad); }", page)

    def test_page_session_tab_takes_a_home_named_card_as_home(self):
        page = PAGE.read_text()
        script = self.session_tabs_script(page) + """
state.streams = [{ id: "a" }, { id: "n", owner: "home" }, { id: "b", owner: "zed" }];
state.items = [{ id: "i1", stream: "n", status: "open" }];
render();
const tabsDrawn = row.children.map(c => c.className === "sessiontab" ? c.children[0] : c).map(n => [n.id, textOf(n)]);
const card = state.streams[1];
console.log(JSON.stringify({ tabsDrawn, underHome: inSession(card, "home"), underZed: inSession(card, "zed") }));
"""
        result = self.run_page_code(script)
        # One home tab, which counts the home-named card's open item, and the card shows under it.
        self.assertEqual(result["tabsDrawn"], [["sessiontab-*", "All1"], ["sessiontab-home", "home1"], ["sessiontab-zed", "zed"]])
        self.assertEqual((result["underHome"], result["underZed"]), (True, False))

    def test_page_session_tab_label_saves_clears_and_cancels(self):
        self.start_server()
        page = PAGE.read_text()
        script = self.NODE_PRELUDE + self.session_tabs_script(page) + """
const token = process.argv[4];
const posted = [];
globalThis.fetch = (path, options) => { if (options && options.method === "POST") posted.push(JSON.parse(options.body)); return realFetch(base + path, options); };
eval(fs.readFileSync(standInPath, "utf8"));
const tick = () => new Promise(r => setTimeout(r, 20));
async function load() {
  state.meta = (await (await realFetch(base + "/api/docs/meta", { headers: { "X-Board-Token": token } })).json()).docs.map(d => Object.assign({ id: d.id }, d.data));
  render();
}
const open = (name, typed) => { pen(name).on.click(); box(name).value = typed; box(name).on.input(); };
const key = (name, k) => box(name).on.keydown({ key: k, preventDefault() {} });
const zedTab = () => drawn()[2][0].slice(3);
(async () => {
  state.db = await window.claude.use("db");
  await load();
  const result = {};
  open("zed", "  Build  "); key("zed", "Enter"); await tick(); await load();
  result.saved = [zedTab(), state.meta.find(m => m.id === "sessionLabels").labels];
  open("zed", "Other"); key("zed", "Escape"); await tick(); await load();
  result.escaped = [box("zed"), zedTab(), posted.length];
  open("zed", "Build"); key("zed", "Enter"); await tick(); await load();
  result.unchanged = [box("zed"), zedTab(), posted.length];
  // Leaving the box saves.
  open("home", "Main"); document.activeElement = null; box("home").on.blur(); await tick(); await load();
  result.blurred = state.meta.find(m => m.id === "sessionLabels").labels;
  open("zed", "   "); key("zed", "Enter"); await tick(); await load();
  result.emptied = [zedTab(), state.meta.find(m => m.id === "sessionLabels").labels];
  // Another viewer labels a tab between this page's read and its write: the pinned write is refused, read again and
  // written once more, so both labels stay.
  let raced = false;
  globalThis.fetch = async (path, options) => {
    if (!raced && options && options.method === "POST" && options.body.includes("sessionLabels")) {
      raced = true;
      await realFetch(base + "/api/write", { method: "POST", headers: options.headers, body: JSON.stringify({ writes: [{ op: "set", collection: "meta", doc_id: "sessionLabels", data: { labels: { home: "Main", alpha: "Other viewer" } } }] }) });
    }
    if (options && options.method === "POST") posted.push(JSON.parse(options.body));
    return realFetch(base + path, options);
  };
  open("zed", "Build"); key("zed", "Enter"); await tick(); await load();
  result.raced = [raced, state.meta.find(m => m.id === "sessionLabels").labels, state.error];
  result.writes = posted.map(b => b.writes);
  console.log(JSON.stringify(result));
})();
"""
        result = self.run_node(script, self.info["token"])
        self.assertEqual(result["saved"], [["Build", "zed"], {"zed": "Build"}])
        # Escape and an unchanged label write nothing.
        self.assertEqual(result["escaped"], [None, ["Build", "zed"], 1])
        self.assertEqual(result["unchanged"], [None, ["Build", "zed"], 1])
        self.assertEqual(result["blurred"], {"zed": "Build", "home": "Main"})
        # An empty box removes the label: the name shows again, with no tooltip.
        self.assertEqual(result["emptied"], [["zed", ""], {"home": "Main"}])
        self.assertEqual(result["raced"], [True, {"home": "Main", "alpha": "Other viewer", "zed": "Build"}, ""])
        # Each write is the whole map pinned to the version read just before it (none before the document exists); the
        # raced one is refused at version 4 and written again at 5.
        doc = {"op": "set", "collection": "meta", "doc_id": "sessionLabels"}
        self.assertEqual(result["writes"], [[dict(doc, data={"labels": {"zed": "Build"}}, if_version=None)],
                                            [dict(doc, data={"labels": {"zed": "Build", "home": "Main"}}, if_version=1)],
                                            [dict(doc, data={"labels": {"home": "Main"}}, if_version=2)],
                                            [dict(doc, data={"labels": {"home": "Main", "zed": "Build"}}, if_version=3)],
                                            [dict(doc, data={"labels": {"home": "Main", "alpha": "Other viewer", "zed": "Build"}}, if_version=4)]])

    REMIND_NAMES = ["isRecurring", "remindOffered", "whyNoReminder", "dropReminder", "sayNotSaved", "dayAfter", "morningOf", "dueText", "openReminder", "closeReminder", "remindForm", "cardTouch", "talkAdd",
                    "saveReminder", "unpark"]

    def remind_consts(self, page):
        return "\n".join(line for line in page.splitlines() if line.startswith(("const WAITING_ON_MAX", "const REMIND_DAYS", "const SERVER_DOWN"))) + "\n"

    def test_page_remind_me_shows_where_it_may_and_opens_its_form(self):
        page = PAGE.read_text()
        names = [name for name in self.REMIND_NAMES if name not in ("remindOffered", "whyNoReminder")]
        script = self.card_script(page) + self.remind_consts(page) + "\n".join(page_function(name, page) for name in names) + """
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
FakeNode.prototype.prepend = function (...n) { const kept = this.children; this.children = []; this.append(...n); this.children.push(...kept); };
document.getElementById = () => null;
Date.now = () => Date.UTC(2026, 11, 15, 10, 0);
const cardOf = (id, fields) => Object.assign({ id, no: 1, title: id }, fields);
const parkedFields = { state: "parked", waitingOn: "the suite", due: "2026-12-20T07:00:00Z", atDue: "check" };
const cards = [cardOf("idle", { state: "idle" }), cardOf("blocked", { state: "blocked" }), cardOf("you", { state: "you" }), cardOf("none", {}),
  cardOf("running", { state: "running" }), cardOf("done", { state: "done" }), cardOf("parked", parkedFields), cardOf("archived", { state: "idle", archived: true }),
  cardOf("asked", { state: "idle" }), cardOf("ownNote", { state: "idle" }), cardOf("answered", { state: "idle" })];
state.streams = cards;
state.items = [{ id: "i1", stream: "asked", status: "open", askedBy: "claude" }, { id: "i2", stream: "ownNote", status: "open", askedBy: "you" },
               { id: "i3", stream: "answered", status: "answered", askedBy: "claude" }];
const offered = cards.filter(remindOffered).map(s => s.id);
state.canWrite = false; const readOnly = cards.filter(remindOffered).map(s => s.id); state.canWrite = true;
const draw = (s) => { expanded[s.id] = true; return renderStream(s); };
const buttons = (node) => all(node).filter(n => n.tag === "button");
const button = (node, label) => buttons(node).find(n => textOf(n) === label);
const withButton = cards.filter(s => !s.archived && button(draw(s), "Remind me")).map(s => s.id);
// The button sits in the note row, after Send.
const idle = cards[0];
const noteRow = all(draw(idle)).find(n => n.className === "noterow");
const rowButtons = buttons(noteRow).map(n => textOf(n));
// Its form: three day buttons and a date field, then the text, then Remind me (disabled) and Cancel.
button(noteRow, "Remind me").on.click();
const formOf = (s) => all(draw(s)).find(n => n.className === "remindform");
const fields = (form) => all(form).filter(n => ["button", "input"].includes(n.tag)).map(n => n.tag === "input" ? [n.type, n.id, n.value, n.min || n.maxLength] : [textOf(n), n["aria-pressed"] || "", !!n.disabled]);
const opened = fields(formOf(idle));
const sendRow = buttons(all(draw(idle)).find(n => n.className === "noterow")).map(n => textOf(n));
button(formOf(idle), "In 3 days").on.click();
let form = formOf(idle);
const dayChosen = [fields(form), textOf(all(form).find(n => n.className === "wait"))];
const wait = all(form).find(n => n.id === "remind-wait-idle");
wait.value = "Dany's numbers"; wait.on.input();
const ready = !button(form, "Remind me").disabled;
wait.value = "   "; wait.on.input();
const blank = !!button(form, "Remind me").disabled;
form.on.keydown({ key: "Escape", preventDefault() {} });
const escaped = "idle" in reminding;
// A form whose card no longer qualifies is not drawn, is forgotten, and the page says why once the drawing is done.
state.error = "";
openReminder(idle); idle.state = "running";
const droppedForm = [!!formOf(idle), "idle" in reminding, state.error]; idle.state = "idle";
setTimeout(() => droppedForm.push(state.error), 0);
// A parked card's line is a button where the page can write, and opens the form filled, with Un-park.
const parkedCard = cards[6];
const head = draw(parkedCard).children[0];
const line = head.children.find(n => n.className.startsWith("stream-line"));
line.on.click();
const parkedForm = fields(formOf(parkedCard));
const archivedLine = draw(Object.assign({}, parkedCard, { id: "shelved", archived: true })).children[0].children.filter(n => String(n.className).startsWith("stream-line")).length;
state.canWrite = false; const readOnlyLine = draw(parkedCard).children[0].children.filter(n => n.className.startsWith("stream-line")).map(n => [n.tag, n.className]); state.canWrite = true;
setTimeout(() => console.log(JSON.stringify({ offered, readOnly, withButton, rowButtons, opened, sendRow, dayChosen, ready, blank, escaped,
  line: [line.tag, line.className], parkedForm, readOnlyLine, archivedLine, droppedForm })), 10);
"""
        result = self.run_page_code(script)
        # Not on a running, done, parked or archived card, nor on one with an open ask of Claude's or an answered item
        # (board.py check's two rules for a parked card); the person's own open note does not hold it back.
        self.assertEqual(result["offered"], ["idle", "blocked", "you", "none", "ownNote"])
        self.assertEqual(result["readOnly"], [])
        self.assertEqual(result["withButton"], ["idle", "blocked", "you", "none", "ownNote"])
        self.assertEqual(result["rowButtons"], ["Send", "Remind me"])
        self.assertEqual(result["opened"], [["Tomorrow", "false", False], ["In 3 days", "false", False], ["In a week", "false", False],
                                            ["date", "remind-day-idle", "", "2026-12-16"], ["text", "remind-wait-idle", "", 120],
                                            ["Remind me", "", True], ["Cancel", "", False]])
        # While the form is open the note row has no second Remind me.
        self.assertEqual(result["sendRow"], ["Send"])
        self.assertEqual(result["dayChosen"], [[["Tomorrow", "false", False], ["In 3 days", "true", False], ["In a week", "false", False],
                                                ["date", "remind-day-idle", "2026-12-18", "2026-12-16"], ["text", "remind-wait-idle", "", 120],
                                                ["Remind me", "", True], ["Cancel", "", False]], "Due 2026-12-18 09:00 UTC."])
        self.assertEqual([result["ready"], result["blank"], result["escaped"]], [True, True, False])
        self.assertEqual(result["line"], ["button", "stream-line parkline"])
        self.assertEqual(result["parkedForm"], [["Tomorrow", "false", False], ["In 3 days", "false", False], ["In a week", "false", False],
                                                ["date", "remind-day-parked", "2026-12-20", "2026-12-16"], ["text", "remind-wait-parked", "the suite", 120],
                                                ["Remind me", "", False], ["Cancel", "", False], ["Un-park", "", False]])
        self.assertEqual(result["readOnlyLine"], [["span", "stream-line"]])
        self.assertEqual(result["droppedForm"], [False, False, "", "Not saved: the card is running now."])
        # An archived parked card has no line at all, so no button.
        self.assertEqual(result["archivedLine"], 0)
        self.assertIn('if (ev.target.closest(".wno, .titlepen, .grip, .parkline, .backlink")) return;', page)

    def test_page_remind_days_are_nine_in_the_chosen_zone(self):
        page = PAGE.read_text()
        script = self.page_helpers(page) + "\n".join(page_function(name, page) for name in ["dayAfter", "morningOf", "dueText"]) + """
const days = (zoneChoice, now) => { Date.now = () => now; applyZone(zoneChoice); return [1, 3, 7].map(n => morningOf(dayAfter(n))); };
// 23:30 UTC: already the next day east of UTC, still the same day west of it.
const late = Date.UTC(2026, 11, 15, 23, 30);
console.log(JSON.stringify({
  utc: days("UTC", late), east: days("Asia/Jerusalem", late), west: days("America/New_York", late),
  // Daylight saving starts in New York on 2026-03-08: a week on, 09:00 is an hour earlier in UTC.
  spring: days("America/New_York", Date.UTC(2026, 2, 5, 12, 0)),
  picked: morningOf("2026-12-24"), text: dueText(morningOf("2026-12-24")),
}));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["utc"], ["2026-12-16T09:00:00Z", "2026-12-18T09:00:00Z", "2026-12-22T09:00:00Z"])
        self.assertEqual(result["east"], ["2026-12-17T07:00:00Z", "2026-12-19T07:00:00Z", "2026-12-23T07:00:00Z"])
        self.assertEqual(result["west"], ["2026-12-16T14:00:00Z", "2026-12-18T14:00:00Z", "2026-12-22T14:00:00Z"])
        self.assertEqual(result["spring"], ["2026-03-06T14:00:00Z", "2026-03-08T13:00:00Z", "2026-03-12T13:00:00Z"])
        self.assertEqual(result["picked"], "2026-12-24T14:00:00Z")
        self.assertEqual(result["text"], "2026-12-24 09:00 EST")

    def remind_server_script(self, page):
        """The reminder code over this server's stand-in, with one card's form drawn as the page draws it."""
        names = self.REMIND_NAMES + ["parkedNote", "markParked", "facts", "unseen", "fail", "clearSendFailure"]
        return self.NODE_PRELUDE + self.page_helpers(page) + self.remind_consts(page) + "\n".join(page_function(name, page) for name in names) + """
const token = process.argv[4];
const posted = [];
globalThis.fetch = (path, options) => { if (options && options.method === "POST") posted.push(JSON.parse(options.body)); return realFetch(base + path, options); };
eval(fs.readFileSync(standInPath, "utf8"));
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
FakeNode.prototype.focus = function () {};
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const state = { canWrite: true, streams: [], items: [], reads: [], talk: [], error: "" };
const editing = new Set(), expanded = {}, reminding = {}, scheduling = {};
let heldRead = null, forms = {};
document.getElementById = () => null;
function render() { forms = {}; for (const s of state.streams) if (s.id in reminding) forms[s.id] = remindForm(s); }
const tick = () => new Promise(r => setTimeout(r, 30));
const read = async (path) => (await realFetch(base + path, { headers: { "X-Board-Token": token } })).json();
async function load() { state.streams = (await read("/api/docs/streams")).docs.map(d => Object.assign({ id: d.id }, d.data)); render(); }
const card = (id) => state.streams.find(s => s.id === id);
const press = (id, label) => all(forms[id]).find(n => n.tag === "button" && textOf(n) === label).on.click();
const type = (id, text) => { const box = all(forms[id]).find(n => n.id === "remind-wait-" + id); box.value = text; box.on.input(); };
applyZone("UTC");
"""

    def test_page_remind_me_writes_the_card_and_a_note_in_one_batch(self):
        self.start_server()
        page = PAGE.read_text()
        read = {"no": 1, "title": "A", "state": "idle", "updatedAt": "2026-12-01T10:00:00Z", "readAt": "2026-12-01T10:00:00Z"}
        self.write({"op": "set", "collection": "streams", "doc_id": "a", "data": read},
                   {"op": "set", "collection": "streams", "doc_id": "b", "data": {"no": 2, "title": "B", "state": "blocked", "updatedAt": "2026-12-01T10:00:00Z"}})
        script = self.remind_server_script(page) + """
(async () => {
  state.db = await window.claude.use("db");
  await load();
  const result = {};
  // Escape and Cancel close the form without a write.
  openReminder(card("a")); press("a", "Tomorrow"); type("a", "x"); forms.a.on.keydown({ key: "Escape", preventDefault() {} });
  openReminder(card("a")); press("a", "Tomorrow"); type("a", "x"); press("a", "Cancel");
  result.closed = [Object.keys(reminding), posted.length];
  openReminder(card("a")); press("a", "Tomorrow"); type("a", "  Dany's numbers "); press("a", "Remind me"); await tick();
  // A card with unread news keeps it: no readAt.
  await load(); openReminder(card("b")); press("b", "In a week"); type("b", "the suite"); press("b", "Remind me"); await tick();
  await load();
  result.a = card("a"); result.b = card("b");
  result.talk = (await read("/api/docs/talk")).docs.map(d => d.data);
  result.writes = posted.map(body => body.writes.map(w => [w.op, w.collection, w.doc_id || null, Object.keys(w.data).sort()]));
  console.log(JSON.stringify(result));
})();
"""
        result = self.run_node(script, self.info["token"])
        self.assertEqual(result["closed"], [[], 0])
        today = datetime.now(timezone.utc).date()
        tomorrow, week = today + timedelta(days=1), today + timedelta(days=7)
        a = result["a"]
        self.assertEqual({k: a[k] for k in ("state", "waitingOn", "due", "atDue", "dueHandled", "parkedBy")},
                         {"state": "parked", "waitingOn": "Dany's numbers", "due": str(tomorrow) + "T09:00:00Z", "atDue": "ask", "dueHandled": None, "parkedBy": "you"})
        self.assertRegex(a["updatedAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual((a["updated"], a["readAt"]), (a["updatedAt"][5:16].replace("T", " "), a["updatedAt"]))
        self.assertNotIn("readAt", result["b"])
        self.assertEqual(result["b"]["due"], str(week) + "T09:00:00Z")
        # One batch per park: the card and the person's note line, written as the note box writes its line.
        self.assertEqual(result["writes"], [[["update", "streams", "a", ["atDue", "due", "dueHandled", "parkedBy", "readAt", "state", "updated", "updatedAt", "waitingOn"]],
                                             ["add", "talk", None, ["at", "item", "kind", "stream", "text", "who"]]],
                                            [["update", "streams", "b", ["atDue", "due", "dueHandled", "parkedBy", "state", "updated", "updatedAt", "waitingOn"]],
                                             ["add", "talk", None, ["at", "item", "kind", "stream", "text", "who"]]]])
        line = next(line for line in result["talk"] if line["stream"] == "a")
        self.assertEqual(line, {"stream": "a", "item": "", "who": "you", "kind": "note", "at": a["updatedAt"],
                                "text": "Parked from the page until " + str(tomorrow) + " 09:00 UTC, waiting on Dany's numbers."})
        # No item: nothing for the waiter to wake on, and nothing for `board.py check` to name.
        self.assertEqual(self.call("GET", "/api/docs/items")[1]["docs"], [])
        self.assertNotIn("W1", self.cli("check").stdout)

    def test_page_reminder_form_writes_nothing_when_its_card_changed(self):
        """A form opened on a card that has changed since writes nothing, closes and says why."""
        self.start_server()
        page = PAGE.read_text()
        idle = lambda no: {"no": no, "title": "C" + str(no), "state": "idle"}
        self.write(*[{"op": "set", "collection": "streams", "doc_id": doc_id, "data": idle(no)} for no, doc_id in enumerate(["run", "ask", "reply", "gone"], 1)],
                   {"op": "set", "collection": "streams", "doc_id": "woke", "data": parked("Woke", utc_in(3600), no=5)},
                   {"op": "set", "collection": "streams", "doc_id": "out", "data": parked("Out", utc_in(3600), no=6)})
        script = self.remind_server_script(page) + """
const session = (...writes) => realFetch(base + "/api/write", { method: "POST", headers: { "Content-Type": "application/json", "X-Board-Token": token }, body: JSON.stringify({ writes }) });
async function loadAll() { state.items = (await read("/api/docs/items")).docs.map(d => Object.assign({ id: d.id }, d.data)); await load(); }
const fill = (id) => { openReminder(card(id)); if (!reminding[id].edit) press(id, "Tomorrow"); type(id, "a run"); };
(async () => {
  state.db = await window.claude.use("db");
  await loadAll();
  for (const id of ["run", "ask", "reply", "gone", "woke", "out"]) fill(id);
  // Meanwhile the session runs one card, asks on one, the person's reply waits on one, one is archived, and the
  // session woke the two parked cards, opening an ask on each.
  await session({ op: "update", collection: "streams", doc_id: "run", data: { state: "running" } },
                { op: "set", collection: "items", doc_id: "i1", data: { stream: "ask", status: "open", askedBy: "claude" } },
                { op: "set", collection: "items", doc_id: "i2", data: { stream: "reply", status: "answered", askedBy: "claude", repliedAt: "2026-12-15T10:00:00Z" } },
                { op: "update", collection: "streams", doc_id: "gone", data: { archived: true } },
                { op: "update", collection: "streams", doc_id: "woke", data: { state: "you" } },
                { op: "update", collection: "streams", doc_id: "out", data: { state: "you" } });
  await loadAll();
  const result = { said: [] };
  for (const id of ["run", "ask", "reply", "gone", "woke"]) { press(id, "Remind me"); result.said.push(state.error); }
  press("out", "Un-park"); result.said.push(state.error);
  await tick();
  result.open = Object.keys(reminding); result.posted = posted.length;
  await loadAll();
  result.states = ["run", "ask", "reply", "gone", "woke", "out"].map(id => card(id).state);
  console.log(JSON.stringify(result));
  process.exit(0);
})();
"""
        result = self.run_node(script, self.info["token"])
        self.assertEqual(result["said"], ["Not saved: the card is running now.", "Not saved: the card has an open ask.",
                                          "Not saved: a reply on the card waits for Claude.", "Not saved: the card was archived.",
                                          "Not saved: the card is no longer parked.", "Not saved: the card is no longer parked."])
        self.assertEqual((result["open"], result["posted"]), ([], 0))
        self.assertEqual(result["states"], ["running", "idle", "idle", "idle", "you", "you"])

    def test_page_parked_line_edits_the_reminder_and_un_parks(self):
        self.start_server()
        page = PAGE.read_text()
        due = utc_in(3600)[:19] + "Z"
        self.write({"op": "set", "collection": "streams", "doc_id": "p", "data": parked("P", due, no=1, dueHandled="2026-12-01T08:00:00Z", updatedAt="2026-12-01T10:00:00Z")})
        script = self.remind_server_script(page) + """
(async () => {
  state.db = await window.claude.use("db");
  await load();
  const result = {};
  const line = () => { const head = el("button", "stream-head"), title = el("span"); markParked(card("p"), head, title); return head.children.find(n => n.tag === "button"); };
  line().on.click();
  const box = all(forms.p).find(n => n.id === "remind-wait-p");
  result.filled = [box.value, all(forms.p).find(n => n.id === "remind-day-p").value, all(forms.p).some(n => textOf(n) === "Un-park")];
  press("p", "In a week"); type("p", "the suite again"); press("p", "Remind me"); await tick();
  await load();
  result.edited = card("p");
  result.talkAfterEdit = (await read("/api/docs/talk")).docs.map(d => [d.data.who, d.data.kind, d.data.text]);
  line().on.click(); press("p", "Un-park"); await tick();
  await load();
  result.unparked = card("p");
  result.talk = (await read("/api/docs/talk")).docs.map(d => d.data);
  result.writes = posted.map(body => body.writes.map(w => [w.op, w.collection, Object.keys(w.data).sort()]));
  console.log(JSON.stringify(result));
})();
"""
        result = self.run_node(script, self.info["token"])
        self.assertEqual(result["filled"], ["a run", due[:10], True])
        week = datetime.now(timezone.utc).date() + timedelta(days=7)
        edited = result["edited"]
        # The edit takes the card over: new day and text, atDue ask, parkedBy you, dueHandled reset, and a note line.
        self.assertEqual({k: edited.get(k) for k in ("state", "waitingOn", "due", "atDue", "dueHandled", "parkedBy")},
                         {"state": "parked", "waitingOn": "the suite again", "due": str(week) + "T09:00:00Z", "atDue": "ask", "dueHandled": None, "parkedBy": "you"})
        self.assertEqual(result["talkAfterEdit"], [["you", "note", "Reminder moved from the page to " + str(week) + " 09:00 UTC, waiting on the suite again."]])
        unparked = result["unparked"]
        self.assertEqual({k: unparked[k] for k in ("state", "waitingOn", "due", "atDue", "dueHandled", "parkedBy")},
                         {"state": "idle", "waitingOn": None, "due": None, "atDue": None, "dueHandled": None, "parkedBy": None})
        self.assertIn("unparkedAt", unparked)
        self.assertEqual(sorted((t["who"], t["kind"], t["text"][:16]) for t in result["talk"]), [("you", "note", "Reminder moved f"), ("you", "resume", "Un-parked from t")])
        self.assertEqual(result["writes"][1], [["update", "streams", ["atDue", "due", "dueHandled", "parkedBy", "state", "updated", "updatedAt", "waitingOn"]],
                                               ["add", "talk", ["at", "item", "kind", "stream", "text", "who"]]])
        # The resume line in the same batch satisfies `board.py check`.
        self.assertNotIn("without a resume line", self.cli("check").stdout)

    def test_page_pasted_files_are_uploaded_sent_and_shown(self):
        self.start_server()
        self.write({"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "s1", "status": "open", "kind": "decision", "title": "Pick"}})
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const FILE_MAX_BYTES")]
        names = ["timed", "unseen", "sendItem", "logTalk", "replyPatch", "acceptFiles", "isImageFile", "fileSize", "fileLink",
                 "fileLinks", "pendingFiles", "askedFold", "renderItem", "enterSends", "talkFace", "lineItem", "chatStatus", "cardSession"]
        script = self.NODE_PRELUDE + """
const token = process.argv[4];
const writes = [];
globalThis.fetch = (path, options) => { if (options && options.method === "POST" && path === "/api/write") writes.push(JSON.parse(options.body)); return realFetch(base + path, options); };
eval(fs.readFileSync(standInPath, "utf8"));
""" + self.structure_script() + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, fn) { (this.handlers = this.handlers || {})[name] = fn; };
document.createTextNode = (text) => String(text);
applyZone("UTC");
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const state = { db: null, items: [], talk: [] };
let fullOn = false;
const turnOf = () => null, fullTextBox = () => el("div"), cardTurns = () => [];
const drafts = {}, editing = new Set(), reminding = {}, scheduling = {};
const stamp = () => "", renderBlocks = () => el("div"), pinnable = (node) => node, waits = () => false, fail = (e) => { throw e; }, clearSendFailure = () => {};
const listening = { sessions: [], home: "home" };
let renders = 0; function render() { renders++; }
const read = async (path) => (await realFetch(base + path, { headers: { "X-Board-Token": token } })).json();
(async () => {
  state.db = await window.claude.use("db");
  const item = { id: "i1", stream: "s1", status: "open", kind: "decision", title: "Pick" };
  const box = all(renderItem(item)).find(n => n.tag === "textarea");
  let prevented = 0; const event = (files, key) => ({ [key]: { files }, preventDefault: () => prevented++ });
  // A pasted image, a second pasted image, a dropped PDF, a plain text paste and a file over 25 MB.
  await box.handlers.paste(event([new File([Uint8Array.from([137, 80, 78, 71, 1, 2, 3])], "shot.png", { type: "image/png" })], "clipboardData"));
  await box.handlers.paste(event([new File([Uint8Array.from([137, 80, 78, 71, 9])], "extra.png", { type: "image/png" })], "clipboardData"));
  await box.handlers.drop(event([new File(["%PDF-1.4 tiny"], "notes.pdf", { type: "application/pdf" })], "dataTransfer"));
  box.handlers.paste(event([], "clipboardData"));
  await box.handlers.paste(event([new File([new Uint8Array(25 * 1024 * 1024 + 1)], "huge.bin")], "clipboardData"));
  const uploaded = drafts.i1.files.slice();
  // The second card draws the uploads under the box, with the refusal. The cross takes extra.png off the reply.
  let card = renderItem(item);
  const pending = card.querySelectorAll(".pending")[0];
  const shownPending = pending.children.map(c => c.className === "err" ? ["err", textOf(c)] : [c.children[0].className, textOf(c.children[1])]);
  pending.children[1].children[1].handlers.click();
  card = renderItem(item);
  drafts.i1.reply = "see attached";
  await all(card).find(n => n.tag === "button" && textOf(n) === "Send").handlers.click();
  await new Promise(resolve => setTimeout(resolve, 300));  // logTalk does not wait for its write
  const stored = (await read("/api/docs/items/i1")).data;
  const talk = (await read("/api/docs/talk")).docs.map(d => d.data);
  // The sent reply, and its transcript line, show the image as a thumbnail and the PDF as a chip.
  const links = (n) => n.querySelectorAll(".files")[0].children.map(a => [a.className, a.href, a.target || "", a.download || "", textOf(a), a.children.map(c => c.tag === "img" ? c.src : "")]);
  state.items = [Object.assign({ id: "i1" }, stored)]; state.talk = talk.map((t, n) => Object.assign({ id: "t" + n }, t));
  console.log(JSON.stringify({ prevented, uploaded, shownPending, afterRemove: uploaded.length, sentWrite: writes.find(w => w.writes[0].op === "update").writes[0].data,
    stored, talk, sentLinks: links(renderItem(state.items[0])), talkLinks: links(talkFace({ id: "s1", title: "S" })) }));
})();
"""
        result = self.run_node(script, self.info["token"])
        # Four handled events are files; the text paste keeps its default.
        self.assertEqual(result["prevented"], 4)
        png, extra, pdf = result["uploaded"]
        self.assertEqual([(f["name"], f["type"], f["size"]) for f in result["uploaded"]], [("shot.png", "image/png", 7), ("extra.png", "image/png", 5), ("notes.pdf", "application/pdf", 13)])
        self.assertEqual(result["shownPending"], [["thumb", "×"], ["thumb", "×"], ["filechip", "×"], ["err", "huge.bin was not attached: a file may be at most 25 MB."]])
        # The sent write carries the remaining files' ids, and the item and its transcript line keep them.
        self.assertEqual(result["sentWrite"]["files"], [png, pdf])
        self.assertEqual(result["sentWrite"]["reply"], "see attached")
        self.assertEqual(result["stored"]["files"], [png, pdf])
        self.assertEqual([t["files"] for t in result["talk"]], [[png, pdf]])
        url = lambda f: "/api/attachments/" + f["id"] + "?token=" + quote(self.info["token"], safe="")
        expected = [["thumb", url(png), "_blank", "", "", [url(png)]], ["filechip", url(pdf), "", "notes.pdf", "notes.pdf13 B", ["", ""]]]
        self.assertEqual(result["sentLinks"], expected)
        self.assertEqual(result["talkLinks"], expected)
        # The file taken off the reply stays on the server; the refused one never reached it.
        self.assertEqual(len(list((self.project / ".claude/board/attachments").iterdir())), 3)


    def test_page_enter_sends_in_the_note_box_and_a_reply_box(self):
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const FILE_MAX_BYTES")]
        names = ["timed", "unseen", "sendItem", "logTalk", "replyPatch", "acceptFiles", "isImageFile", "fileSize", "fileLink",
                 "fileLinks", "pendingFiles", "renderItem", "noteBox", "remindOffered", "whyNoReminder", "isRecurring", "enterSends"]
        script = self.structure_script() + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, fn) { (this.handlers = this.handlers || {})[name] = fn; };
// A click as a browser makes it: nothing on a disabled button.
FakeNode.prototype.click = function () { if (!this.disabled && this.handlers && this.handlers.click) this.handlers.click(); };
document.createTextNode = (text) => String(text);
applyZone("UTC");
globalThis.window = globalThis;
const writes = [];
const state = { canWrite: true, items: [], talk: [], db: { doc: (path) => ({ update: async (data) => { writes.push([path, data]); } }),
                                           collection: (name) => ({ add: async (data) => { writes.push([name, data]); return { id: "new" }; } }) } };
const drafts = {}, editing = new Set(), reminding = {}, scheduling = {};
const stamp = () => "", renderBlocks = () => el("div"), pinnable = (node) => node, waits = () => false, fail = (e) => { throw e; }, clearSendFailure = () => {};
function render() {}
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const tick = () => new Promise(r => setTimeout(r, 10));
// Presses a key in a box: whether the page kept the key from the box (no new line), then the writes so far.
const press = (box, fields) => { let kept = false; box.handlers.keydown(Object.assign({ key: "Enter", shiftKey: false, isComposing: false, keyCode: 13, preventDefault() { kept = true; } }, fields)); return kept; };
(async () => {
  const result = {};
  for (const [name, make] of [["note", () => noteBox({ id: "s1", title: "S" })], ["reply", () => renderItem({ id: "i1", stream: "s1", status: "open", kind: "question", title: "Q" })]]) {
    writes.length = 0;
    const box = all(make()).find(n => n.tag === "textarea");
    const type = (text) => { box.value = text; box.handlers.input(); };
    type("   "); const empty = [press(box, {}), writes.length];
    type("Go ahead");
    const shift = [press(box, { shiftKey: true }), writes.length];
    const composing = [press(box, { isComposing: true }), press(box, { keyCode: 229 }), writes.length];
    const other = [press(box, { key: "a" }), writes.length];
    const sent = press(box, {}); await tick();
    result[name] = { empty, shift, composing, other, sent, writes: writes.map(w => [w[0], w[1].reply || w[1].text]) };
  }
  console.log(JSON.stringify(result));
})();
"""
        result = self.run_page_code(script)
        for name, first in [("note", ["items", "Go ahead"]), ("reply", ["items/i1", "Go ahead"])]:
            got = result[name]
            # An empty box: the key is taken (no new line) but nothing is sent.
            self.assertEqual(got["empty"], [True, 0], name)
            # Shift+Enter, a composing input method and any other key leave the key to the box and send nothing.
            self.assertEqual(got["shift"], [False, 0], name)
            self.assertEqual(got["composing"], [False, False, 0], name)
            self.assertEqual(got["other"], [False, 0], name)
            # Enter does what Send does: the note or reply and its transcript line.
            self.assertTrue(got["sent"], name)
            self.assertEqual(got["writes"], [first, ["talk", "Go ahead"]], name)
        self.assertIn('enterSends(document.getElementById("nsText"), () => document.getElementById("nsSend").click());', page)
        self.assertIn('enterSends(document.getElementById("explainQuestion"), () => document.getElementById("explainAsk").click());', page)

    def test_page_explain_asks_a_question_and_tries_again(self):
        page = PAGE.read_text()
        names = ["storedOn", "saveOn", "drawExplain", "askExplain", "sendQuestion"]
        script = self.page_helpers(page) + "\n".join(page_function(name, page) for name in names) + """
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
FakeNode.prototype.replaceChildren = function (...nodes) { this.children = []; this.append(...nodes); };
FakeNode.prototype.addEventListener = function (type, handler) { this["on" + type] = handler; };
const body = new FakeNode("div"), ask = new FakeNode("button"), question = new FakeNode("input");
document.getElementById = (id) => ({ explainBody: body, explainAsk: ask, explainQuestion: question })[id];
let explainTermsOpen = false;
const sent = [];
let failNext = false;
globalThis.window = globalThis;
window.board = { explain: async (b) => { sent.push(b); if (failNext) { failNext = false; throw new Error("Claude did not answer within 45 seconds. Try again."); }
                                          return { summary: "Because one flake is enough.", terms: [], cached: false, question: b.question }; } };
let explaining = { stream: "a", text: "The canary veto trips on one flake.", buttonId: "x" };
const tick = () => new Promise(r => setTimeout(r, 10));
const parts = () => body.children.map(c => c.tag + "." + c.className + ":" + textOf(c));
(async () => {
  await askExplain(""); const plain = parts();
  question.value = "   "; sendQuestion(); const blank = sent.length;
  question.value = "  Why one flake?  "; sendQuestion(); await tick(); const asked = [parts(), question.value];
  failNext = true; question.value = "And two?"; sendQuestion(); await tick(); const failed = parts();
  body.children[1].children[0].onclick(); await tick(); const retried = parts();
  console.log(JSON.stringify({ plain, blank, asked, failed, retried, sent }));
})();
"""
        result = self.run_page_code(script)
        self.assertEqual(result["plain"], ["div.sub:What this says", "p.:Because one flake is enough."])
        self.assertEqual(result["blank"], 1)
        # The question is sent trimmed, shown above its answer in place of "What this says", and the box empties.
        self.assertEqual(result["asked"], [["p.explainq:Why one flake?", "p.:Because one flake is enough."], ""])
        # A failed call keeps the error with Try again, which repeats the same call.
        self.assertEqual(result["failed"], ["div.err:Claude did not answer within 45 seconds. Try again.", "div.row:Try again"])
        self.assertEqual(result["retried"], ["p.explainq:And two?", "p.:Because one flake is enough."])
        base = {"stream": "a", "text": "The canary veto trips on one flake."}
        self.assertEqual(result["sent"], [base, dict(base, question="Why one flake?"), dict(base, question="And two?"), dict(base, question="And two?")])
        self.assertNotIn("Ask again", page)
        self.assertNotIn("explainAgain", page)
        self.assertIn('placeholder="Ask your question about this"', page)
        self.assertIn('id="explainQuestion" type="text" maxlength="300"', page)

    def test_page_send_waits_for_uploads_and_text_paste_stays_text(self):
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const FILE_MAX_BYTES")]
        names = ["timed", "unseen", "sendItem", "logTalk", "replyPatch", "acceptFiles", "isImageFile", "fileSize", "fileLink",
                 "fileLinks", "pendingFiles", "renderItem", "noteBox", "remindOffered", "whyNoReminder", "isRecurring", "enterSends"]
        script = self.structure_script() + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, fn) { (this.handlers = this.handlers || {})[name] = fn; };
document.createTextNode = (text) => String(text);
applyZone("UTC");
globalThis.window = globalThis;
// Each upload waits until the test releases it.
const release = [];
window.board = { attach: (f) => new Promise(done => release.push(() => done({ id: "abcdefghij0123456789.png", name: f.name, type: f.type, size: f.size }))),
                 attachmentUrl: (id) => "/api/attachments/" + id + "?token=t" };
const writes = [];
const state = { canWrite: true, items: [], talk: [], db: { doc: (path) => ({ update: async (data) => { writes.push([path, data]); } }),
                                           collection: (name) => ({ add: async (data) => { writes.push([name, data]); return { id: "new" }; } }) } };
const drafts = {}, editing = new Set(), reminding = {}, scheduling = {};
const stamp = () => "", renderBlocks = () => el("div"), pinnable = (node) => node, waits = () => false, fail = (e) => { throw e; }, clearSendFailure = () => {};
function render() {}
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const button = (node, label) => all(node).find(n => n.tag === "button" && textOf(n) === label);
(async () => {
  const item = { id: "i1", stream: "s1", status: "open", kind: "decision", title: "Pick" };
  const box = all(renderItem(item)).find(n => n.tag === "textarea");
  const png = new File([Uint8Array.from([1, 2, 3])], "shot.png", { type: "image/png" });
  let prevented = 0;
  // A paragraph copied from Word: the clipboard holds its text and a picture of it. It pastes as text.
  box.handlers.paste({ clipboardData: { files: [png], getData: (kind) => kind === "text/plain" ? "a paragraph" : "" }, preventDefault: () => prevented++ });
  const textPaste = { prevented, uploads: release.length };
  // A picture alone uploads. While it travels, Send is disabled, says why, and a click sends nothing.
  drafts.i1.reply = "see";
  const pasting = box.handlers.paste({ clipboardData: { files: [png], getData: () => "" }, preventDefault: () => prevented++ });
  let card = renderItem(item);
  const during = [button(card, "Send").disabled, textOf(card.querySelectorAll(".pending")[0])];
  await button(card, "Send").handlers.click();
  const writesDuring = writes.length;
  release.forEach(done => done()); await pasting;
  card = renderItem(item);
  const after = [button(card, "Send").disabled, textOf(card.querySelectorAll(".pending")[0])];
  await button(card, "Send").handlers.click();
  const sent = writes.slice();
  // A note on a card with files and no text is not sent, and says why.
  drafts["ask:s1"] = { reply: "", files: [{ id: "bcdefghij0123456789a.pdf", name: "notes.pdf", type: "application/pdf", size: 13 }] };
  await button(noteBox({ id: "s1", title: "S" }), "Send").handlers.click();
  console.log(JSON.stringify({ textPaste, prevented, during, writesDuring, after, sent, askNote: drafts["ask:s1"].fileNote, askWrites: writes.length - sent.length }));
})();
"""
        result = self.run_page_code(script)
        self.assertEqual(result["textPaste"], {"prevented": 0, "uploads": 0})
        self.assertEqual(result["prevented"], 1)
        self.assertEqual(result["during"], [True, "Uploading 1 file…"])
        self.assertEqual(result["writesDuring"], 0)
        self.assertEqual(result["after"], [False, "×"])
        self.assertEqual(result["sent"][0][0], "items/i1")
        self.assertEqual([f["id"] for f in result["sent"][0][1]["files"]], ["abcdefghij0123456789.png"])
        self.assertEqual(result["askNote"], "Write a line: it becomes the title.")
        self.assertEqual(result["askWrites"], 0)

    def test_page_send_banner_clears_after_the_server_comes_back(self):
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith(("const FILE_MAX_BYTES", "const SERVER_DOWN", "const COLLECTIONS"))]
        names = ["timed", "unseen", "fail", "clearSendFailure", "sendItem", "logTalk", "replyPatch", "acceptFiles", "isImageFile", "fileSize",
                 "fileLink", "fileLinks", "pendingFiles", "noteBox", "remindOffered", "whyNoReminder", "isRecurring", "enterSends", "start"]
        script = self.structure_script() + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, fn) { (this.handlers = this.handlers || {})[name] = fn; };
document.createTextNode = (text) => String(text);
globalThis.window = globalThis;
globalThis.setTimeout = () => 0; globalThis.clearTimeout = () => {};
// The write's outcome is set per step: "down" rejects as fetch does with no server, "refused" as the stand-in does
// for an HTTP refusal, "ok" goes through.
let outcome = "ok";
const write = async () => {
  if (outcome === "down") throw new TypeError("Failed to fetch");
  if (outcome === "refused") throw new Error("no document items/i1 to update");
  return { id: "new" };
};
// The store's snapshot and error callbacks. The test calls them as the stand-in's event stream does: the error when
// the connection drops (and on each failed retry), the snapshot once the server is back.
const snapshots = [], streamErrors = [];
const state = { canWrite: true, error: "", loaded: 0, items: [], talk: [], db: {
  doc: () => ({ update: write }),
  collection: () => ({ add: write, onSnapshot: (callback, onError) => { snapshots.push(callback); streamErrors.push(onError); } }) } };
const drafts = {}, editing = new Set(), reminding = {}, scheduling = {};
const noticeNew = () => {}, tick = () => {}, showEcho = () => {}, showMirror = () => {};
function render() {}
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const button = (node, label) => all(node).find(n => n.tag === "button" && textOf(n) === label);
const item = { id: "i1", stream: "s1" };
const reply = () => sendItem(item, { choice: "", reply: "hi" });
const note = async () => { drafts["ask:s1"] = { reply: "a note", files: [] }; await button(noteBox({ id: "s1", title: "S" }), "Send").handlers.click(); };
const lost = new Error("lost the connection to the board's server. Run /board in the session to start it again");
const disconnect = () => { for (const callback of streamErrors) callback(lost); };
const snapshot = () => { for (const callback of snapshots) callback({ docs: [] }); };
(async () => {
  start(); snapshot();
  const said = {};
  outcome = "down"; await reply(); said.down = state.error;
  outcome = "ok"; await reply(); said.afterSend = state.error;
  outcome = "down"; await note(); said.noteDown = state.error;
  disconnect(); said.afterStreamError = state.error;
  snapshot(); said.afterReconnect = state.error;
  outcome = "refused"; await reply(); said.refused = state.error;
  disconnect(); said.refusedAfterStreamError = state.error;
  snapshot(); said.refusedAfterReconnect = state.error;
  outcome = "refused"; await reply(); snapshot(); said.refusedAfterSnapshot = state.error;
  outcome = "ok"; await note(); said.afterNote = state.error;
  console.log(JSON.stringify(said));
})();
"""
        result = self.run_page_code(script)
        down = "The board's server is not running. Your text is kept; send it again after /board in the session."
        refused = "Could not save: no document items/i1 to update. Your text is still in the box."
        lost = "The board's store reported: lost the connection to the board's server. Run /board in the session to start it again"
        # No answer at all: the server is down. A later send that goes through clears it.
        self.assertEqual((result["down"], result["afterSend"]), (down, ""))
        # The stream's errors while the server stays down leave the text in place; the snapshot after the reconnect clears it.
        self.assertEqual((result["noteDown"], result["afterStreamError"], result["afterReconnect"]), (down, down, ""))
        # A refusal is replaced by the lost connection when the stream drops, and that goes with the snapshot.
        self.assertEqual((result["refused"], result["refusedAfterStreamError"], result["refusedAfterReconnect"]), (refused, lost, ""))
        # With no drop, a refusal stays through snapshots and goes with the next send that goes through.
        self.assertEqual((result["refusedAfterSnapshot"], result["afterNote"]), (refused, ""))

    def test_page_clear_send_failure_leaves_other_banners(self):
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const SERVER_DOWN")]
        script = "\n".join(consts) + "\n" + page_function("clearSendFailure", page) + """
const state = { error: "" };
function render() {}
const after = (banner) => { state.error = banner; clearSendFailure(); return state.error; };
const others = [
  "The board's store reported: lost the connection to the board's server. Run /board in the session to start it again",
  "The board's store reported: an error",
  "The board's store did not answer. Reload the page, or run /board in the session.",
  "Not saved: the card is done.",
  "Could not save the pin: refused. Pins are read-only for the rest of this visit.",
  "Could not save the order of the cards: no. The cards are back in their places.",
];
console.log(JSON.stringify({ others: others.map(after), kept: others, cleared: [after(SERVER_DOWN), after("Could not save: wrong token. Your text is still in the box.")] }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["others"], result["kept"])
        # The two banners a failed write leaves do clear, so the check above is not vacuous.
        self.assertEqual(result["cleared"], ["", ""])

    RECURRING_NAMES = ["isRecurring", "scheduleWords", "runTimeoutMs", "runStopped", "runUnderWay", "recurringNote", "markSchedule", "scheduleOf", "freshSchedule", "scheduleFields",
                       "openSchedule", "scheduleForm", "noteWrites", "writeRecurring", "pauseSchedule", "resumeSchedule", "runNow", "saveSchedule", "recurringButtons"]

    def recurring_consts(self, page):
        return "\n".join(line for line in page.splitlines() if line.startswith(("const DAY_NAMES", "const SCHEDULE_KINDS"))) + "\n"

    def test_page_result_card_number_back_link_and_order(self):
        page = PAGE.read_text()
        names = [name for name in self.RECURRING_NAMES if name not in ("isRecurring", "scheduleWords", "recurringNote", "markSchedule")]
        script = self.card_script(page) + self.recurring_consts(page) + "\n".join(page_function(name, page) for name in names + ["manualOrder"]) + """
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
const opened = [];
function openFromLog(s) { opened.push(s.id); }
const parent = { id: "nightly", no: 57, title: "Nightly suite", state: "parked", waitingOn: "the next run", due: "2099-01-01T09:00:00Z", atDue: "check",
                 repeat: { every: "daily", at: "09:00", tz: "UTC", paused: false } };
const child = { id: "r1", no: 57, sub: 1, parent: "nightly", title: "Nightly suite (W57): run 09:00", state: "you", run: { at: "2026-12-16T09:00:00Z", missed: 0 } };
state.streams = [parent, child];
const head = (s) => { expanded[s.id] = false; return renderStream(s).children[0]; };
const childHead = head(child);
const chip = all(childHead).find(n => n.className === "wno");
const back = all(childHead).find(n => String(n.className).includes("backlink"));
back.on.click();
const orphan = all(head(Object.assign({}, child, { parent: "gone" }))).filter(n => String(n.className).startsWith("stream-line")).map(n => [n.tag, textOf(n)]);
const cards = [{ id: "w57", no: 57 }, { id: "w57.1", no: 57, sub: 1 }, { id: "w58", no: 58 }, { id: "w57.2", no: 57, sub: 2 }];
console.log(JSON.stringify({ chip: textOf(chip), labels: [cardLabel(parent), cardLabel(child), cardLabel({ no: 3, sub: "1" })],
  back: [back.tag, textOf(back)], opened, orphan, newest: manualOrder(cards, []).map(c => c.id) }));
"""
        result = self.run_page_code(script)
        self.assertEqual(result["chip"], "W57.1")
        self.assertEqual(result["labels"], ["W57", "W57.1", "W3"])
        # The line under a result card's title opens its recurring card.
        self.assertEqual(result["back"], ["button", "From W57 Nightly suite, run 2026-12-16 09:00 UTC."])
        self.assertEqual(result["opened"], ["nightly"])
        self.assertEqual(result["orphan"], [["span", "From a recurring card that is gone, run 2026-12-16 09:00 UTC."]])
        # A new card goes on top in the manual order, the highest number first, and a result card above its parent.
        self.assertEqual(result["newest"], ["w58", "w57.2", "w57.1", "w57"])
        self.assertIn('const chip = e.card && hasNumber(e.card) ? el("span", "wno", cardLabel(e.card)) : el("span");', page)

    def split_script(self, page):
        """The split view's list and pane over card_script's renderStream, with storage, a click per element, and the
        list, the pane and the stacked view's archive fold found by id."""
        names = [name for name in self.RECURRING_NAMES if name not in ("isRecurring", "scheduleWords", "recurringNote", "markSchedule")]
        names += ["listRow", "pickSelected", "chooseCard", "selectCard", "showChosen", "drawSplit", "splitWidth", "storedChoice", "keepChoice", "cardPane"]
        consts = [line for line in page.splitlines() if line.startswith("const LIST_MIN_WIDTH")]
        return self.card_script(page) + self.recurring_consts(page) + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
FakeNode.prototype.replaceChildren = function (...nodes) { this.children = []; this.append(...nodes); this.scrollTop = 0; };
FakeNode.prototype.prepend = function (...n) { const kept = this.children; this.children = []; this.append(...n); this.children.push(...kept); };
const stored = {};
globalThis.localStorage = { getItem: (k) => k in stored ? stored[k] : null, setItem: (k, v) => { stored[k] = String(v); } };
// The pane scrolls the chosen card (#splitPane, here the same node as #streams); the Log goes at the list's end.
const list = new FakeNode("nav"), pane = new FakeNode("div"), archiveFold = { open: false }, logSec = new FakeNode("section");
list.scrollTop = 0; pane.scrollTop = 0;
document.getElementById = (id) => ({ splitList: list, streams: pane, splitPane: pane, archiveFold, logSec })[id];
document.documentElement = { dataset: { view: "split" } };
let chosenId = "";
const newest = []; function showNewest(id) { newest.push(id); }
Date.now = () => Date.UTC(2026, 11, 16, 12, 0);
const read = { updatedAt: "2026-12-16T10:00:00Z", readAt: "2026-12-16T10:00:00Z" };
// A row as { cls, current, lines }: the first and last lines as [class, text] per part, the summary as [class, text].
const rowOf = (s) => {
  const row = listRow(s);
  const lines = row.children.map(line => line.className === "rowline" ? shape(line).map(c => typeof c === "string" ? c : [c[1], c[2]]) : [line.className, textOf(line)]);
  return { cls: row.className, id: row.id, current: row["aria-current"] || "", lines };
};
"""

    def test_page_split_list_rows(self):
        page = PAGE.read_text()
        script = self.split_script(page) + """
const repeat = { every: "daily", at: "09:00", tz: "UTC", paused: false };
const cards = {
  parked: Object.assign({ id: "p", no: 5, title: "Wait for the review", state: "parked", waitingOn: "the review", due: "2026-12-17T09:00:00Z", atDue: "check", summary: "The patch is sent." }, read),
  overdue: Object.assign({ id: "o", no: 6, title: "Late", state: "parked", waitingOn: "a reply", due: "2026-12-15T09:00:00Z", atDue: "ask" }, read),
  recurring: Object.assign({ id: "nightly", no: 57, title: "Nightly suite", state: "parked", due: "2026-12-17T09:00:00Z", repeat, next: "Not shown" }, read),
  result: Object.assign({ id: "r1", no: 57, sub: 1, parent: "nightly", title: "Nightly suite (W57): run 09:00", state: "you", next: "Read the failures", run: { at: "2026-12-16T09:00:00Z" } }, read),
  needsNew: { id: "y", no: 7, title: "A very long title that the list cuts with an ellipsis", state: "you", summary: "Two ways to go.", updatedAt: "2026-12-16T11:00:00Z", readAt: "2026-12-16T10:00:00Z" },
  sending: Object.assign({ id: "s", no: 8, title: "Sent", state: "running" }, read),
  archived: Object.assign({ id: "z", no: 2, title: "Old", state: "done", archived: true, next: "Nothing left" }, read),
};
state.streams = Object.values(cards);
state.items = [{ id: "i1", stream: "r1", status: "open" }, { id: "i2", stream: "y", status: "open" }, { id: "i3", stream: "s", status: "answered", askedBy: "claude", repliedAt: "2026-12-16T11:30:00Z" }];
chosenId = "y";
const rows = {}, samePill = {};
for (const [name, s] of Object.entries(cards)) {
  rows[name] = rowOf(s);
  expanded[s.id] = false;
  const headPill = shape(renderStream(s).children[0])[0];
  samePill[name] = JSON.stringify(headPill) === JSON.stringify(shape(listRow(s).children[0])[s.no ? 2 : 1]);
}
const tips = Object.fromEntries(Object.entries(cards).map(([name, s]) => [name, listRow(s).title]));
const titleTips = Object.values(cards).map(s => listRow(s).children[0].children.find(n => n.className === "rowtitle").title);
console.log(JSON.stringify({ rows, samePill, tips, titleTips }));
"""
        result = self.run_page_code(script)
        rows = result["rows"]
        stamp = ["stream-meta", "12-16 10:00"]
        self.assertEqual(rows["parked"], {"cls": "splitrow", "id": "row-p", "current": "", "lines": [
            [["wno", "W5"], ["rowtitle", "Wait for the review"], ["pill parked", "parked"]],
            ["rowtext", "The patch is sent."],
            [["rowtext", "Parked. Waiting on the review. Due 2026-12-17 09:00 UTC."], stamp]]})
        self.assertEqual(rows["overdue"]["lines"][1], [["rowtext overdue", "Parked. Waiting on a reply. Due 2026-12-15 09:00 UTC. Overdue."], stamp])
        # A recurring card: the "scheduled" pill and its next run, not its `next`.
        self.assertEqual(rows["recurring"]["lines"][0][2], ["pill scheduled", "scheduled"])
        self.assertTrue(rows["recurring"]["lines"][1][0][1].startswith("Next run 2026-12-17 09:00 UTC. Repeats daily"), rows["recurring"])
        # A result card: its number under the recurring card's, its ask, its next step. The back line stays in the pane.
        self.assertEqual(rows["result"], {"cls": "splitrow need", "id": "row-r1", "current": "", "lines": [
            [["wno", "W57.1"], ["rowtitle", "Nightly suite (W57): run 09:00"], ["pill you", "your move"]],
            [["rowtext", "Read the failures"], stamp]]})
        # The chosen row is marked, its class the state's alone. No "needs you" and no "new" pill: "your move" and the
        # row's frame say both. A card with nothing next keeps its stamp at the right.
        self.assertEqual(rows["needsNew"], {"cls": "splitrow need", "id": "row-y", "current": "true", "lines": [
            [["wno", "W7"], ["rowtitle", "A very long title that the list cuts with an ellipsis"], ["pill you", "your move"]],
            ["rowtext", "Two ways to go."],
            [["rowtext", ""], ["stream-meta", "12-16 11:00"]]]})
        self.assertEqual(rows["sending"]["lines"][0][2], ["pill sending", "sent to Claude"])
        self.assertEqual(rows["archived"]["lines"], [[["wno", "W2"], ["rowtitle", "Old"], ["pill done", "done"]], [["rowtext", "Nothing left"], stamp]])
        # One pill for head and row: the row's pill is the head's, tooltip included, for every kind of card.
        self.assertEqual(result["samePill"], {name: True for name in rows})
        # The row's tooltip: the title, the summary and what comes next, whole, one to a line; the title's own is gone.
        self.assertEqual(result["tips"]["parked"], "Wait for the review\nThe patch is sent.\nParked. Waiting on the review. Due 2026-12-17 09:00 UTC.")
        self.assertEqual(result["tips"]["needsNew"], "A very long title that the list cuts with an ellipsis\nTwo ways to go.")
        self.assertEqual(result["tips"]["result"], "Nightly suite (W57): run 09:00\nRead the failures")
        self.assertTrue(result["tips"]["recurring"].startswith("Nightly suite\nNext run 2026-12-17 09:00 UTC. Repeats daily"), result["tips"]["recurring"])
        self.assertEqual(set(result["titleTips"]), {""})
        self.assertNotIn('"pill new"', json.dumps(rows))
        # The chosen row: the tint and a thicker frame in the row's own colour, no bar of another colour.
        page = PAGE.read_text()
        self.assertIn('.splitrow[aria-current="true"] { background: var(--accent-soft); border-width: 2px; padding: 7px 9px; }', page)
        self.assertNotIn("inset 3px", page)

    def test_page_split_selection_survives_a_rebuild_and_writes_no_read(self):
        page = PAGE.read_text()
        script = self.split_script(page) + """
const cardOf = (id, extra) => Object.assign({ id, no: id.charCodeAt(0), title: id.toUpperCase(), state: "idle" }, read, extra);
const a = cardOf("a"), b = cardOf("b"), c = cardOf("c"), z = cardOf("z", { archived: true, state: "done" });
state.streams = [a, b, c, z]; state.items = [];
manualOn = true;  // the pane's card has no drag handle all the same
const writes = [];
state.db = { doc: (path) => ({ set: () => writes.push(path), update: () => writes.push(path) }) };
const scrolls = []; globalThis.scrollTo = (x, y) => scrolls.push(y);
const look = () => ({ chosen: chosenId, stored: stored["board-split-selected"] || null, scrollTop: list.scrollTop,
  pane: pane.children.map(n => [n.dataset.stream, n.children[0].tag, n.children[0]["aria-expanded"], n.children[0].children.some(x => x.className === "grip")]),
  current: list.querySelectorAll(".splitrow").filter(r => r["aria-current"] === "true").map(r => r.dataset.stream),
  archive: list.children.filter(n => n.tag === "details").map(d => [d.open, textOf(d.children[0]), d.children[1].children.map(r => r.dataset.stream)]),
  logLast: list.children[list.children.length - 1] === logSec });
const firstFell = drawSplit([a, b, c], [z]); const first = look();
// A click on b's row chooses it: kept in this browser, the pane scrolls to its top, nothing is written to the board.
pane.scrollTop = 50; list.children[1].on.click(); const clickTop = pane.scrollTop; drawSplit([a, b, c], [z]); const clicked = look();
const clickWrites = writes.slice(), clickScrolls = scrolls.slice();
pane.scrollTop = 50; list.children[1].on.click(); const sameAgain = [pane.scrollTop, scrolls.length];
// A card left on its Chat tab opens at its newest line, as in the stacked view.
tabs.c = "talk"; list.children[2].on.click(); const chat = [chosenId, newest.slice()]; chooseCard("b");
// A snapshot update while the list is scrolled: b has news and moves first. b stays chosen, the list keeps its scroll.
list.scrollTop = 120; b.updatedAt = "2026-12-16T11:00:00Z";
const updateFell = drawSplit([b, a, c], [z]); const updated = look();
// b archived while the archive fold is closed: the first card shows. The kept choice is b's still.
b.archived = true; const archivedFell = drawSplit([a, c], [b, z]); const archived = look();
// With the fold open an archived card stays in the list and can be chosen.
archiveFold.open = true; chooseCard("z"); drawSplit([a, c], [b, z]); const archiveOpen = look();
drawSplit([], []); const empty = look();
console.log(JSON.stringify({ first, clicked, clickTop, clickWrites, clickScrolls, sameAgain, chat, fell: [firstFell, updateFell, archivedFell], updated, archived, archiveOpen, empty,
  pick: [pickSelected(["a", "b"], "b"), pickSelected(["a", "b"], "gone"), pickSelected([], "a")],
  width: [splitWidth(100, 1200), splitWidth(400, 1200), splitWidth(900, 1200), splitWidth(300.4, 1200)] }));
"""
        result = self.run_page_code(script)
        # No choice kept: the first card, open in the pane, its head a plain block with no drag handle.
        self.assertEqual(result["first"], {"chosen": "a", "stored": None, "scrollTop": 0, "pane": [["a", "div", "true", False]], "current": ["a"],
                                           "archive": [[False, "Archive (1)", ["z"]]], "logLast": True})
        self.assertEqual((result["clicked"]["chosen"], result["clicked"]["stored"], result["clicked"]["pane"][0][0], result["clicked"]["current"]), ("b", "b", "b", ["b"]))
        self.assertEqual(result["clickWrites"], [])
        # The pane goes to its top; the window does not move.
        self.assertEqual((result["clickTop"], result["clickScrolls"]), (0, []))
        self.assertEqual(result["sameAgain"], [50, 0])  # the row already chosen: no scroll
        self.assertEqual(result["chat"], ["c", ["c"]])
        # drawSplit says when the chosen card fell back to another (none kept, archived), not on an update that keeps it.
        self.assertEqual(result["fell"], [True, False, True])
        self.assertEqual((result["updated"]["chosen"], result["updated"]["scrollTop"], result["updated"]["pane"][0][0]), ("b", 120, "b"))
        self.assertEqual((result["archived"]["chosen"], result["archived"]["stored"], result["archived"]["pane"][0][0]), ("a", "b", "a"))
        self.assertEqual((result["archiveOpen"]["chosen"], result["archiveOpen"]["pane"][0][0], result["archiveOpen"]["archive"]), ("z", "z", [[True, "Archive (2)", ["b", "z"]]]))
        self.assertEqual((result["empty"]["chosen"], result["empty"]["pane"]), ("", []))
        self.assertEqual(result["pick"], ["b", "a", ""])
        # At least 240, at most half the page, in whole pixels.
        self.assertEqual(result["width"], [240, 400, 600, 300])
        self.assertNotIn("reads/", page_function("selectCard", page) + page_function("chooseCard", page) + page_function("listRow", page) + page_function("drawSplit", page))

    def test_page_split_render_keeps_the_list_scroll_and_shows_a_fallback_at_its_top(self):
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const COLLECTIONS")]
        script = self.split_script(page) + "\n".join(consts) + "\n" + page_function("render", page) + """
// render() with the parts around the cards stood in for, in split view.
let dragging = false;
state.loaded = COLLECTIONS.length; state.error = "";
const noop = () => {};
const readingAnchor = () => null, liveCards = () => [], drawView = noop, watchCardParts = noop, drawSessionTabs = noop, renderBar = noop, drawSessionChoice = noop, renderLog = noop;
const chosenSession = () => null, inSession = () => true, liveOrder = (cards) => cards.slice(), splitShown = () => true;
const fixed = { err: new FakeNode("div"), archiveSec: new FakeNode("section"), archiveSum: new FakeNode("summary"), archive: new FakeNode("div") };
const find = (n, id) => { if (n.id === id) return n; for (const c of n.children) if (c instanceof FakeNode) { const f = find(c, id); if (f) return f; } return null; };
document.getElementById = (id) => ({ splitList: list, streams: pane, splitPane: pane, archiveFold, logSec })[id] || fixed[id] || find(list, id) || find(pane, id);
FakeNode.prototype.closest = function (selector) { for (let n = this; n; n = n.parent) if ("#" + n.id === selector) return n; return null; };
list.id = "splitList";
// The browser scrolls a focused row into view: here that moves the list to its top, unless asked not to scroll.
const focused = [];
FakeNode.prototype.focus = function (options) { focused.push([this.id, !!(options && options.preventScroll)]); if (!(options && options.preventScroll) && this.closest("#splitList")) list.scrollTop = 0; document.activeElement = this; };
const scrolls = []; globalThis.scrollY = 300; globalThis.scrollTo = (x, y) => scrolls.push(y); globalThis.scrollBy = noop;
const cardOf = (id) => Object.assign({ id, no: id.charCodeAt(0), title: id.toUpperCase(), state: "idle" }, read);
const a = cardOf("a"), b = cardOf("b"), c = cardOf("c");
state.streams = [a, b, c]; state.items = [];
chooseCard("b"); render();
// A live update while b's row has the focus and the list and the pane are scrolled. The stand-in drops a container's
// scroll when its children are replaced, so the pane keeps its scroll only if render puts it back.
document.activeElement = document.getElementById("row-b"); list.scrollTop = 120; pane.scrollTop = 80; scrolls.length = 0;
c.updatedAt = "2026-12-16T11:00:00Z"; render();
const update = { chosen: chosenId, scrollTop: list.scrollTop, paneTop: pane.scrollTop, focused: focused.slice(-1)[0], scrolls: scrolls.slice() };
// b archived by Claude while the pane is scrolled down: a, the first card, shows at its top; a's Chat at its newest line.
document.activeElement = null; scrolls.length = 0; pane.scrollTop = 80; tabs.a = "talk"; b.archived = true; render();
const fallback = { chosen: chosenId, stored: stored["board-split-selected"], paneTop: pane.scrollTop, scrolls: scrolls.slice(), newest: newest.slice(), pane: pane.children.map(n => n.dataset.stream) };
console.log(JSON.stringify({ update, fallback }));
"""
        result = self.run_page_code(script)
        # The row takes the focus back without scrolling, the list and the pane keep their scroll; the window is not scrolled.
        self.assertEqual(result["update"], {"chosen": "b", "scrollTop": 120, "paneTop": 80, "focused": ["row-b", True], "scrolls": []})
        # The pane goes to the new card's top; its Chat opens at the newest line. The kept choice stays.
        self.assertEqual(result["fallback"], {"chosen": "a", "stored": "b", "paneTop": 0, "scrolls": [], "newest": ["a"], "pane": ["a"]})

    def test_page_split_view_toggle(self):
        page = PAGE.read_text()
        consts = [line for line in page.splitlines() if line.startswith("const VIEWS")]
        script = "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in ["storedChoice", "keepChoice", "splitShown", "drawView", "setView"]) + """
const stored = {};
globalThis.localStorage = { getItem: (k) => k in stored ? stored[k] : null, setItem: (k, v) => { stored[k] = String(v); } };
const nodes = {};
const node = (id) => {
  if (!nodes[id]) { const n = { hidden: false, title: "", attrs: {}, on: false, id }; n.setAttribute = (k, v) => { n.attrs[k] = v; }; n.classList = { toggle: (c, force) => { n.on = force; } }; n.after = (x) => { x.previousElementSibling = n; }; nodes[id] = n; }
  return nodes[id];
};
globalThis.document = { getElementById: node, documentElement: { dataset: {} } };
let viewChoice = storedChoice("board-view", VIEWS, "stacked");
let fits = true; const splitFits = () => fits;
function render() { drawView(); }
const look = () => ({ view: viewChoice, stored: stored["board-view"] || null, toggle: [nodes.viewToggle.hidden, nodes.viewToggle.title, nodes.viewToggle.attrs["aria-label"]],
  icons: [nodes.splitIcon.hidden, nodes.stackIcon.hidden], collapse: nodes.collapseAll.hidden, expand: nodes.expandAll.hidden,
  list: nodes.splitList.hidden, handle: nodes.splitHandle.hidden, split: nodes.split.on, root: document.documentElement.dataset.view || null,
  logAfter: (nodes.logSec.previousElementSibling || {}).id || null });
const drop = () => { nodes.logSec.previousElementSibling = null; };
render(); const start = look();
drop(); setView("split"); const split = look();
fits = false; render(); const narrow = look();
fits = true; setView("stacked"); const back = look();
stored["board-view"] = "split"; const reload = storedChoice("board-view", VIEWS, "stacked");
stored["board-view"] = "grid"; const unknown = storedChoice("board-view", VIEWS, "stacked");
console.log(JSON.stringify({ start, split, narrow, back, reload, unknown }));
"""
        result = self.run_page_code(script)
        stacked = {"view": "stacked", "stored": None, "toggle": [False, "Split view", "Split view"], "icons": [False, True], "collapse": False, "expand": False,
                   "list": True, "handle": True, "split": False, "root": None, "logAfter": "archiveSec"}
        self.assertEqual(result["start"], stacked)
        # Split: the choice is kept, the toggle offers the stacked view, Collapse all and Expand all go, the Width cap goes.
        # The Log is left where drawSplit puts it, at the list's end.
        self.assertEqual(result["split"], {"view": "split", "stored": "split", "toggle": [False, "Stacked view", "Stacked view"], "icons": [True, False],
                                           "collapse": True, "expand": True, "list": False, "handle": False, "split": True, "root": "split", "logAfter": None})
        # A page under 720 of its own pixels: the stacked view and no toggle, the choice kept.
        self.assertEqual(result["narrow"], dict(stacked, view="split", stored="split", toggle=[True, "Split view", "Split view"]))
        self.assertEqual(result["back"], dict(stacked, stored="stacked"))
        self.assertEqual((result["reload"], result["unknown"]), ("split", "stacked"))
        # The toggle sits after Expand all in the tools; the list, the handle and the pane hold the page's own cards.
        self.assertLess(page.index('id="expandAll"'), page.index('id="viewToggle"'))
        self.assertLess(page.index('id="viewToggle"'), page.index('id="menuWrap"'))
        self.assertIn("function splitFits() { return window.innerWidth / pageZoom() >= SPLIT_MIN_PAGE; }", page)
        self.assertIn("const SPLIT_MIN_PAGE = 720;", page)
        self.assertIn("fitHeader(); followSplitFit(); showMenu(true);", page)
        self.assertIn(':root[data-view="split"] .wrap { max-width: none; }', page)
        self.assertIn("clamp(240px, var(--list-w, calc(100% / 3)), 50%)", page)
        self.assertIn("if (split) fellBack = drawSplit(live, old); else sb.replaceChildren(...live.map(s => renderStream(s)));", page)
        # map() passes the index second, which renderStream would take for inPane.
        self.assertNotIn("map(renderStream)", page)
        self.assertIn('const card = ev.target.closest && ev.target.closest(".stream, .splitrow");', page)
        self.assertIn('expanded[s.id] = true; chooseCard(s.id);', page_function("openFromLog", page))

    def test_page_split_scroll_helpers_scroll_the_pane_and_the_stacked_view_the_window(self):
        page = PAGE.read_text()
        names = ["showLines", "showNewest", "keepCardInView", "scrollToTarget", "showChosen", "cardPane", "cardsTop", "cardsBottom", "scrollCards", "headScroll",
                 "centredScroll", "stuckHeight", "headerBottom"]
        script = "\n".join(page_function(name, page) for name in names) + """
// Window pixels: the sticky page header ends at 100 and the window at 700; in split view the pane spans 100 to 700.
// The card's title row (50), tab row (40) and note box (60) stick. The Size zoom is 1.25.
const rect = (top, height) => ({ top, bottom: top + height, height });
const pageZoom = () => 1.25;
const calls = [];
globalThis.window = globalThis; globalThis.innerHeight = 700; globalThis.scrollY = 1000;
globalThis.scrollBy = (x, y) => calls.push(["window.scrollBy", y]);
globalThis.scrollTo = (options) => calls.push(["window.scrollTo", options]);
const pane = { top: 0, get scrollTop() { return this.top; }, set scrollTop(v) { calls.push(["pane.scrollTop", v]); this.top = v; },
  scrollBy(options) { calls.push(["pane.scrollBy", options]); }, getBoundingClientRect: () => rect(100, 600) };
const part = (height) => ({ getBoundingClientRect: () => rect(0, height), contains: () => false });
const pageHead = part(100), head = part(50), tabsRow = part(40), notebar = part(60), scene = { getBoundingClientRect: () => rect(500, 400) };
const sticky = new Set([pageHead, head, tabsRow, notebar]);
globalThis.getComputedStyle = (node) => ({ position: sticky.has(node) ? "sticky" : "static" });
const card = { getBoundingClientRect: () => rect(-300, 700),
  querySelector: (s) => ({ ".scene": scene, ".notebar": notebar, ":scope > .stream-head": head, ":scope > .tabs": tabsRow })[s] || null };
head.closest = () => card;
const target = { isConnected: true, getBoundingClientRect: () => rect(1000, 40), closest: (s) => s === ".stream" ? card : null };
// A chat line at 300 before "Show 10 earlier" and at 420 after.
const talkBox = { firstElementChild: { id: "t1", getBoundingClientRect: () => rect(300, 20) } }, lineAfter = { getBoundingClientRect: () => rect(420, 20) };
globalThis.document = { documentElement: { dataset: {} }, getElementById: (id) => ({ "head-a": head, splitPane: pane, pageHead, "talk-a": talkBox, t1: lineAfter })[id] || null };
const tabs = { a: "talk" };
const chatOf = () => ({ first: "" }), chatLines = () => [], chatStart = () => 0;
function render() {}
const run = async () => {
  const out = {};
  for (const view of ["split", "stacked"]) {
    if (view === "split") document.documentElement.dataset.view = "split"; else delete document.documentElement.dataset.view;
    const each = {};
    const step = async (name, act) => { calls.length = 0; pane.top = 0; await act(); each[name] = calls.slice(); };
    await step("showLines", () => showLines("a", "x"));
    await step("showNewest", () => showNewest("a"));
    await step("keepCardInView", () => keepCardInView("a"));
    await step("scrollToTarget", async () => { scrollToTarget(target); await new Promise(r => setTimeout(r, 10)); });
    await step("showChosen", () => showChosen("a"));
    out[view] = each;
  }
  console.log(JSON.stringify(out));
};
run();
"""
        result = self.run_page_code(script)
        # Split view: every helper scrolls the pane, by window pixels over the zoom (120, 260, -300 and 605 window
        # pixels), measured against the pane's top and bottom; the window never scrolls.
        self.assertEqual(result["split"], {
            "showLines": [["pane.scrollTop", 96]],
            "showNewest": [["pane.scrollTop", 208]],
            "keepCardInView": [["pane.scrollTop", -240]],
            "scrollToTarget": [["pane.scrollBy", {"top": 484, "behavior": "smooth"}]],
            "showChosen": [["pane.scrollTop", 0], ["pane.scrollTop", 208]]})
        # Stacked view: the window, as in 0.26.0, measured against the sticky header and the window; the pane untouched.
        self.assertEqual(result["stacked"], {
            "showLines": [["window.scrollBy", 120]],
            "showNewest": [["window.scrollBy", 260]],
            "keepCardInView": [["window.scrollBy", -300]],
            "scrollToTarget": [["window.scrollTo", {"top": 1605, "behavior": "smooth"}]],
            "showChosen": [["window.scrollBy", 260]]})
        # The page does not scroll in split view: the body is the window's height, the list and the pane scroll, and a
        # card's sticky title row and tabs stick at the pane's top. The header's rows sit closer together.
        for rule in [':root[data-view="split"] body { box-sizing: border-box; margin-block: 8px; height: calc(100vh / var(--page-zoom, 1) - 16px); padding-bottom: 12px; }',
                     '.split.on { flex: 1 1 auto; min-height: 240px; display: grid;',
                     ':root[data-view="split"] .wrap { height: 100%; gap: 8px; }',
                     ':root[data-view="split"] .pagehead { gap: 6px; }',
                     ':root[data-view="split"] .pagehead.sticky { padding-bottom: 0; }',
                     ':root[data-view="split"] header.top { padding-bottom: 6px; }',
                     '.split.on .splitpane { overflow-y: auto; min-height: 0; --head-h: 0px; }',
                     '.splitlist { overflow-y: auto; display: flex; flex-direction: column; gap: 6px; min-width: 0; min-height: 0; padding: 1px; }']:
            self.assertIn(rule, page)
        self.assertNotIn(".splitlist, .splithandle { position: sticky", page)
        # render keeps the pane's scroll, and reads no anchor there; a log line leaves the list where it is.
        render_source = page_function("render", page)
        self.assertIn("const pane = cardPane(), y = pane ? pane.scrollTop : window.scrollY;", render_source)
        self.assertIn("if (paneNow) paneNow.scrollTop = pane ? y : 0;", render_source)
        self.assertNotIn("showRow", page_function("openFromLog", page))
        # Only a split too short for the list and the pane (an open New work stream form) lets the page scroll.
        self.assertNotIn("overflow: hidden; }\n:root[data-view=\"split\"] .wrap", page)
        # A log line's card starts at its top in the pane before the jump to its head.
        from_log = page_function("openFromLog", page)
        self.assertLess(from_log.index("if (cardPane()) showChosen(s.id);"), from_log.index("scrollToTarget(head)"))

    def test_page_closes_a_session_tab(self):
        self.start_server()
        self.write({"op": "set", "collection": "streams", "doc_id": "a", "data": {"no": 1, "title": "Home card"}},
                   {"op": "set", "collection": "streams", "doc_id": "b", "data": {"no": 2, "title": "Zed one", "owner": "zed"}},
                   {"op": "set", "collection": "streams", "doc_id": "c", "data": {"no": 3, "title": "Zed old", "owner": "zed", "archived": True}},
                   {"op": "set", "collection": "streams", "doc_id": "d", "data": {"no": 4, "title": "Yan one", "owner": "yan"}},
                   {"op": "set", "collection": "streams", "doc_id": "e", "data": {"no": 5, "title": "Zed two", "owner": "zed"}},
                   {"op": "set", "collection": "streams", "doc_id": "f", "data": {"no": 6, "title": "Home named", "owner": "home"}},
                   {"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "e", "status": "open", "askedBy": "claude"}})
        zed_events, zed = self.open_stream("waiter", "zed")
        page = PAGE.read_text()
        script = self.NODE_PRELUDE + self.session_tabs_script(page) + """
const token = process.argv[4];
const posted = [];
globalThis.fetch = (path, options) => { if (options && options.method === "POST") posted.push([path, JSON.parse(options.body)]); return realFetch(base + path, options); };
eval(fs.readFileSync(standInPath, "utf8"));
const tick = () => new Promise(r => setTimeout(r, 50));
async function load() {
  for (const c of ["streams", "items"]) state[c] = (await (await realFetch(base + "/api/docs/" + c, { headers: { "X-Board-Token": token } })).json()).docs.map(d => Object.assign({ id: d.id }, d.data));
  render();
}
const closer = (name) => (wrapOf(name) || { children: [] }).children.find(n => n.className === "titlepen tabclose");
const askOf = (name) => row.children.map(w => w.children[0]).find(n => n && n.className === "tabask");
(async () => {
  state.db = await window.claude.use("db");
  listening = { sessions: ["home", "zed"], home: "" };
  await load();
  const result = {};
  // Before the server names the home session, no tab has an x.
  result.unnamedHome = all(row).filter(n => n.className === "titlepen tabclose").length;
  listening = { sessions: ["home", "zed"], home: "home" }; render();
  result.closers = { all: [row.children[0], ...all(row.children[0])].some(n => n.className === "titlepen tabclose"), home: !!closer("home"), zed: !!closer("zed"), yan: !!closer("yan") };
  // The x asks in the tab's place, with the Cancel button focused; Cancel writes nothing and puts the tab back.
  closer("zed").on.click();
  const ask = askOf("zed");
  result.asked = [textOf(ask.children[0]), ask.children.slice(1).map(n => textOf(n)), document.activeElement && document.activeElement.id];
  ask.children[2].on.click(); await tick(); await load();
  result.cancelled = [posted.length, !!closer("zed"), !!askOf("zed")];
  // Close: zed's two open cards in one write, then zed's waiter is ended.
  closer("zed").on.click(); askOf("zed").children[1].on.click(); await tick(); await load();
  result.closed = posted.slice();
  // yan has no waiter: its card is archived and the server is not asked.
  posted.length = 0;
  closer("yan").on.click(); result.yanAsk = textOf(askOf("yan").children[0]); askOf("yan").children[1].on.click(); await tick(); await load();
  result.yan = posted.map(p => p[0]);
  // The home session's tab never closes, even when asked in code.
  posted.length = 0; await closeSessionTab("home"); await tick(); result.home = posted.length;
  // A label shows in the question; a single card reads in the singular; a session with no open card says so.
  state.meta = [{ id: "sessionLabels", labels: { zed: "Build" } }];
  result.questions = [closeTabQuestion("Build", 1, 0), closeTabQuestion("Build", 2, 3), closeTabQuestion("zed", 0, 0)];
  result.error = state.error;
  console.log(JSON.stringify(result));
})();
"""
        result = self.run_node(script, self.info["token"])
        # An x on the other sessions' tabs only: not on All, not on the home session's.
        self.assertEqual(result["closers"], {"all": False, "home": False, "zed": True, "yan": True})
        self.assertEqual(result["unnamedHome"], 0)
        self.assertEqual(result["asked"], ["Close the tab of zed? Its 2 open cards (1 ask waiting for you) go to the archive; \u201cBring back to the board\u201d brings them back.",
                                           ["Close", "Cancel"], "tabclose-cancel"])
        self.assertEqual(result["cancelled"], [0, True, False])
        self.assertEqual(result["closed"], [
            ["/api/write", {"writes": [{"op": "update", "collection": "streams", "doc_id": "b", "data": {"archived": True}},
                                       {"op": "update", "collection": "streams", "doc_id": "e", "data": {"archived": True}}]}],
            ["/api/end-waiter", {"session": "zed"}]])
        self.assertEqual(result["yanAsk"], "Close the tab of yan? Its 1 open card goes to the archive; \u201cBring back to the board\u201d brings it back.")
        # yan has no waiter connected: the server is asked all the same, and ends yan's next waiter.
        self.assertEqual(result["yan"], ["/api/write", "/api/end-waiter"])
        self.assertEqual(result["home"], 0)
        self.assertEqual(result["questions"], ["Close the tab of Build? Its 1 open card goes to the archive; \u201cBring back to the board\u201d brings it back.",
                                               "Close the tab of Build? Its 2 open cards (3 asks waiting for you) go to the archive; \u201cBring back to the board\u201d brings them back.",
                                               "Close the tab of zed? It has no open cards."])
        self.assertEqual(result["error"], "")
        # On the board: exactly those cards archived, each keeping its owner; the home card untouched.
        cards = {doc["id"]: doc["data"] for doc in self.call("GET", "/api/docs/streams")[1]["docs"]}
        self.assertEqual({cid: (card.get("owner"), card.get("archived", False)) for cid, card in cards.items()},
                         {"a": (None, False), "b": ("zed", True), "c": ("zed", True), "d": ("yan", True), "e": ("zed", True), "f": ("home", False)})
        self.assertTrue(wait_until(lambda: ("tabclosed", {}) in zed_events, 5), str(zed_events[-2:]))
        zed.shutdown(socket.SHUT_RDWR)

    def test_page_recurring_card_line_buttons_and_no_reminder(self):
        page = PAGE.read_text()
        names = [name for name in self.RECURRING_NAMES if name not in ("isRecurring", "scheduleWords", "recurringNote", "markSchedule")]
        script = self.card_script(page) + self.recurring_consts(page) + "\n".join(page_function(name, page) for name in names + ["parkedNote", "markParked"]) + """
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
Date.now = () => Date.UTC(2026, 11, 16, 12, 0);
applyZone("Asia/Jerusalem");
const repeat = { every: "daily", at: "09:00", tz: "Europe/London", paused: false };
const cardOf = (id, fields, extra) => Object.assign({ id, no: 1, title: id, repeat: Object.assign({}, repeat, extra) }, fields);
const parkedFields = { state: "parked", waitingOn: "the next run", due: "2026-12-17T09:00:00Z", atDue: "check" };
const cards = {
  parked: cardOf("parked", parkedFields),
  late: cardOf("late", Object.assign({}, parkedFields, { due: "2026-12-16T09:00:00Z" })),
  paused: cardOf("paused", { state: "idle" }, { paused: true }),
  running: cardOf("running", { state: "running" }, { every: "hours", hours: 6, running: true, runStartedAt: "2026-12-16T11:00:00Z" }),
  // An hourly run started three hours ago is past its two hour timeout.
  stuck: cardOf("stuck", { state: "running" }, { every: "hours", hours: 1, running: true, runStartedAt: "2026-12-16T09:00:00Z" }),
  unset: cardOf("unset", { state: "idle" }, { every: "weekly", day: 0 }),
};
state.streams = Object.values(cards);
const drawCard = (s) => { expanded[s.id] = true; return renderStream(s); };
const result = {};
for (const [name, s] of Object.entries(cards)) {
  const node = drawCard(s);
  const head = node.children[0];
  result[name] = { lines: all(head).filter(n => String(n.className).startsWith("stream-line")).map(n => [n.tag, textOf(n)]),
                   tooltip: all(head).find(n => n.className === "stream-title").title,
                   buttons: all(all(node).find(n => n.className === "noterow")).filter(n => n.tag === "button").map(textOf),
                   remind: remindOffered(s) };
}
// A recurring card that is not parked is not offered the reminder either, and the reason says why.
result.why = whyNoReminder(cards.paused, false);
console.log(JSON.stringify(result));
"""
        result = self.run_page_code(script)
        london = " Repeats daily at 09:00 Europe/London."
        self.assertEqual(result["parked"]["lines"], [["span", "Next run 2026-12-17 11:00 GMT+2." + london]])
        self.assertEqual(result["parked"]["tooltip"], "Next run 2026-12-17 11:00 GMT+2." + london)
        self.assertEqual(result["late"]["lines"], [["span", "Next run 2026-12-16 11:00 GMT+2. Waiting for a session to run it." + london]])
        self.assertEqual(result["paused"]["lines"], [["span", "Paused." + london]])
        self.assertEqual(result["running"]["lines"], [["span", "Running now. Repeats every 6 hours."]])
        self.assertEqual(result["stuck"]["lines"], [["span", "The run of 2026-12-16 11:00 GMT+2 did not finish: Claude clears it at its next turn. Repeats every hour."]])
        self.assertEqual(result["stuck"]["buttons"], ["Send", "Pause", "Run now", "Edit schedule"])
        self.assertEqual(result["unset"]["lines"], [["span", "Next run not set yet: Claude sets it at its next turn. Repeats weekly on Monday at 09:00 Europe/London."]])
        # No Remind me and no reminder line on any of them; Pause or Resume, Run now when it may run, Edit schedule.
        self.assertEqual(result["parked"]["buttons"], ["Send", "Pause", "Run now", "Edit schedule"])
        self.assertEqual(result["late"]["buttons"], ["Send", "Pause", "Run now", "Edit schedule"])
        self.assertEqual(result["paused"]["buttons"], ["Send", "Resume", "Edit schedule"])
        self.assertEqual(result["running"]["buttons"], ["Send", "Pause", "Edit schedule"])
        self.assertEqual(result["unset"]["buttons"], ["Send", "Pause", "Run now", "Edit schedule"])
        self.assertEqual({name: case["remind"] for name, case in result.items() if name != "why"}, {name: False for name in ["parked", "late", "paused", "running", "stuck", "unset"]})
        self.assertEqual(result["why"], "the card repeats on a schedule")

    def test_page_recurring_run_lines_show_in_the_chosen_zone(self):
        script = self.structure_script() + "\n".join(page_function(name) for name in ["timed", "updatesFace", "acceptFiles", "pendingFiles", "cardSession", "renderBlocks", "blockText", "tableParts"]) + """
applyZone("Asia/Jerusalem");
document.createTextNode = (text) => String(text);
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
const drafts = {};
const render = () => {};
globalThis.window = globalThis;
const pinnable = (node) => node;
const listening = { sessions: [], home: "home" };
const waits = () => true;
let fullOn = false;
const turnOf = () => null, fullTextBox = () => el("div"), cardTurns = () => [];
const state = { items: [], talk: [] };
const card = { id: "n", no: 57, title: "Nightly", state: "parked", repeat: { every: "daily", at: "09:00", tz: "UTC" },
  blocks: [{ t: "h", v: "Runs" }, { t: "list", v: ["2026-12-16 09:00 UTC opened W57.3", "2026-12-15 09:00 UTC nothing new"] }] };
console.log(JSON.stringify(textOf(updatesFace(card, { unread: false, readAt: "", rank: 2 }))));
"""
        self.assertEqual(self.run_page_code(script), "Runs2026-12-16 11:00 GMT+2 opened W57.32026-12-15 11:00 GMT+2 nothing new")

    def recurring_server_script(self, page):
        """The recurring card code over this server's stand-in, with each card's note row and schedule form drawn."""
        return self.remind_server_script(page) + self.recurring_consts(page) + "\n".join(page_function(name, page) for name in self.RECURRING_NAMES) + """
function cardLabel(s) { return "W" + s.no; }
function openFromLog() {}
let rows = {};
render = function () { rows = {}; forms = {}; for (const s of state.streams) { rows[s.id] = recurringButtons(s); if (s.id in scheduling) forms[s.id] = scheduleForm(s); } };
const click = (id, label) => rows[id].find(b => textOf(b) === label).on.click();
const field = (id, name) => all(forms[id]).find(n => n.id === "sched-" + name + "-" + id);
async function loadAll() { state.items = (await read("/api/docs/items")).docs.map(d => Object.assign({ id: d.id }, d.data)); await load(); }
"""

    def test_page_recurring_controls_write_one_batch_each(self):
        self.start_server()
        page = PAGE.read_text()
        due = utc_in(7200)[:19] + "Z"
        self.write({"op": "set", "collection": "streams", "doc_id": "p", "data": dict(recurring("P", 1), due=due)},
                   {"op": "set", "collection": "streams", "doc_id": "q", "data": dict(recurring("Q", 2), due=due)},
                   {"op": "set", "collection": "streams", "doc_id": "u", "data": {"no": 3, "title": "U", "state": "idle", "repeat": recurring("U", 3)["repeat"]}},
                   {"op": "set", "collection": "streams", "doc_id": "s", "data": {"no": 4, "title": "S", "state": "running", "repeat": recurring("S", 4, every="hours", hours=1, at=None, running=True, runStartedAt=utc_in(-3 * 3600)[:19] + "Z")["repeat"]}})
        script = self.recurring_server_script(page) + """
(async () => {
  state.db = await window.claude.use("db");
  await loadAll();
  const result = {};
  click("p", "Pause"); await tick(); await loadAll();
  result.paused = card("p");
  click("p", "Resume"); await tick(); await loadAll();
  result.resumed = card("p"); result.itemsAfterResume = state.items.map(i => [i.stream, i.kind, i.askedBy, i.status, i.reply]);
  const before = Date.now();
  click("q", "Run now"); click("u", "Run now"); await tick(); await loadAll();
  result.runNow = [card("q"), card("u"), before];
  // Edit schedule: a zone this browser does not know is not saved; a weekly schedule is.
  click("q", "Edit schedule");
  result.formFields = all(forms.q).filter(n => ["select", "input"].includes(n.tag)).map(n => [n.tag, n.id, String(n.value)]);
  field("q", "every").value = "weekly"; field("q", "every").on.change();
  field("q", "tz").value = "Mars/Olympus"; field("q", "tz").on.input();
  const sentBefore = posted.length;
  await saveSchedule("q");
  result.refused = [textOf(all(forms.q).find(n => n.className === "wait")), posted.length - sentBefore];
  field("q", "day").value = "4"; field("q", "day").on.change();
  field("q", "at").value = "07:30"; field("q", "at").on.input();
  field("q", "tz").value = "America/New_York"; field("q", "tz").on.input();
  await saveSchedule("q"); await tick(); await loadAll();
  result.edited = card("q"); result.editOpen = "q" in scheduling;
  result.notes = state.items.map(i => [i.stream, i.reply]);
  result.talk = (await read("/api/docs/talk")).docs.map(d => [d.data.stream, d.data.who, d.data.kind, d.data.text]).sort();
  result.writes = posted.map(body => body.writes.map(w => [w.op, w.collection, Object.keys(w.data).sort().join(" ")]));
  // Pause on a card whose run stopped without finishing clears the run.
  click("s", "Pause"); await tick(); await loadAll();
  result.stuck = card("s");
  console.log(JSON.stringify(result));
})();
"""
        result = self.run_node(script, self.info["token"])
        pick = lambda card, keys: {k: card.get(k) for k in keys}
        self.assertEqual(result["stuck"]["state"], "idle")
        self.assertEqual(pick(result["stuck"]["repeat"], ["paused", "running", "runStartedAt"]), {"paused": True, "running": False, "runStartedAt": None})
        parking = ["state", "waitingOn", "due", "atDue", "dueHandled"]
        # Pause takes the card out of parking, with a resume line, so `board.py check` has nothing to say.
        self.assertEqual(pick(result["paused"], parking), {"state": "idle", "waitingOn": None, "due": None, "atDue": None, "dueHandled": None})
        self.assertIs(result["paused"]["repeat"]["paused"], True)
        self.assertEqual(result["paused"]["repeat"]["at"], "09:00")
        self.assertIn("unparkedAt", result["paused"])
        # Resume clears the flag and leaves a note, an answered item, which wakes the session to set the next due.
        self.assertIs(result["resumed"]["repeat"]["paused"], False)
        self.assertEqual(result["itemsAfterResume"], [["p", "question", "you", "answered", "Resumed from the page: set the next run and park the card for it."]])
        # Run now: a due five seconds ahead, not handled yet; a card not parked is parked for it.
        q, u, before = result["runNow"]
        for card in (q, u):
            self.assertEqual(pick(card, ["state", "waitingOn", "atDue", "dueHandled"]), {"state": "parked", "waitingOn": "the next run", "atDue": "check", "dueHandled": None})
            ahead = datetime.fromisoformat(card["due"].replace("Z", "+00:00")).timestamp() * 1000 - before
            self.assertTrue(4000 <= ahead <= 7000, ahead)
        self.assertEqual(result["formFields"], [["select", "sched-every-q", "daily"], ["input", "sched-at-q", "09:00"], ["input", "sched-tz-q", "UTC"]])
        self.assertEqual(result["refused"], ["Not saved: the zone is not one this browser knows; write a name such as Europe/London.", 0])
        repeat = result["edited"]["repeat"]
        self.assertEqual(pick(repeat, ["every", "hours", "at", "day", "tz", "instructions"]),
                         {"every": "weekly", "hours": None, "at": "07:30", "day": 4, "tz": "America/New_York", "instructions": recurring("Q", 2)["repeat"]["instructions"]})
        self.assertIs(result["editOpen"], False)
        self.assertIn(["q", "Schedule changed from the page to weekly on Friday at 07:30 America/New_York: set the next run and park the card for it."], result["notes"])
        self.assertEqual(result["talk"], sorted([["p", "you", "resume", "Paused from the page. No run until it is resumed."], ["p", "you", "note", "Resumed from the page: set the next run and park the card for it."],
                                                 ["q", "you", "note", "Run now from the page."], ["u", "you", "note", "Run now from the page."],
                                                 ["q", "you", "note", "Schedule changed from the page to weekly on Friday at 07:30 America/New_York: set the next run and park the card for it."]]))
        # Each card change carries updatedAt, updated and, on a card that was read, readAt, as the reminder does.
        keys = lambda *names: " ".join(sorted(names + ("readAt", "updated", "updatedAt")))
        line, note = ["add", "talk", "at item kind stream text who"], ["add", "items", "askedBy kind order repliedAt reply status stream title"]
        self.assertEqual(result["writes"], [
            [["update", "streams", keys("atDue", "due", "dueHandled", "repeat", "state", "waitingOn")], line],
            [["update", "streams", keys("repeat")], note, line],
            [["update", "streams", keys("due", "dueHandled")], line],
            [["update", "streams", keys("atDue", "due", "dueHandled", "parkedBy", "state", "waitingOn")], line],
            [["update", "streams", keys("repeat")], note, line]])
        self.assertNotIn("without a resume line", self.cli("check").stdout)

    def test_page_sends_a_new_recurring_card_to_the_server(self):
        """The New work stream form with "New recurring card" ticked, through the page's own writes to this server:
        the card the session can schedule, and the note that wakes it."""
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 56}})
        page = PAGE.read_text()
        names = ["zoneName", "hasNumber", "takeNumber", "logTalk", "scheduleWords", "scheduleOf", "newRecurringCard", "sendNewStream"]
        consts = [line for line in page.splitlines() if line.startswith(("const DAY_NAMES", "const SCHEDULE_KINDS"))]
        script = self.NODE_PRELUDE + """
globalThis.fetch = (path, options) => realFetch(base + path, options);
eval(fs.readFileSync(standInPath, "utf8"));
""" + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
const leaseHolder = "page-test";
function newStreamOwner() { return {}; }
(async () => {
  const state = { db: await window.claude.use("db"), streams: [] };
  globalThis.state = state;
  const newRepeat = { on: true, attention: "a new failure", form: { every: "weekly", hours: 1, at: "07:30", day: 4, tz: "europe/london" }, error: "" };
  globalThis.newRepeat = newRepeat;
  const recurring = newRecurringCard("Nightly suite", "Read the suite.");
  const id = await sendNewStream("Nightly suite", "Read the suite.", recurring, []);
  await new Promise(r => setTimeout(r, 100));
  console.log(JSON.stringify({ id }));
})();
"""
        card_id = self.run_node(script)["id"]
        card = json.loads(self.cli("get", "streams", card_id).stdout)["data"]
        self.assertEqual({k: card[k] for k in ("no", "title", "state", "createdBy", "summary")},
                         {"no": 57, "title": "Nightly suite", "state": "idle", "createdBy": "you", "summary": "Recurring card opened by you. Waiting for Claude to set its first run."})
        self.assertEqual(card["repeat"], {"every": "weekly", "hours": None, "at": "07:30", "day": 4, "tz": "Europe/London",
                                          "instructions": "Read the suite.\n\nWorth my attention: a new failure", "paused": False})
        items = [json.loads(line)["data"] for line in self.cli("query", "items", "stream=" + card_id).stdout.splitlines()]
        self.assertEqual([(i["askedBy"], i["status"], i["reply"].split(".")[0]) for i in items], [("you", "answered", "New recurring card, weekly on Friday at 07:30 Europe/London")])
        talk = [json.loads(line)["data"] for line in self.cli("query", "talk", "stream=" + card_id).stdout.splitlines()]
        self.assertEqual([(t["who"], t["kind"]) for t in talk], [("you", "note")])
        # The note waits for the session, and the session can schedule the card as stored.
        self.assertIn("W57 Nightly suite: idle, 0 open, 1 answered (1 not read yet), repeats weekly on Friday at 07:30 Europe/London", self.cli("status").stdout)
        report = json.loads(self.cli("next-due", card_id).stdout)
        due = datetime.fromisoformat(report["due"].replace("Z", "+00:00"))
        self.assertEqual((due.astimezone(board.ZoneInfo("Europe/London")).strftime("%a %H:%M"), report["missed"]), ("Fri 07:30", 0))

    def test_page_new_recurring_card_fields_and_note(self):
        page = PAGE.read_text()
        names = ["isRecurring", "scheduleWords", "scheduleOf", "freshSchedule", "scheduleFields", "newRecurringCard", "drawNewRepeat"]
        consts = [line for line in page.splitlines() if line.startswith(("const DAY_NAMES", "const SCHEDULE_KINDS", "const NS_TEXT_"))]
        script = self.page_helpers(page) + "\n".join(consts) + "\n" + "\n".join(page_function(name, page) for name in names) + """
FakeNode.prototype.setAttribute = function (k, v) { this[k] = v; };
FakeNode.prototype.addEventListener = function (name, handler) { (this.on || (this.on = {}))[name] = handler; };
FakeNode.prototype.replaceChildren = function (...nodes) { this.children = []; this.append(...nodes); };
const all = (n) => n.children.filter(c => c instanceof FakeNode).flatMap(c => [c, ...all(c)]);
const nodes = { nsRepeatFields: new FakeNode("div"), nsText: new FakeNode("textarea") };
document.getElementById = (id) => nodes[id];
applyZone("Asia/Jerusalem");
const newRepeat = { on: true, attention: "", form: freshSchedule(), error: "" };
drawNewRepeat();
const box = nodes.nsRepeatFields;
const drawn = { hidden: box.hidden, placeholder: nodes.nsText.placeholder, fields: all(box).filter(n => ["select", "input"].includes(n.tag)).map(n => [n.id, String(n.value)]) };
const noAttention = newRecurringCard("Nightly", "Read the suite.");
newRepeat.attention = "a new failure";
const made = newRecurringCard("Nightly", "Read the suite.");
newRepeat.form = { every: "hours", hours: "0", at: "09:00", day: 0, tz: "UTC" };
const badHours = newRecurringCard("Nightly", "Read the suite.");
newRepeat.form.hours = "6";
const hourly = newRecurringCard("Nightly", "Read the suite.");
// The zone is stored as Intl spells it; an offset is refused.
const zones = ["utc", "europe/london", "+05:00", "Mars/Olympus"].map(tz => { const made = scheduleOf({ every: "daily", at: "09:00", tz }); return made.error || made.schedule.tz; });
newRepeat.on = false; drawNewRepeat();
console.log(JSON.stringify({ drawn, noAttention, made, badHours, zones, hourly: hourly.card.repeat, off: [box.hidden, box.children.length, nodes.nsText.placeholder] }));
"""
        result = self.run_page_code(script)
        # Daily at 09:00 in the zone the viewer chose, with the line on what is worth attention first.
        self.assertEqual(result["drawn"], {"hidden": False, "placeholder": "What Claude does at every run",
                                           "fields": [["nsAttention", ""], ["sched-every-new", "daily"], ["sched-at-new", "09:00"], ["sched-tz-new", "Asia/Jerusalem"]]})
        self.assertEqual(result["noAttention"], {"error": "write what counts as worth your attention"})
        self.assertEqual(result["made"]["card"], {"repeat": {"every": "daily", "hours": None, "at": "09:00", "day": None, "tz": "Asia/Jerusalem",
                                                             "instructions": "Read the suite.\n\nWorth my attention: a new failure", "paused": False},
                                                  "summary": "Recurring card opened by you. Waiting for Claude to set its first run."})
        self.assertEqual(result["made"]["note"], "New recurring card, daily at 09:00 Asia/Jerusalem. At every run: Read the suite.\n\nWorth my attention: a new failure\n\nSet its first run and park it for it.")
        self.assertEqual(result["badHours"], {"error": "the hours are a whole number from 1"})
        refused = "the zone is not one this browser knows; write a name such as Europe/London"
        self.assertEqual(result["zones"], ["UTC", "Europe/London", refused, refused])
        self.assertEqual(result["hourly"], {"every": "hours", "hours": 6, "at": None, "day": None, "tz": "UTC",
                                            "instructions": "Read the suite.\n\nWorth my attention: a new failure", "paused": False})
        self.assertEqual(result["off"], [True, 0, "What you want done, what you already know, and what you want back"])
        # The form's submit writes these fields into the new card and the note as its first item.
        self.assertIn("recurring ? recurring.card : {}, newStreamOwner());", page)
        self.assertIn("const note = recurring ? recurring.note : text;", page)
        self.assertIn('<label class="check"><input type="checkbox" id="nsRepeat"> New recurring card: Claude runs it on a schedule</label>', page)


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
        self.assertIsNotNone(board.ping(self.info), "the stop request ended the server that replaced the old one")

    def test_stop_server_stops_through_the_request(self):
        process = self.start_server()
        with mock.patch.object(board.board_platform, "terminate") as terminate:
            board.stop_server(self.project, self.info)
        terminate.assert_not_called()
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertIsNone(board.ping(self.info), "the server still answers")
        self.assertTrue(board.lock_free(self.project), "the server's lock is still held")

    def test_stop_route_refuses_a_request_without_the_token(self):
        process = self.start_server()
        status, answer = self.call("POST", "/api/stop", {"pid": process.pid}, token="wrong")
        self.assertEqual((status, answer["error"]), (403, "wrong token"))
        status, answer = self.call("POST", "/api/stop", {"pid": process.pid}, token="")
        self.assertEqual(status, 403)
        time.sleep(0.5)
        self.assertIsNone(process.poll(), "the server stopped")
        self.assertIsNotNone(board.ping(self.info))

    def test_stop_route_refuses_another_pid(self):
        process = self.start_server()
        status, _ = self.call("POST", "/api/stop", {"pid": process.pid + 1})
        self.assertEqual(status, 409)
        time.sleep(0.5)
        self.assertIsNone(process.poll(), "the server stopped for a pid that is not its own")

    def test_server_without_the_stop_route_gets_sigterm(self):
        # A server older than 0.20.0 answers 404 to /api/stop. It is ended with SIGTERM, which its handler takes
        # between two writes, so it exits with 0.
        process = self.start_server()
        with mock.patch.object(board, "request", return_value=(404, {"error": "no such address"})):
            self.assertIsNone(board.ask_to_stop(self.info))
        with mock.patch.object(board, "ask_to_stop", return_value=None):
            board.stop_server(self.project, self.info)
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertTrue(board.lock_free(self.project))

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

    def test_closing_a_tab_ends_only_that_sessions_waiter(self):
        self.start_server()
        waiters = {}
        for name in ("zed", "yan"):
            waiters[name] = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", name], stdout=subprocess.PIPE, text=True)
            self.processes.append(waiters[name])
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["sessions"] == ["yan", "zed"], 5), "the waiters did not connect")

        self.assertEqual(self.call("POST", "/api/end-waiter", {"session": "zed"}), (200, {"ended": True}))
        output, _ = waiters["zed"].communicate(timeout=10)
        self.assertEqual(waiters["zed"].returncode, 4)
        self.assertEqual(output.strip(), "The person closed this session's tab on the board: stop listening.")
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["sessions"] == ["yan"], 5), "the closed session still counts")
        time.sleep(0.5)
        self.assertIsNone(waiters["yan"].poll(), "the other session's waiter ended")

        # No waiter under that name: no error, and its next waiter ends as it connects, with the same line and code.
        self.assertEqual(self.call("POST", "/api/end-waiter", {"session": "zed"}), (200, {"ended": False}))
        again = self.cli("wait", "--session", "zed", timeout=20)
        self.assertEqual((again.returncode, again.stdout.strip()), (4, "The person closed this session's tab on the board: stop listening."))
        # The mark is used once: the waiter after it listens.
        third = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "zed"], stdout=subprocess.PIPE, text=True)
        self.processes.append(third)
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["sessions"] == ["yan", "zed"], 5), "the third waiter did not connect")
        time.sleep(0.5)
        self.assertIsNone(third.poll(), "the mark ended a second waiter")

        # The home session and an unnamed one are refused, and the home waiter keeps listening. No session: 400.
        home = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes.append(home)
        self.assertTrue(wait_until(lambda: "home" in self.call("GET", "/api/ping")[1]["sessions"], 5), "the home waiter did not connect")
        self.assertEqual(self.call("POST", "/api/end-waiter", {"session": "home"})[0], 409)
        self.assertEqual(self.call("POST", "/api/end-waiter", {"session": ""})[0], 409)
        self.assertEqual(self.call("POST", "/api/end-waiter", {})[0], 400)
        time.sleep(0.5)
        self.assertIsNone(home.poll(), "the home session's waiter ended")
        self.assertEqual(self.call("GET", "/api/ping")[1]["sessions"], ["home", "yan", "zed"])
        self.assertIsNone(waiters["yan"].poll(), "the other session's waiter ended")

    def test_a_closed_tabs_mark_lasts_ten_minutes(self):
        """The server's Store, in this process, with its clock moved: a mark older than END_MARK_SECONDS ends nothing."""
        sys.path.insert(0, str(SKILL))
        self.addCleanup(sys.path.remove, str(SKILL))
        import board_server
        board = self.project / ".claude" / "board"
        store = board_server.Store(board / "data", self.project / ".claude" / "board.json")
        clock = [1000.0]
        with mock.patch.object(board_server.time, "monotonic", lambda: clock[0]):
            first_events = lambda stream: stream.get_nowait()
            self.assertFalse(store.end_waiter("zed"))
            clock[0] += board_server.END_MARK_SECONDS - 1
            self.assertTrue(first_events(store.open_stream("waiter", "zed")).startswith("event: tabclosed"))
            self.assertEqual(store.end_marks, {})
            store.streams.clear()
            store.end_waiter("zed")
            clock[0] += board_server.END_MARK_SECONDS + 1
            self.assertTrue(first_events(store.open_stream("waiter", "zed")).startswith("event: docs"))
            self.assertEqual(store.end_marks, {})
            # A page's stream never takes the mark.
            store.streams.clear()
            store.end_waiter("yan")
            self.assertTrue(first_events(store.open_stream("page", "yan")).startswith("event: docs"))
            self.assertIn("yan", store.end_marks)
            with self.assertRaises(board_server.Refused):
                store.end_waiter("home")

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

    def test_waiter_ends_for_a_card_the_page_parked_after_it_started(self):
        """The page's park, written after the waiter connected: its note line does not end the waiter, the due time does."""
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                   {"op": "set", "collection": "streams", "doc_id": "mine", "data": {"no": 1, "title": "Mine", "state": "idle"}})
        waiter = self.start_waiter()
        self.assertTrue(wait_until(lambda: self.call("GET", "/api/ping")[1]["waiters"] == 1, 5), "the waiter did not connect")
        at = utc_in(0)
        park = {"state": "parked", "waitingOn": "Dany's numbers", "due": utc_in(2), "dueHandled": None, "atDue": "ask", "parkedBy": "you", "updatedAt": at}
        note = {"stream": "mine", "item": "", "who": "you", "kind": "note", "text": "Parked from the page.", "at": at}
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "mine", "data": park}, {"op": "add", "collection": "talk", "data": note})[0], 200)
        parked_at = time.monotonic()
        output, _ = waiter.communicate(timeout=15)
        elapsed = time.monotonic() - parked_at
        self.assertTrue(1.5 <= elapsed < 4, "the waiter ended after " + str(elapsed) + " s")
        lines = output.splitlines()
        self.assertEqual(lines[0], "1 parked card is due. echoReplies: off.")
        due = json.loads(lines[1])
        self.assertEqual((due["stream"], due["waitingOn"], due["atDue"], due["due"], due["version"]), ("mine", "Dany's numbers", "ask", park["due"], 2))

    def test_waiter_prints_replies_and_due_cards_together(self):
        self.start_server()
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "echoReplies": True}},
                           {"op": "set", "collection": "streams", "doc_id": "late", "data": parked("Late", utc_in(-60), no=1)},
                           {"op": "set", "collection": "streams", "doc_id": "talk", "data": {"no": 2, "title": "Talk", "state": "you"}},
                           {"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "talk", "status": "answered", "reply": "go", "repliedAt": "2026-12-07T10:00:00Z"}})
        lines = self.start_waiter().communicate(timeout=15)[0].splitlines()
        self.assertEqual(lines[0], "1 reply waits. 1 parked card is due. echoReplies: on.")
        self.assertEqual([json.loads(line).get("item", json.loads(line)["stream"]) for line in lines[1:]], ["i1", "late"])

    def test_waiter_prints_the_paths_of_a_replys_files(self):
        self.start_server()
        files = [{"id": "abcdefghij0123456789.png", "name": "shot.png", "type": "image/png", "size": 7},
                 {"id": "bcdefghij0123456789a.pdf", "name": "notes.pdf", "type": "application/pdf", "size": 13},
                 {"id": "../../server.json", "name": "not an id the server gives", "type": "text/plain", "size": 1}]
        self.restore_write({"op": "set", "collection": "streams", "doc_id": "talk", "data": {"no": 2, "title": "Talk", "state": "you"}},
                           {"op": "set", "collection": "items", "doc_id": "i1", "data": {"stream": "talk", "status": "answered", "reply": "see", "repliedAt": "2026-12-07T10:00:00Z", "files": files}},
                           {"op": "set", "collection": "items", "doc_id": "i2", "data": {"stream": "talk", "status": "answered", "reply": "plain", "repliedAt": "2026-12-07T10:00:01Z"}})
        lines = [json.loads(line) for line in self.start_waiter().communicate(timeout=15)[0].splitlines()[1:]]
        by_item = {line["item"]: line for line in lines}
        folder = (self.project / ".claude" / "board" / "attachments").resolve()
        self.assertEqual(by_item["i1"]["files"], [{"path": str(folder / "abcdefghij0123456789.png"), "name": "shot.png", "type": "image/png"},
                                                  {"path": str(folder / "bcdefghij0123456789a.pdf"), "name": "notes.pdf", "type": "application/pdf"}])
        self.assertTrue(all(Path(f["path"]).is_absolute() for f in by_item["i1"]["files"]))
        self.assertNotIn("files", by_item["i2"])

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

    def test_news_without_a_transcript_line_gets_one(self):
        """A card's changed `news` is kept as a transcript line of kind update, unless the same write already says
        something on that card or the news is the text the card already has."""
        self.start_server()
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 2}},
                           {"op": "set", "collection": "streams", "doc_id": "s1", "data": {"no": 1, "title": "One", "state": "running"}},
                           {"op": "set", "collection": "streams", "doc_id": "s2", "data": {"no": 2, "title": "Two", "state": "running"}})

        def lines(stream):
            listed = self.cli("list", "talk").stdout.splitlines()
            return [json.loads(line)["data"] for line in listed if json.loads(line)["data"].get("stream") == stream]

        result = self.cli("update", "streams", "s1", "--data", json.dumps({"news": "Build done.", "updatedAt": "2026-12-14T10:00:00Z"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertEqual([(line["kind"], line["who"], line["text"], line["at"]) for line in lines("s1")],
                         [("update", "claude", "Build done.", "2026-12-14T10:00:00Z")])

        # The same news again adds nothing.
        self.cli("update", "streams", "s1", "--data", json.dumps({"news": "Build done.", "state": "you"}))
        self.assertEqual(len(lines("s1")), 1)

        # A batch that speaks on the card itself keeps its own line only; the other card in it gets one.
        path = self.project / "writes.json"
        path.write_text(json.dumps([
            {"op": "update", "collection": "streams", "doc_id": "s1", "data": {"news": "Reviewed."}},
            {"op": "set", "collection": "talk", "doc_id": "said", "data": {"stream": "s1", "who": "claude", "kind": "answer", "at": "2026-12-14T11:00:00Z", "text": "Review done."}},
            {"op": "update", "collection": "streams", "doc_id": "s2", "data": {"news": "Parked."}}]))
        self.assertEqual(self.cli("batch", str(path)).returncode, 0)
        self.assertEqual([line["text"] for line in lines("s1")], ["Build done.", "Review done."])
        self.assertEqual([line["text"] for line in lines("s2")], ["Parked."])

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

    def test_writes_warn_on_long_unbroken_text(self):
        self.start_server()
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 1}},
                           {"op": "set", "collection": "streams", "doc_id": "mine", "data": {"no": 1, "title": "Mine", "state": "running"}},
                           {"op": "set", "collection": "items", "doc_id": "ask", "data": {"stream": "mine", "status": "open"}})

        def batch(*writes):
            path = self.project / "writes.json"
            path.write_text(json.dumps(list(writes)))
            return self.cli("batch", str(path))

        split = ". Split it into h, p and list blocks."
        breaks = " characters with no line break. Add line breaks; '- ' lines show as a list."

        # A p block of 401 characters warns and the write still lands; 400 does not.
        result = batch({"op": "update", "collection": "streams", "doc_id": "mine", "data": {"blocks": [{"t": "p", "v": "x" * 401}, {"t": "code", "v": "y" * 900}]}})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "Check on what you just wrote:\nW1 Mine: a p block of 401 characters in its blocks" + split + "\n")
        self.assertEqual(len(self.call("GET", "/api/docs/streams/mine")[1]["data"]["blocks"][0]["v"]), 401)
        result = batch({"op": "update", "collection": "streams", "doc_id": "mine", "data": {"blocks": [{"t": "p", "v": "x" * 400}]}})
        self.assertEqual((result.returncode, result.stderr), (0, ""))

        # An item's blocks: the same, named by the item.
        result = batch({"op": "update", "collection": "items", "doc_id": "ask", "data": {"blocks": [{"t": "p", "v": "x" * 401}]}})
        self.assertEqual((result.returncode, result.stderr), (0, "Check on what you just wrote:\nW1 Mine: a p block of 401 characters in item ask" + split + "\n"))

        # A transcript line of 601 characters with no newline warns; with one newline it does not.
        result = batch({"op": "set", "collection": "talk", "doc_id": "t1", "data": {"stream": "mine", "who": "claude", "text": "x" * 601}})
        self.assertEqual((result.returncode, result.stderr), (0, "Check on what you just wrote:\nW1 Mine: transcript line t1 runs 601" + breaks + "\n"))
        result = batch({"op": "set", "collection": "talk", "doc_id": "t2", "data": {"stream": "mine", "who": "claude", "text": "x" * 300 + "\n" + "x" * 300}})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        result = batch({"op": "set", "collection": "talk", "doc_id": "t3", "data": {"stream": "mine", "who": "claude", "text": "x" * 600}})
        self.assertEqual((result.returncode, result.stderr), (0, ""))

        # An update of a line's text alone names the card from the stored line.
        result = self.cli("update", "talk", "t3", "--data", json.dumps({"text": "x" * 601}))
        self.assertEqual((result.returncode, result.stderr), (0, "Check on what you just wrote:\nW1 Mine: transcript line t3 runs 601" + breaks + "\n"))

        # The person's own words, recorded by the session, stay as written: no warning.
        result = batch({"op": "set", "collection": "talk", "doc_id": "said", "data": {"stream": "mine", "who": "you", "kind": "chat", "text": "x" * 601}})
        self.assertEqual((result.returncode, result.stderr), (0, ""))

        # A long news without a transcript line is named as the card's news.
        result = self.cli("update", "streams", "mine", "--data", json.dumps({"news": "x" * 601}))
        self.assertEqual((result.returncode, result.stderr), (0, "Check on what you just wrote:\nW1 Mine: its news runs 601 characters with no line break. Keep news to one short line; the detail goes in a transcript line.\n"))

        # An item's answer: the same.
        result = self.cli("update", "items", "ask", "--data", json.dumps({"answer": "x" * 601}))
        self.assertEqual((result.returncode, result.stderr), (0, "Check on what you just wrote:\nW1 Mine: item ask's answer runs 601" + breaks + "\n"))
        result = self.cli("update", "items", "ask", "--data", json.dumps({"answer": "x" * 300 + "\n" + "x" * 300}))
        self.assertEqual((result.returncode, result.stderr), (0, ""))

        # A write that does not carry the long text says nothing about it, though the item still holds a long p block.
        result = batch({"op": "update", "collection": "streams", "doc_id": "mine", "data": {"summary": "Short."}})
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_check_reports_long_p_blocks_on_owned_cards(self):
        self.start_server()
        long_block = [{"t": "p", "v": "x" * 401}]
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 3}},
                           {"op": "set", "collection": "streams", "doc_id": "mine", "data": {"no": 1, "title": "Mine", "state": "running", "blocks": long_block}},
                           {"op": "set", "collection": "streams", "doc_id": "shelved", "data": {"no": 3, "title": "Shelved", "state": "done", "archived": True, "blocks": [{"t": "p", "v": "x" * 500}]}},
                           {"op": "set", "collection": "streams", "doc_id": "theirs", "data": {"no": 2, "title": "Theirs", "state": "running", "owner": "other", "blocks": long_block}},
                           {"op": "set", "collection": "items", "doc_id": "open1", "data": {"stream": "mine", "status": "open", "blocks": long_block}},
                           {"op": "set", "collection": "items", "doc_id": "done1", "data": {"stream": "mine", "status": "answered", "blocks": long_block}},
                           {"op": "set", "collection": "talk", "doc_id": "t1", "data": {"stream": "mine", "who": "claude", "text": "x" * 601}})
        findings = [line for line in self.cli("check").stdout.splitlines() if "characters" in line]
        self.assertEqual(findings, ["W1 Mine: a p block of 401 characters in its blocks. Split it into h, p and list blocks.",
                                    "W1 Mine: a p block of 401 characters in item open1. Split it into h, p and list blocks."])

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
        (other / ".claude").mkdir()
        (other / ".claude" / "board.json").write_text(json.dumps({"mode": "local", "title": "Other", "session": "home"}))
        restored = subprocess.run([sys.executable, str(CLI), "--project", str(other), "restore", str(saved)], capture_output=True, text=True, timeout=30)
        self.assertIn("streams: 1 documents, snapshot 1", restored.stdout)
        self.assertIn("talk: 1 documents, snapshot 1", restored.stdout)
        subprocess.run(["pkill", "-f", "board_server.py --project " + str(other.resolve())])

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


class PointerLookupTest(BoardTest):
    """Every command finds its board as git finds a repository: the nearest folder from the current one up that holds
    .claude/board.json. --project names the folder itself. With no pointer, the command refuses and starts nothing."""

    NO_BOARD = "No board here or in a parent folder. Open one with /board, or join one."

    def setUp(self):
        super().setUp()
        # A start that should have refused must not open a page: `open` (macOS) and BROWSER (elsewhere) do nothing.
        no_browser = Path(tempfile.mkdtemp(prefix="board-nobrowser-"))
        (no_browser / "open").write_text("#!/bin/sh\nexit 0\n")
        (no_browser / "open").chmod(0o755)
        self.env = dict(os.environ, PATH=str(no_browser) + os.pathsep + os.environ["PATH"], BROWSER="true")

    def cli_from(self, folder, *args, timeout=30):
        """board.py run in a folder, with no --project."""
        return subprocess.run([sys.executable, str(CLI), *args], cwd=str(folder), capture_output=True, text=True, timeout=timeout, env=self.env)

    def stop_server_of(self, folder):
        server = json.loads((folder / ".claude" / "board" / "server.json").read_text())
        self.addCleanup(lambda pid=server["pid"]: subprocess.run(["kill", str(pid)], capture_output=True))

    def test_a_command_in_a_subfolder_finds_the_board_above(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Above"}})
        nested = self.project / "email-v5" / "drafts"
        nested.mkdir(parents=True)
        read = self.cli_from(nested, "get", "meta", "board")
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(json.loads(read.stdout)["data"]["title"], "Above")
        made = self.cli_from(nested, "new-card", "c1", "From below")
        self.assertEqual(json.loads(made.stdout), {"id": "c1", "no": 1}, made.stderr)
        self.assertTrue((self.project / ".claude" / "board" / "data" / "streams" / "c1.json").exists())
        self.assertFalse((self.project / "email-v5" / ".claude").exists(), "a command in the subfolder made a board there")
        self.assertFalse((nested / ".claude").exists(), "a command in the subfolder made a board there")
        self.assertEqual(len(list((self.board_home / "boards").glob("*.json"))), 1, "a second board was registered")

    def test_a_joined_pointer_in_a_parent_is_followed_to_its_board(self):
        home = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        (home / ".claude").mkdir()
        (home / ".claude" / "board.json").write_text(json.dumps({"mode": "local", "title": "Home", "session": "alpha"}))
        joining = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        self.assertEqual(self.cli_from(joining, "join", str(home), "--session", "beta").returncode, 0)
        nested = joining / "email-v5"
        nested.mkdir()
        made = self.cli_from(nested, "new-card", "side", "Side", "--owner", "beta")
        self.stop_server_of(home)
        self.assertEqual(json.loads(made.stdout), {"id": "side", "no": 1}, made.stderr)
        self.assertTrue((home / ".claude" / "board" / "data" / "streams" / "side.json").exists())
        # status defaults to the session the joined pointer names.
        self.assertIn("session beta: 1 open cards", self.cli_from(nested, "status").stdout)
        self.assertFalse((nested / ".claude").exists())
        self.assertFalse((joining / ".claude" / "board").exists())

    def test_no_pointer_anywhere_up_refuses_and_starts_nothing(self):
        root = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        nested = root / "a" / "b"
        nested.mkdir(parents=True)
        (root / "writes.json").write_text("[]")
        (root / "data.json").write_text("{}")
        commands = [["start"], ["get", "meta", "board"], ["list", "streams"], ["query", "items", "stream=a"],
                    ["set", "meta", "x", "--data", "{}"], ["update", "meta", "x", "--data", "{}"], ["batch", str(root / "writes.json")],
                    ["wait", "--session", "side"], ["status"], ["new-card", "a", "A"], ["next-due", "a"], ["check"], ["snapshot"],
                    ["mirror"], ["mirror", "--off"], ["restore", str(root / "data.json")]]
        for command in commands:
            for given in (None, nested):
                with self.subTest(command=command, project=given):
                    if given is None:
                        result = self.cli_from(nested, *command, timeout=15)
                    else:
                        result = self.cli_from(root, "--project", str(given), *command, timeout=15)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stderr.strip(), self.NO_BOARD)
                    self.assertEqual(result.stdout, "")
        made = [str(path) for path in root.rglob(".claude")]
        self.assertEqual(made, [], "a refused command created a folder")
        self.assertEqual(list((self.board_home / "boards").glob("*.json")) if (self.board_home / "boards").exists() else [], [],
                         "a refused command started a server")

    def test_project_names_the_folder_itself(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Here"}})
        other = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        (other / ".claude").mkdir()
        (other / ".claude" / "board.json").write_text(json.dumps({"mode": "local", "title": "Other", "session": "home"}))
        nested = self.project / "sub"
        nested.mkdir()
        # --project wins over the board found from the current folder.
        written = self.cli_from(nested, "--project", str(other), "set", "meta", "board", "--data", json.dumps({"title": "Other"}))
        self.stop_server_of(other)
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertTrue((other / ".claude" / "board" / "data" / "meta" / "board.json").exists())
        self.assertEqual(json.loads(self.cli_from(nested, "get", "meta", "board").stdout)["data"]["title"], "Here")
        # A folder --project names is not looked above: a subfolder with no pointer of its own refuses.
        refused = self.cli_from(other, "--project", str(nested), "list", "meta")
        self.assertEqual(refused.stderr.strip(), self.NO_BOARD)
        self.assertFalse((nested / ".claude").exists())

    def test_the_search_stops_before_the_home_folders_parent(self):
        root = Path(tempfile.mkdtemp(prefix="board-test-")).resolve()
        home = root / "home"
        work = home / "work"
        work.mkdir(parents=True)
        (root / ".claude").mkdir()
        (root / ".claude" / "board.json").write_text("{}")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.assertIsNone(board.find_project(work))
            (home / ".claude").mkdir()
            (home / ".claude" / "board.json").write_text("{}")
            self.assertEqual(board.find_project(work), home)
            (work / ".claude").mkdir()
            (work / ".claude" / "board.json").write_text("{}")
            self.assertEqual(board.find_project(work), work)
            # Outside the home folder the search goes on up to the filesystem root.
            outside = Path(tempfile.mkdtemp(prefix="board-test-")).resolve() / "x"
            outside.mkdir()
            (outside.parent / ".claude").mkdir()
            (outside.parent / ".claude" / "board.json").write_text("{}")
            self.assertEqual(board.find_project(outside), outside.parent)

    def test_a_session_in_a_subfolder_feeds_no_meters_and_posts_no_turns(self):
        # Only board.py's commands search upward: a Claude session in a sub-repo of a board folder is not on the board.
        import board_hooks
        nested = self.project / "sub-repo"
        nested.mkdir()
        self.assertIsNone(board_meters.feed(status_line_json(nested)))
        self.assertFalse((nested / ".claude").exists())
        self.assertFalse((self.project / ".claude" / "board" / "meters").exists())
        self.assertIsNone(board_hooks.board_folder_of(nested))
        self.assertEqual(board_hooks.board_folder_of(self.project), self.project)

    def test_a_waiter_whose_pointer_is_deleted_exits_and_starts_nothing(self):
        server_process = self.start_server()
        nested = self.project / "email-v5"
        nested.mkdir()
        waiter = subprocess.Popen([sys.executable, str(CLI), "wait", "--session", "side"], cwd=str(nested), env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.processes.append(waiter)
        self.assertTrue(wait_until(lambda: (board.ping(self.info) or {}).get("waiters") == 1, 5), "the waiter did not connect")
        (self.project / ".claude" / "board.json").unlink()
        server_process.terminate()  # the waiter's stream ends, and it looks the board up again
        _, errors = waiter.communicate(timeout=15)
        self.assertNotEqual(waiter.returncode, 0)
        self.assertEqual(errors.strip(), self.NO_BOARD)
        self.assertFalse((nested / ".claude").exists(), "the waiter made a board in its folder")
        # A new server would have rewritten server.json with its own pid.
        self.assertEqual(json.loads((self.project / ".claude" / "board" / "server.json").read_text())["pid"], self.info["pid"], "the waiter started a new server")



def utc(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class ScheduleTest(unittest.TestCase):
    """board.py's schedule maths: elapsed hours, and daily and weekly wall times across daylight saving changes."""

    def next_run(self, repeat, after, anchor=None):
        return board.iso(board.next_run(repeat, utc(after), utc(anchor) if anchor else None))

    def test_hours_count_elapsed_time_across_a_change(self):
        london = {"every": "hours", "hours": 1, "tz": "Europe/London"}
        # Clocks go forward in London at 01:00 UTC on 2026-03-29 and back at 01:00 UTC on 2026-10-25: an hour apart
        # in UTC whatever the wall clock does.
        self.assertEqual(self.next_run(london, "2026-03-29T00:45:00Z", "2026-03-29T00:30:00Z"), "2026-03-29T01:30:00Z")
        self.assertEqual(self.next_run(london, "2026-10-25T00:45:00Z", "2026-10-25T00:30:00Z"), "2026-10-25T01:30:00Z")
        new_york = {"every": "hours", "hours": 6, "tz": "America/New_York"}
        self.assertEqual(self.next_run(new_york, "2026-03-08T05:00:00Z", "2026-03-08T04:00:00Z"), "2026-03-08T10:00:00Z")
        # Counted from the anchor, so a late wake does not move the runs; with no anchor, from now.
        self.assertEqual(self.next_run(new_york, "2026-03-08T17:59:59Z", "2026-03-08T04:00:00Z"), "2026-03-08T22:00:00Z")
        self.assertEqual(self.next_run(new_york, "2026-03-08T05:00:00Z"), "2026-03-08T11:00:00Z")

    def test_daily_wall_time_across_spring_forward(self):
        daily = lambda at, tz: {"every": "daily", "at": at, "tz": tz}
        # A wall time that exists: the same 09:00 before and after the change, so the UTC time moves by an hour.
        self.assertEqual(self.next_run(daily("09:00", "Europe/London"), "2026-03-28T10:00:00Z"), "2026-03-29T08:00:00Z")
        self.assertEqual(self.next_run(daily("09:00", "America/New_York"), "2026-03-07T15:00:00Z"), "2026-03-08T13:00:00Z")
        self.assertEqual(self.next_run(daily("09:00", "Asia/Jerusalem"), "2026-03-26T08:00:00Z"), "2026-03-27T06:00:00Z")
        # 02:30 does not exist in New York on 2026-03-08 (02:00 jumps to 03:00): the run moves to 03:00 EDT.
        self.assertEqual(self.next_run(daily("02:30", "America/New_York"), "2026-03-07T12:00:00Z"), "2026-03-08T07:00:00Z")
        # 01:30 does not exist in London on 2026-03-29 (01:00 jumps to 02:00): 02:00 BST.
        self.assertEqual(self.next_run(daily("01:30", "Europe/London"), "2026-03-28T12:00:00Z"), "2026-03-29T01:00:00Z")
        # 02:30 does not exist in Jerusalem on 2026-03-27 (02:00 jumps to 03:00): 03:00 IDT.
        self.assertEqual(self.next_run(daily("02:30", "Asia/Jerusalem"), "2026-03-26T12:00:00Z"), "2026-03-27T00:00:00Z")
        # The day after, the wall time exists again.
        self.assertEqual(self.next_run(daily("02:30", "America/New_York"), "2026-03-08T07:00:00Z"), "2026-03-09T06:30:00Z")

    def test_daily_wall_time_across_fall_back(self):
        daily = lambda at, tz: {"every": "daily", "at": at, "tz": tz}
        # 01:30 happens twice in New York on 2026-11-01: the first one, in EDT.
        self.assertEqual(self.next_run(daily("01:30", "America/New_York"), "2026-10-31T12:00:00Z"), "2026-11-01T05:30:00Z")
        # Just after the first, the next run is the next day's, not the second 01:30.
        self.assertEqual(self.next_run(daily("01:30", "America/New_York"), "2026-11-01T05:31:00Z"), "2026-11-02T06:30:00Z")
        # 01:30 happens twice in London on 2026-10-25: the first one, in BST.
        self.assertEqual(self.next_run(daily("01:30", "Europe/London"), "2026-10-24T12:00:00Z"), "2026-10-25T00:30:00Z")
        # 01:30 happens twice in Jerusalem on 2026-10-25 (02:00 goes back to 01:00): the first one, in IDT.
        self.assertEqual(self.next_run(daily("01:30", "Asia/Jerusalem"), "2026-10-24T12:00:00Z"), "2026-10-24T22:30:00Z")

    def test_weekly_wall_time_and_utc(self):
        # repeat.day 6 is Sunday. 2026-03-08 is the Sunday New York's clocks go forward.
        weekly = {"every": "weekly", "day": 6, "at": "09:00", "tz": "America/New_York"}
        self.assertEqual(self.next_run(weekly, "2026-03-02T12:00:00Z"), "2026-03-08T13:00:00Z")
        self.assertEqual(self.next_run(weekly, "2026-02-23T12:00:00Z"), "2026-03-01T14:00:00Z")
        # 02:30 on the Sunday of the change moves to 03:00 EDT.
        self.assertEqual(self.next_run(dict(weekly, at="02:30"), "2026-03-02T12:00:00Z"), "2026-03-08T07:00:00Z")
        # On the day itself, after the time, the next run is a week later.
        self.assertEqual(self.next_run(weekly, "2026-03-08T13:00:00Z"), "2026-03-15T13:00:00Z")
        utc_daily = {"every": "daily", "at": "00:00", "tz": "UTC"}
        self.assertEqual(self.next_run(utc_daily, "2026-12-16T23:59:59Z"), "2026-12-17T00:00:00Z")
        self.assertEqual(self.next_run(dict(utc_daily, every="weekly", day=0), "2026-12-16T12:00:00Z"), "2026-12-21T00:00:00Z")

    def test_strictly_after_now(self):
        """A run due exactly now is not the next one, for every kind of schedule."""
        self.assertEqual(self.next_run({"every": "daily", "at": "09:00", "tz": "UTC"}, "2026-12-16T09:00:00Z"), "2026-12-17T09:00:00Z")
        self.assertEqual(self.next_run({"every": "weekly", "day": 2, "at": "09:00", "tz": "UTC"}, "2026-12-16T09:00:00Z"), "2026-12-23T09:00:00Z")
        self.assertEqual(self.next_run({"every": "hours", "hours": 2, "tz": "UTC"}, "2026-12-16T09:00:00Z", "2026-12-16T09:00:00Z"), "2026-12-16T11:00:00Z")

    def test_a_missing_zone_or_zoneinfo_is_refused(self):
        with self.assertRaises(board.ScheduleError) as caught:
            board.next_run({"every": "daily", "at": "09:00", "tz": "Mars/Olympus"}, utc("2026-12-16T09:00:00Z"))
        self.assertIn('"Mars/Olympus" is not a zone this machine knows', str(caught.exception))
        with mock.patch.object(board, "ZoneInfo", None), self.assertRaises(board.ScheduleError) as caught:
            board.next_run({"every": "daily", "at": "09:00", "tz": "UTC"}, utc("2026-12-16T09:00:00Z"))
        self.assertIn("no zoneinfo", str(caught.exception))

    def test_missed_runs_and_the_run_timeout(self):
        hourly = {"every": "hours", "hours": 1, "tz": "UTC"}
        due = utc("2026-12-16T06:00:00Z")
        self.assertEqual(board.missed_runs(hourly, due, utc("2026-12-16T06:30:00Z")), 0)
        self.assertEqual(board.missed_runs(hourly, due, utc("2026-12-16T09:10:00Z")), 3)
        self.assertEqual(board.missed_runs({"every": "daily", "at": "06:00", "tz": "UTC"}, due, utc("2026-12-18T07:00:00Z")), 2)
        # Twice the period, at least an hour and at most six.
        self.assertEqual([board.run_timeout(r) for r in (hourly, dict(hourly, hours=2), dict(hourly, hours=5), {"every": "daily"}, {"every": "weekly"})],
                         [timedelta(hours=2), timedelta(hours=4), timedelta(hours=6), timedelta(hours=6), timedelta(hours=6)])
        now = utc("2026-12-16T12:00:00Z")
        running = dict(hourly, running=True)
        self.assertFalse(board.run_is_dead(dict(running, runStartedAt="2026-12-16T10:30:00Z"), now))
        self.assertTrue(board.run_is_dead(dict(running, runStartedAt="2026-12-16T09:59:00Z"), now))
        self.assertTrue(board.run_is_dead(running, now))
        self.assertFalse(board.run_is_dead(dict(hourly, running=False, runStartedAt="2026-12-15T00:00:00Z"), now))

    def test_schedule_words(self):
        self.assertEqual([board.schedule_words(r) for r in ({"every": "hours", "hours": 1}, {"every": "hours", "hours": 6},
                                                             {"every": "daily", "at": "09:00", "tz": "Europe/London"},
                                                             {"every": "weekly", "day": 0, "at": "07:30", "tz": "UTC"})],
                         ["every hour", "every 6 hours", "daily at 09:00 Europe/London", "weekly on Monday at 07:30 UTC"])



def recurring(title, no, **repeat):
    """A recurring card parked for its next run, its schedule daily at 09:00 UTC unless the test says otherwise."""
    schedule = dict({"every": "daily", "at": "09:00", "tz": "UTC", "instructions": "Look at the nightly suite. Worth attention: a new failure.", "paused": False}, **repeat)
    return {"no": no, "title": title, "state": "parked", "waitingOn": "the next run", "due": "2099-01-01T09:00:00Z", "atDue": "check", "repeat": schedule}


class RecurringServerTest(BoardTest):
    def test_the_server_checks_a_schedule(self):
        self.start_server()
        card = lambda **repeat: {"op": "set", "collection": "streams", "doc_id": "r", "data": recurring("R", 1, **repeat)}
        for good in [{}, {"every": "hours", "hours": 1, "at": None}, {"every": "weekly", "day": 6, "at": "23:59"},
                     {"lastRunAt": "2026-12-16T09:00:05Z", "running": False, "runStartedAt": None, "missed": 2, "lastSub": 4}]:
            self.assertEqual(self.write(card(**good))[0], 200, good)
        bad = {
            "every": ({"every": "monthly"}, "repeat has bad values for every"),
            "hours": ({"every": "hours", "hours": 0}, "repeat has bad values for hours"),
            "hours missing": ({"every": "hours"}, "repeat needs hours for a schedule of every hours"),
            "at": ({"at": "9:00"}, "repeat has bad values for at"),
            "at range": ({"at": "24:00"}, "repeat has bad values for at"),
            "day": ({"every": "weekly", "day": 7}, "repeat has bad values for day"),
            "day missing": ({"every": "weekly"}, "repeat needs day for a schedule of every weekly"),
            "tz": ({"tz": " "}, "repeat has bad values for tz"),
            "tz unknown": ({"tz": "Mars/Olympus"}, "repeat has bad values for tz"),
            "tz offset": ({"tz": "+05:00"}, "repeat has bad values for tz"),
            "tz case": ({"tz": "utc"}, "repeat has bad values for tz"),
            "tz missing": ({"tz": None}, "repeat needs tz"),
            "unknown": ({"cron": "0 9 * * *"}, "repeat has keys it does not know: cron"),
            "paused": ({"paused": "yes"}, "repeat has bad values for paused"),
            "lastRunAt": ({"lastRunAt": "yesterday"}, "repeat has bad values for lastRunAt"),
            "lastSub": ({"lastSub": -1}, "repeat has bad values for lastSub"),
        }
        for name, (repeat, error) in bad.items():
            status, answer = self.write(card(**repeat))
            self.assertEqual(status, 400, name)
            self.assertIn("streams/r: " + error, answer["error"], name)
        status, answer = self.write({"op": "set", "collection": "streams", "doc_id": "r", "data": dict(recurring("R", 1), repeat="daily")})
        self.assertEqual((status, answer["error"]), (400, "streams/r: repeat must be an object"))
        # An update merges into the stored schedule, and the merged schedule is checked.
        self.assertEqual(self.write(card())[0], 200)
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "r", "data": {"repeat": {"paused": True}}})[0], 200)
        self.assertEqual(self.call("GET", "/api/docs/streams/r")[1]["data"]["repeat"]["at"], "09:00")
        status, answer = self.write({"op": "update", "collection": "streams", "doc_id": "r", "data": {"repeat": {"every": "weekly"}}})
        self.assertEqual((status, answer["error"]), (400, "streams/r: repeat needs day for a schedule of every weekly"))
        # A write that does not touch the schedule, and a schedule taken away, are not checked.
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "r", "data": {"title": "R2"}})[0], 200)
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "r", "data": {"repeat": None}})[0], 200)

    def test_the_server_checks_a_result_cards_number(self):
        self.start_server()
        self.write({"op": "set", "collection": "streams", "doc_id": "r", "data": recurring("R", 57)},
                   {"op": "set", "collection": "streams", "doc_id": "plain", "data": {"title": "No number"}})
        child = lambda **fields: {"op": "set", "collection": "streams", "doc_id": "c", "data": dict({"no": 57, "sub": 1, "parent": "r", "title": "C", "state": "you"}, **fields)}
        bad = {
            "no parent": ({"parent": "gone"}, "parent must name an existing card that has a number"),
            "parent without a number": ({"parent": "plain"}, "parent must name an existing card that has a number"),
            "sub zero": ({"sub": 0}, "sub must be a whole number from 1"),
            "sub text": ({"sub": "1"}, "sub must be a whole number from 1"),
            "sub without parent": ({"parent": None}, "parent must name an existing card that has a number"),
            "parent without sub": ({"sub": None}, "sub must be a whole number from 1"),
            "other number": ({"no": 58}, "no must be the parent's number, 57"),
        }
        for name, (fields, error) in bad.items():
            status, answer = self.write(child(**fields))
            self.assertEqual((status, answer["error"]), (400, "streams/c: " + error), name)
        self.assertEqual(self.write(child())[0], 200)
        # Later writes that do not touch the number are not checked again; one that changes it is.
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "c", "data": {"state": "done"}})[0], 200)
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "c", "data": {"sub": -2}})[0], 400)
        # A restore keeps cards as the snapshot saved them, so a child written before its parent is accepted.
        self.assertEqual(self.restore_write({"op": "set", "collection": "streams", "doc_id": "c2", "data": {"no": 9, "sub": 1, "parent": "later", "title": "C2"}})[0], 200)



class RecurringCliTest(BoardTest):
    def start_waiter(self):
        waiter = subprocess.Popen([sys.executable, str(CLI), "--project", str(self.project), "wait", "--session", "home"], stdout=subprocess.PIPE, text=True)
        self.processes.append(waiter)
        return waiter

    def test_a_late_run_is_one_wake_with_the_missed_runs_counted(self):
        """No session listened for three hours: the waiter that starts then wakes once, and next-due counts the runs
        missed meanwhile and gives the next run on the schedule's own beat."""
        self.start_server()
        due = (datetime.now(timezone.utc) - timedelta(hours=3, minutes=10)).replace(microsecond=0)
        hourly = dict(recurring("Hourly", 57, every="hours", hours=1, at=None), due=board.iso(due))
        self.restore_write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 58}},
                           {"op": "set", "collection": "streams", "doc_id": "hourly", "data": hourly},
                           {"op": "set", "collection": "streams", "doc_id": "plain", "data": parked("Plain", utc_in(-60), no=58)})
        lines = self.start_waiter().communicate(timeout=15)[0].splitlines()
        self.assertEqual(lines[0], "2 parked cards are due. echoReplies: off.")
        woken = {json.loads(line)["stream"]: json.loads(line) for line in lines[1:]}
        self.assertEqual(woken["hourly"]["repeat"], hourly["repeat"])
        self.assertEqual(woken["hourly"]["card"], "W57 Hourly")
        self.assertNotIn("repeat", woken["plain"])

        report = json.loads(self.cli("next-due", "hourly").stdout)
        self.assertEqual(report, {"stream": "hourly", "due": board.iso(due + timedelta(hours=4)), "missed": 3, "duringRun": 0, "running": None})

    def test_next_due_refuses_what_it_cannot_schedule(self):
        self.start_server()
        # A zone the server would refuse now, stored before it checked zones.
        self.restore_write({"op": "set", "collection": "streams", "doc_id": "mars", "data": recurring("Mars", 1, tz="Mars/Olympus")},
                           {"op": "set", "collection": "streams", "doc_id": "plain", "data": {"no": 2, "title": "Plain"}})
        for doc_id, error in [("mars", 'The schedule\'s zone "Mars/Olympus" is not a zone this machine knows'),
                              ("plain", "W2 Plain has no repeat: it is not a recurring card."), ("gone", "No card streams/gone.")]:
            result = self.cli("next-due", doc_id)
            self.assertNotEqual(result.returncode, 0, doc_id)
            self.assertIn(error, result.stderr, doc_id)
            self.assertEqual(result.stdout, "", doc_id)

    def test_status_and_check_for_recurring_cards(self):
        self.start_server()
        old, now = "2026-01-01T00:00:00Z", datetime.now(timezone.utc)
        alive = board.iso(now - timedelta(minutes=30))
        dead = board.iso(now - timedelta(hours=2, minutes=5))
        paused = dict(recurring("Paused", 1, paused=True), state="idle", due=None, waitingOn=None, atDue=None, updatedAt=old)
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 4}},
                   {"op": "set", "collection": "streams", "doc_id": "paused", "data": paused},
                   {"op": "set", "collection": "streams", "doc_id": "parked", "data": dict(recurring("Parked", 2, every="weekly", day=0), updatedAt=old)},
                   {"op": "set", "collection": "streams", "doc_id": "alive", "data": dict(recurring("Alive", 3, every="hours", hours=1, running=True, runStartedAt=alive), state="running", updatedAt=alive)},
                   {"op": "set", "collection": "streams", "doc_id": "dead", "data": dict(recurring("Dead", 4, every="hours", hours=1, running=True, runStartedAt=dead), state="running", updatedAt=dead)})
        status = self.cli("status").stdout
        # Every recurring card has its line, with its schedule; none is stale.
        self.assertIn("W1 Paused: idle, 0 open, 0 answered, repeats daily at 09:00 UTC, paused\n", status)
        self.assertIn("W2 Parked: parked, 0 open, 0 answered, waiting on the next run, due 2099-01-01T09:00:00Z, repeats weekly on Monday at 09:00 UTC\n", status)
        self.assertIn("W3 Alive: running, 0 open, 0 answered, repeats every hour\n", status)
        self.assertIn("W4 Dead: running, 0 open, 0 answered, repeats every hour, DEAD RUN (started " + dead + ", past its timeout)\n", status)
        self.assertNotIn("stale", status)
        # A recurring card that leaves parking for a run needs no resume line: a quiet run writes no transcript line.
        self.write({"op": "set", "collection": "streams", "doc_id": "quiet", "data": recurring("Quiet", 5)},
                   {"op": "update", "collection": "meta", "doc_id": "board", "data": {"lastNo": 5}})
        self.write({"op": "update", "collection": "streams", "doc_id": "quiet", "data": {"state": "running", "repeat": {"running": True, "runStartedAt": board.iso(now)}}})
        self.assertIn("unparkedAt", json.loads(self.cli("get", "streams", "quiet").stdout)["data"])
        findings = self.cli("check").stdout.splitlines()[:-1]
        self.assertEqual(findings, ["W4 Dead has a run marked running since " + dead + ", past its timeout of 2 h. Count it as dead, as the skill's \"Recurring cards\" says: clear repeat.running, add a run line saying it did not finish, and park the card for its next run."])


    def test_result_card_numbers_names_order_and_duplicates(self):
        self.assertEqual([board.card_label(c) for c in ({"no": 57}, {"no": 57, "sub": 2}, {"no": 57, "sub": True}, {"title": "x"})], ["W57", "W57.2", "W57", ""])
        self.assertEqual(board.card_name({"id": "c", "no": 57, "sub": 1, "title": "Nightly (W57): run 09:00"}), "W57.1 Nightly (W57): run 09:00")
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 58}},
                   {"op": "set", "collection": "streams", "doc_id": "after", "data": {"no": 58, "title": "After", "state": "idle"}},
                   {"op": "set", "collection": "streams", "doc_id": "nightly", "data": recurring("Nightly", 57)})
        child = lambda sub, **extra: dict({"no": 57, "sub": sub, "parent": "nightly", "title": "Run " + str(sub), "state": "you"}, **extra)
        self.write({"op": "set", "collection": "streams", "doc_id": "c10", "data": child(10)},
                   {"op": "set", "collection": "streams", "doc_id": "c2", "data": child(2)},
                   {"op": "set", "collection": "streams", "doc_id": "c2b", "data": child(2)})
        status = self.cli("status").stdout.splitlines()
        # By number, a recurring card before its result cards, and result cards by their own number, not as text.
        self.assertEqual([line.split(":")[0] for line in status[1:5]], ["W57 Nightly", "W57.2 Run 2", "W57.2 Run 2", "W57.10 Run 10"])
        check = self.cli("check").stdout
        # The same no with different subs is no duplicate; the same no and sub is.
        self.assertIn("W57.2 is held by more than one card: c2, c2b.", check)
        self.assertNotIn("W57 is held", check)
        self.assertNotIn("lastNo", check)

    def test_new_card_under_a_parent_and_a_lookup_by_number(self):
        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 57}},
                   {"op": "set", "collection": "streams", "doc_id": "nightly", "data": dict(recurring("Nightly", 57, lastSub=3), owner="builds")},
                   {"op": "set", "collection": "streams", "doc_id": "plain", "data": {"no": 5, "title": "Plain"}})
        # An archived child numbered above lastSub still counts, so its number is never given again.
        self.write({"op": "set", "collection": "streams", "doc_id": "old", "data": {"no": 57, "sub": 4, "parent": "nightly", "title": "Old run", "archived": True}})
        first = self.cli("new-card", "r5", "Nightly (W57): run 09:00", "--parent", "nightly")
        self.assertEqual(json.loads(first.stdout), {"id": "r5", "no": 57, "sub": 5}, first.stderr)
        stored = json.loads(self.cli("get", "streams", "r5").stdout)["data"]
        self.assertEqual({k: stored[k] for k in ("no", "sub", "parent", "title", "state", "owner")},
                         {"no": 57, "sub": 5, "parent": "nightly", "title": "Nightly (W57): run 09:00", "state": "idle", "owner": "builds"})
        self.assertEqual(json.loads(self.cli("get", "streams", "nightly").stdout)["data"]["repeat"]["lastSub"], 5)
        # A deleted child does not give its number back, since lastSub keeps it.
        self.write({"op": "delete", "collection": "streams", "doc_id": "r5"})
        second = self.cli("new-card", "r6", "Again", "--parent", "nightly", "--owner", "home")
        self.assertEqual(json.loads(second.stdout), {"id": "r6", "no": 57, "sub": 6})
        self.assertEqual(json.loads(self.cli("get", "streams", "r6").stdout)["data"]["owner"], "home")
        # The top-level counter is untouched.
        self.assertEqual(json.loads(self.cli("get", "meta", "board").stdout)["data"]["lastNo"], 57)
        # Under a plain card the children are counted from the children alone.
        self.assertEqual(json.loads(self.cli("new-card", "p1", "Under plain", "--parent", "plain").stdout), {"id": "p1", "no": 5, "sub": 1})
        self.assertNotIn("repeat", json.loads(self.cli("get", "streams", "plain").stdout)["data"])
        refused = self.cli("new-card", "x", "X", "--parent", "gone")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("No card gone with a number", refused.stderr)

        # W57.6 is no=57 and sub=6; W57 is no=57 with no sub.
        found = lambda *conditions: [json.loads(line)["id"] for line in self.cli("query", "streams", *conditions).stdout.splitlines()]
        self.assertEqual(found("no=57", "sub=6"), ["r6"])
        self.assertEqual(found("no=57", "sub=null"), ["nightly"])


    def test_snapshot_and_restore_keep_schedules_and_result_cards(self):
        self.start_server()
        nightly = dict(recurring("Nightly", 57, lastSub=1, lastRunAt="2026-12-16T09:00:05Z"), blocks=[{"t": "list", "v": ["2026-12-16 09:00 UTC opened W57.1"]}])
        child = {"no": 57, "sub": 1, "parent": "nightly", "title": "Nightly (W57): run 11:00", "state": "you", "run": {"at": "2026-12-16T09:00:05Z", "missed": 0}}
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 57}},
                   {"op": "set", "collection": "streams", "doc_id": "nightly", "data": nightly})
        self.write({"op": "set", "collection": "streams", "doc_id": "a-run", "data": child})
        snap = self.cli("snapshot")
        self.assertEqual(snap.returncode, 0, snap.stderr)
        saved = self.project / ".claude/board/snapshot.json"
        self.assertIn("Nightly (W57): run 11:00", (self.project / ".claude/board/open.md").read_text())

        # Into an empty board: the result card's id sorts before its parent's, and is restored all the same.
        self.tearDown()
        self.project = Path(tempfile.mkdtemp(prefix="board-test-"))
        (self.project / ".claude").mkdir()
        (self.project / ".claude" / "board.json").write_text(json.dumps({"mode": "local", "title": "Test", "session": "home"}))
        self.start_server()
        restored = self.cli("restore", str(saved))
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(json.loads(self.cli("get", "streams", "a-run").stdout)["data"], child)
        self.assertEqual(json.loads(self.cli("get", "streams", "nightly").stdout)["data"]["repeat"], nightly["repeat"])
        self.assertIn("W57.1 Nightly (W57): run 11:00", self.cli("status").stdout)


    def test_a_run_left_running_past_its_timeout_wakes_the_waiter(self):
        """A session that died during a run leaves the card running, where no due time wakes it. The waiter wakes for
        it once the run is past its timeout, and not before."""
        started = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
        card = dict(recurring("Stuck", 1, every="hours", hours=1, running=True, runStartedAt=board.iso(started)), id="stuck", state="running")
        stuck = {"meta": [], "streams": [card], "items": []}
        clock = lambda moment: mock.patch.object(board, "utc_now", return_value=moment)
        with clock(started + timedelta(hours=1, minutes=59, seconds=50)):
            self.assertIsNone(board.wake_reasons(stuck, "home", "home", {}))
            # The read ends when the timeout comes, ten seconds later.
            self.assertAlmostEqual(board.read_timeout(stuck, "home", "home"), 10 + board.DUE_MARGIN)
        with clock(started + timedelta(hours=2, seconds=1)):
            woken = board.wake_reasons(stuck, "home", "home", {})
            self.assertEqual([c["id"] for c in woken[2]], ["stuck"])
            # A card that is not recurring, or whose run finished, is not woken.
            self.assertIsNone(board.wake_reasons({"meta": [], "items": [], "streams": [dict(card, repeat=dict(card["repeat"], running=False))]}, "home", "home", {}))

        self.start_server()
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test", "lastNo": 2}},
                   {"op": "set", "collection": "streams", "doc_id": "stuck", "data": dict(recurring("Stuck", 1, every="hours", hours=1, running=True, runStartedAt=utc_in(-7198)), state="running")},
                   {"op": "set", "collection": "streams", "doc_id": "alive", "data": dict(recurring("Alive", 2, every="hours", hours=1, running=True, runStartedAt=utc_in(-600)), state="running")})
        written = time.monotonic()
        lines = self.start_waiter().communicate(timeout=15)[0].splitlines()
        self.assertGreaterEqual(time.monotonic() - written, 1, "the waiter woke before the timeout")
        self.assertEqual(lines[0], "1 recurring card has a run past its timeout. echoReplies: off.")
        self.assertEqual(len(lines), 2, lines)
        woken = json.loads(lines[1])
        self.assertEqual((woken["stream"], woken["deadRun"], woken["repeat"]["running"]), ("stuck", True, True))
        self.assertEqual(json.loads(self.cli("next-due", "stuck").stdout)["running"], "dead")


    def test_runs_skipped_during_a_run_count_from_its_start_and_never_go_below_zero(self):
        """An hourly card woken 3 h 10 min late started its run 70 minutes ago: one run fell due during it. When the
        person switches it to daily meanwhile, none did, where the old count (missed now less missed at the start)
        gave -3; the finish write with that count is accepted."""
        self.start_server()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        due, started = now - timedelta(hours=3, minutes=10), now - timedelta(minutes=70)
        hourly = dict(recurring("Hourly", 1, every="hours", hours=1, at=None, running=True, runStartedAt=board.iso(started), missed=2), state="running", due=board.iso(due))
        self.restore_write({"op": "set", "collection": "streams", "doc_id": "h", "data": hourly})
        report = json.loads(self.cli("next-due", "h").stdout)
        self.assertEqual((report["missed"], report["duringRun"], report["running"]), (3, 1, "alive"))

        later = (now + timedelta(hours=1)).strftime("%H:%M")
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "h", "data": {"repeat": {"every": "daily", "at": later, "hours": None}}})[0], 200)
        report = json.loads(self.cli("next-due", "h").stdout)
        self.assertEqual(report["duringRun"], 0)
        finish = {"state": "parked", "waitingOn": "the next run", "atDue": "check", "due": report["due"], "dueHandled": None,
                  "repeat": {"running": False, "runStartedAt": None, "lastRunAt": board.iso(started), "missed": report["duringRun"]}}
        self.assertEqual(self.write({"op": "update", "collection": "streams", "doc_id": "h", "data": finish})[0], 200)
        # With no run marked running, nothing counts as during a run.
        self.assertEqual(json.loads(self.cli("next-due", "h").stdout)["duringRun"], 0)


if __name__ == "__main__":
    unittest.main()
