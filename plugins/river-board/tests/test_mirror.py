"""Tests for the read-only copy of the board (mirror.py and `board.py mirror`). Standard library only.

Run from the plugin folder:
  python3 -m unittest discover -s tests
"""

import json
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from test_board import BoardTest, utc_in

SKILL = Path(__file__).resolve().parent.parent / "skills" / "board"
sys.path.insert(0, str(SKILL))
import mirror  # noqa: E402

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


def write_docs(data_dir, docs):
    """Writes documents as the server stores them: data/<collection>/<id>.json holding {id, data, version}."""
    for collection, doc_id, data in docs:
        folder = data_dir / collection
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (doc_id + ".json")).write_text(json.dumps({"id": doc_id, "data": data, "version": 1}))


def sample_board():
    return [
        ("meta", "board", {"title": "Sample board"}),
        ("streams", "ask", {"no": 35, "title": "Card that asks", "state": "you", "news": "News of the asking card", "next": "Pick an option",
                            "blocks": [{"t": "p", "v": "Finding on the asking card"}, {"t": "p", "v": "/Users/someone/project/.claude/tasks/BRIEF.md"}]}),
        ("streams", "wait", {"no": 7, "title": "Parked card", "state": "parked", "waitingOn": "the nightly run", "due": "2026-12-10T08:00:00Z", "atDue": "check"}),
        ("streams", "fin", {"no": 3, "title": "Done card text", "state": "done", "news": "Done news text"}),
        ("streams", "old", {"no": 2, "title": "Archived card text", "state": "idle", "archived": True}),
        ("items", "open1", {"stream": "ask", "status": "open", "askedBy": "claude", "kind": "decision", "title": "Which way?", "order": 1,
                            "recommend": "Option one first", "options": ["Option one", "Option two", "Option three"],
                            "blocks": [{"t": "table", "head": ["a", "b"], "rows": [["1", "2"]]}]}),
        ("items", "shut", {"stream": "ask", "status": "closed", "askedBy": "claude", "title": "Closed item text", "options": ["Closed option"]}),
        ("talk", "t1", {"stream": "ask", "who": "claude", "kind": "update", "text": "Transcript line text", "at": "2026-12-09T09:00:00Z"}),
    ]


class MirrorPageTest(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp(prefix="board-mirror-")) / "data"
        self.addCleanup(shutil.rmtree, self.data.parent, ignore_errors=True)
        write_docs(self.data, sample_board())

    def test_open_cards_and_open_items_only(self):
        page, _, cards, asks = mirror.build(self.data, NOW)
        for shown in ["Card that asks", "News of the asking card", "Pick an option", "Finding on the asking card", "Parked card",
                      "Waiting on the nightly run. Due 2026-12-10 08:00 UTC.", "Which way?", "Option one first",
                      '<ol type="A"><li>Option one</li><li>Option two</li><li>Option three</li></ol>', '<span class="no">W35</span>',
                      "for example: W35 A.", "put the ask&#x27;s number between them: W36 2 A.", "answered in words: W36 2 done.",
                      "As of 2026-12-09 10:00 UTC"]:
            self.assertIn(shown, page)
        for hidden in ["Done card text", "Done news text", "Archived card text", "Closed item text", "Closed option", "Transcript line text"]:
            self.assertNotIn(hidden, page)
        self.assertEqual((cards, asks), (2, 1))
        # Needs you first, then parked, as on the board.
        self.assertLess(page.index("Card that asks"), page.index("Parked card"))
        # One ask on the card: no ask number.
        self.assertNotIn("Ask 1", page)
        # A paragraph that is only a path shows its last two parts.
        self.assertIn("<p>tasks/BRIEF.md</p>", page)
        self.assertNotIn("/Users/someone", page)

    def test_several_asks_are_numbered_and_own_letters_are_dropped(self):
        write_docs(self.data, [("items", "open2", {"stream": "ask", "status": "open", "askedBy": "claude", "title": "Second ask", "order": 2,
                                                   "options": ["A: approve", "B. later", "C) drop", "A: not its letter", "Eat later"]})])
        page = mirror.build(self.data, NOW)[0]
        self.assertIn("<h4>Ask 1: Which way?</h4>", page)
        self.assertIn("<h4>Ask 2: Second ask</h4>", page)
        self.assertLess(page.index("Ask 1: Which way?"), page.index("Ask 2: Second ask"))
        # A leading letter goes only when it is the letter the list shows at that place.
        self.assertIn('<ol type="A"><li>approve</li><li>later</li><li>drop</li><li>A: not its letter</li><li>Eat later</li></ol>', page)

    def test_card_text_is_escaped(self):
        write_docs(self.data, [("streams", "ask", {"no": 35, "title": "Card that asks", "state": "you",
                                                   "blocks": [{"t": "note", "label": "Draft", "v": "<script>alert(1)</script> & more"}]})])
        page = mirror.build(self.data, NOW)[0]
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; more", page)
        self.assertNotIn("<script", page)

    def test_hash_follows_the_cards_not_the_time(self):
        first_page, first, _, _ = mirror.build(self.data, NOW)
        later_page, later, _, _ = mirror.build(self.data, NOW + timedelta(minutes=1))
        self.assertNotEqual(first_page, later_page)
        self.assertEqual(first, later)
        write_docs(self.data, [("streams", "wait", {"no": 7, "title": "Parked card", "state": "parked", "news": "Something new",
                                                    "waitingOn": "the nightly run", "due": "2026-12-10T08:00:00Z", "atDue": "check"})])
        self.assertNotEqual(mirror.build(self.data, NOW)[1], first)

    def test_switched_off_page_holds_no_card_text(self):
        page, digest = mirror.build_off(self.data, NOW)
        self.assertIn("<h1>Sample board</h1>", page)
        self.assertIn("This copy was switched off at 2026-12-09 10:00 UTC. The board is on the Mac.", page)
        for hidden in ["Card that asks", "News of the asking card", "Which way?", "Option one", "Parked card", "W35"]:
            self.assertNotIn(hidden, page)
        self.assertNotEqual(digest, mirror.build(self.data, NOW)[1])

    def test_document_shape_for_claude_ai(self):
        for page in [mirror.build(self.data, NOW)[0], mirror.build_off(self.data, NOW)[0]]:
            self.assertTrue(page.startswith("<!DOCTYPE html>"))
            lines = page.splitlines()
            title_at = next(n for n, line in enumerate(lines) if line.startswith("<title>"))
            self.assertEqual(lines[title_at], "<title>Sample board (copy)</title>")
            search = re.fullmatch(r'<meta name="claude:search" content="([^"]*)">', lines[title_at + 1])
            self.assertIsNotNone(search, lines[title_at + 1])
            self.assertLess(len(search.group(1)), 600)
            self.assertIn(search.group(1).count(". ") + 1, (2, 3, 4))
            self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', page)
            for absent in ["<script", "src=", "<link", "viewport-fit", "<form", "<button"]:
                self.assertNotIn(absent, page)


class MirrorCommandTest(BoardTest):
    def test_command_refuses_a_folder_without_a_board(self):
        # setUp wrote the pointer, but there is no data folder yet.
        result = self.cli("mirror")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No board in", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.project / ".claude" / "board" / "mirror").exists())
        # Data but no pointer.
        (self.project / ".claude" / "board" / "data").mkdir(parents=True)
        (self.project / ".claude" / "board.json").unlink()
        result = self.cli("mirror", "--off")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.project / ".claude" / "board" / "mirror").exists())

    def test_command_prints_its_line_and_leaks_no_token(self):
        fake_token = "fake-token-6f1c2d9e8b7a"
        board = self.project / ".claude" / "board"
        board.mkdir(parents=True)
        (board / "server.json").write_text(json.dumps({"port": 0, "pid": 0, "token": fake_token}))
        self.start_server()  # takes the token from the old server.json
        self.assertEqual(self.info["token"], fake_token)
        self.write({"op": "set", "collection": "meta", "doc_id": "board", "data": {"title": "Test"}},
                   {"op": "set", "collection": "streams", "doc_id": "a", "data": {"no": 1, "title": "Visible card", "state": "running"}},
                   {"op": "set", "collection": "streams", "doc_id": "b", "data": {"no": 2, "title": "Parked", "state": "parked", "waitingOn": "x", "due": utc_in(3600), "atDue": "ask"}},
                   {"op": "set", "collection": "items", "doc_id": "i", "data": {"stream": "a", "status": "open", "askedBy": "claude", "title": "Ask"}})

        result = self.cli("mirror")
        self.assertEqual(result.returncode, 0, result.stderr)
        line = json.loads(result.stdout)
        path = board / "mirror" / "index.html"
        self.assertEqual(line["path"], str(path.resolve()))
        self.assertEqual((line["changed"], line["cards"], line["asks"]), (True, 2, 1))
        page = path.read_text()
        self.assertIn("Visible card", page)
        self.assertNotIn(fake_token, page)
        self.assertNotIn("127.0.0.1", page)
        self.assertNotIn(str(self.project), page)

        # The session stores the hash after it published: the next run with the same cards is unchanged.
        self.write({"op": "set", "collection": "meta", "doc_id": "mirror", "data": {"wanted": True, "state": "published", "hash": line["hash"]}})
        again = json.loads(self.cli("mirror").stdout)
        self.assertEqual((again["hash"], again["changed"]), (line["hash"], False))

        off = json.loads(self.cli("mirror", "--off").stdout)
        self.assertEqual((off["changed"], off["cards"], off["asks"]), (True, 0, 0))
        self.assertNotIn("Visible card", path.read_text())
        # The command never writes meta/mirror.
        self.assertEqual(self.call("GET", "/api/docs/meta/mirror")[1]["version"], 1)


if __name__ == "__main__":
    unittest.main()
