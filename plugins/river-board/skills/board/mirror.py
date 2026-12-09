"""The read-only copy of the board for claude.ai: one HTML page with the open cards and their open items, built from
the board's data folder. `board.py mirror` writes it to .claude/board/mirror/index.html, and the home session
publishes that file. Nothing here publishes, starts the server or writes a document.

The page is phone first, needs no script, and holds only card text: no token, no server address, no transcript, no
closed item, no archived or done card.
"""

import hashlib
import html
import json
import re
from datetime import datetime, timezone

from snapshot import COLLECTIONS

# The board's order of states (board.html's STATE_ORDER), done left out. A card without a state, or with another
# one, goes with idle, as on the board.
STATE_ORDER = ["you", "running", "blocked", "idle", "parked"]
GROUP_NAMES = {"you": "Needs you", "running": "Running", "blocked": "Blocked", "idle": "Idle", "parked": "Parked"}
STATE_LABELS = {"you": "your move"}
# A block whose whole text is one absolute path: a phone cannot open it, so the copy shows its last two parts.
PATH_ONLY = re.compile(r"^(/|~/)\S+$")
# An option that starts with its own letter, such as "A: approve" or "B. later": the list already shows the letter.
OWN_LETTER = re.compile(r"^([A-Z])\s*[:.)]\s+")
COPY_NOTE = ("This is a copy. To answer, type to the Claude session the card and the option's letter, for example: W35 A. "
             "On a card with several asks, put the ask's number between them: W36 2 A. An ask without options is answered "
             "in words: W36 2 done.")

SEARCH_TEXT = ("A read-only copy of a work board: the open cards with their state, latest news and next step, and the "
               "questions that wait for an answer, each with its options as a lettered list. A person reads it to see "
               "what waits for them and answers by typing to the session, not on the page. One plain column on a "
               "white background, with small coloured state labels.")
OFF_SEARCH_TEXT = ("A notice that a read-only copy of a work board was switched off. It shows the board's title and the "
                   "time the copy stopped, and nothing else. Plain text on a white background.")

# The board's Slate light colours, written out, since the copy carries no variables from the page.
STYLE = """
body { margin: 0; padding: 16px; background: #ffffff; color: #171a22; font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 760px; margin: 0 auto; }
h1 { font-size: 22px; font-weight: 600; margin: 0 0 4px; }
h2 { font-size: 13px; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase; color: #485062; margin: 24px 0 8px; }
h3 { font-size: 17px; font-weight: 600; margin: 0 0 6px; }
h4 { font-size: 15px; font-weight: 600; margin: 12px 0 4px; }
p, li { overflow-wrap: break-word; }
p { margin: 6px 0; }
ul, ol { margin: 6px 0; padding-left: 22px; }
.asof { color: #485062; font-size: 14px; margin: 0; }
.copynote { background: #f3f4f7; border-left: 3px solid #3836c4; padding: 8px 12px; margin: 12px 0 0; }
.card { border: 1px solid #aab0bd; border-radius: 4px; padding: 12px 14px; margin: 12px 0; }
.card.you { border-color: #844d00; }
.no { font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 13px; font-weight: 500; color: #485062; border: 1px solid #aab0bd; border-radius: 4px; padding: 0 5px; margin-right: 6px; }
.state { font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 12px; padding: 1px 8px; border-radius: 10px; background: #e2e5ec; color: #485062; }
.state.running { background: #e3e2fa; color: #3836c4; }
.state.you { background: #f8e7c6; color: #844d00; }
.state.blocked { background: #f9e0dd; color: #a8231b; }
.news { color: #3836c4; font-weight: 500; }
.muted { color: #485062; }
.label { color: #485062; font-size: 13px; margin-bottom: 0; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #f3f4f7; border-radius: 4px; padding: 8px 10px; margin: 6px 0; font: 13px/1.45 ui-monospace, Menlo, Consolas, monospace; }
.tablebox { overflow-x: auto; margin: 6px 0; }
table { border-collapse: collapse; font-size: 14px; }
th, td { border: 1px solid #aab0bd; padding: 4px 8px; text-align: left; vertical-align: top; }
.ask { border-top: 1px solid #e5e8ee; margin-top: 12px; padding-top: 4px; }
.ask ol { padding-left: 26px; }
"""


def read_data(data_dir):
    """Every collection of the board's data folder as a list of documents, each its fields with the id added. A
    missing folder gives an empty list."""
    board = {}
    for name in COLLECTIONS:
        folder = data_dir / name
        files = sorted(folder.glob("*.json")) if folder.is_dir() else []
        board[name] = [dict(doc["data"], id=doc["id"]) for doc in (json.loads(f.read_text(encoding="utf-8")) for f in files)]
    return board


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def parse_time(text):
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def utc_text(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M") + " UTC"


def board_title(board):
    meta = next((m for m in board["meta"] if m["id"] == "board"), {})
    return str(meta.get("title") or "Board")


def group_of(card):
    state = str(card.get("state") or "idle")
    return state if state in STATE_ORDER else "idle"


def open_asks(card, items):
    """The card's open items that ask the person, in the session's order. Notes the person wrote are not asks."""
    mine = [i for i in items if i.get("stream") == card["id"] and i.get("status") == "open" and i.get("askedBy") != "you"]
    return sorted(mine, key=lambda i: i.get("order") or 0)


def open_cards(board):
    """(card, open asks) for every card that is not done and not archived, in the board's order of states. Within a
    state, parked cards by due time (soonest first, those without a readable due last), other cards with an open ask
    first; then the session's order."""
    cards = [c for c in board["streams"] if not c.get("archived") and c.get("state") != "done"]

    def place(card):
        due = parse_time(card.get("due"))
        in_group = (due is None, due.timestamp() if due else 0) if group_of(card) == "parked" else (not open_asks(card, board["items"]), 0)
        return (STATE_ORDER.index(group_of(card)), in_group, card.get("order") or 0)
    return [(card, open_asks(card, board["items"])) for card in sorted(cards, key=place)]


def table_parts(block):
    """A table comes as head and rows, or as v with the header row first."""
    if "head" in block or "rows" in block:
        return block.get("head") or [], block.get("rows") or []
    table = block.get("v") or [[]]
    return table[0], table[1:]


def paragraph_text(text):
    """A paragraph that is only an absolute path shows as its last two parts."""
    text = str(text)
    if PATH_ONLY.match(text.strip()):
        return "/".join([part for part in text.strip().split("/") if part][-2:])
    return text


def blocks_html(blocks):
    parts = []
    for block in blocks if isinstance(blocks, list) else []:
        kind = block.get("t") if isinstance(block, dict) else None
        if kind == "p":
            parts.append("<p>" + esc(paragraph_text(block.get("v", ""))) + "</p>")
        elif kind == "h":
            parts.append("<h4>" + esc(block.get("v", "")) + "</h4>")
        elif kind == "list":
            parts.append("<ul>" + "".join("<li>" + esc(x) + "</li>" for x in block.get("v") or []) + "</ul>")
        elif kind in ("code", "note"):
            if block.get("label"):
                parts.append('<p class="label">' + esc(block["label"]) + "</p>")
            parts.append("<pre>" + esc(block.get("v", "")) + "</pre>")
        elif kind == "table":
            head, rows = table_parts(block)
            lines = ["<tr>" + "".join("<th>" + esc(h) + "</th>" for h in head) + "</tr>"] if head else []
            lines += ["<tr>" + "".join("<td>" + esc(x) + "</td>" for x in row) + "</tr>" for row in rows]
            parts.append('<div class="tablebox"><table>' + "".join(lines) + "</table></div>")
    return "\n".join(parts)


def option_text(option, index):
    """The option's text without a leading letter of its own, when that letter is the one the list shows for it."""
    text = str(option)
    own = OWN_LETTER.match(text)
    return text[own.end():] if own and own.group(1) == chr(ord("A") + index) else text


def ask_html(item, number=None):
    """One open item. number is the ask's place on a card that shows two or more, so the answer can name it."""
    heading = ("Ask " + str(number) + ": " if number else "") + str(item.get("title", ""))
    parts = ['<div class="ask">', "<h4>" + esc(heading) + "</h4>"]
    if item.get("recommend"):
        parts.append("<p><b>Recommended:</b> " + esc(item["recommend"]) + "</p>")
    parts.append(blocks_html(item.get("blocks")))
    options = item.get("options")
    if isinstance(options, list) and options:
        # Lettered, so the person can answer "W35 A".
        parts.append('<ol type="A">' + "".join("<li>" + esc(option_text(o, n)) + "</li>" for n, o in enumerate(options)) + "</ol>")
    parts.append("</div>")
    return "\n".join(part for part in parts if part)


def card_html(card, asks):
    state = group_of(card)
    number = '<span class="no">W' + esc(card["no"]) + "</span>" if isinstance(card.get("no"), int) and not isinstance(card.get("no"), bool) else ""
    parts = ['<section class="card ' + state + '">', "<h3>" + number + esc(card.get("title") or card["id"]) + "</h3>",
             '<p><span class="state ' + state + '">' + esc(STATE_LABELS.get(state, state)) + "</span></p>"]
    if card.get("news"):
        parts.append('<p class="news">' + esc(card["news"]) + "</p>")
    if card.get("next"):
        parts.append("<p><b>Next:</b> " + esc(card["next"]) + "</p>")
    if state == "parked" and (card.get("waitingOn") or card.get("due")):
        due = parse_time(card.get("due"))
        parts.append('<p class="muted">Waiting on ' + esc(card.get("waitingOn") or "nothing named") + ". Due " + esc(utc_text(due) if due else card.get("due") or "not set") + ".</p>")
    parts.append(blocks_html(card.get("blocks")))
    if len(asks) > 1:
        parts += [ask_html(item, n) for n, item in enumerate(asks, 1)]
    else:
        parts += [ask_html(item) for item in asks]
    parts.append("</section>")
    return "\n".join(part for part in parts if part)


def document(title, search, body):
    return "\n".join(["<!DOCTYPE html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
                      "<title>" + esc(title + " (copy)") + "</title>",
                      '<meta name="claude:search" content="' + esc(search) + '">',
                      '<meta name="viewport" content="width=device-width, initial-scale=1">',
                      "<style>" + STYLE + "</style>", "</head>", "<body>", "<main>", body, "</main>", "</body>", "</html>", ""])


def build(data_dir, now):
    """The copy's HTML, the sha256 of its card content (the time stamp left out), and the number of cards and asks."""
    board = read_data(data_dir)
    title = board_title(board)
    shown = open_cards(board)
    sections, group = [], None
    for card, asks in shown:
        if group_of(card) != group:
            group = group_of(card)
            sections.append("<h2>" + GROUP_NAMES[group] + "</h2>")
        sections.append(card_html(card, asks))
    if not shown:
        sections.append('<p class="muted">No open cards.</p>')
    heading, cards = "<h1>" + esc(title) + "</h1>", "\n".join(sections)
    digest = hashlib.sha256((heading + "\n" + cards).encode("utf-8")).hexdigest()

    stamp = '<p class="asof">As of ' + utc_text(now) + "</p>"
    note = '<p class="copynote">' + esc(COPY_NOTE) + "</p>"
    body = "\n".join([heading, stamp, note, cards])
    return document(title, SEARCH_TEXT, body), digest, len(shown), sum(len(asks) for _, asks in shown)


def build_off(data_dir, now):
    """The switched-off page: the board's title and one sentence, no card text. Its hash covers the title only."""
    title = board_title(read_data(data_dir))
    heading = "<h1>" + esc(title) + "</h1>"
    body = heading + "\n<p>This copy was switched off at " + utc_text(now) + ". The board is on the Mac.</p>"
    return document(title, OFF_SEARCH_TEXT, body), hashlib.sha256(("off\n" + heading).encode("utf-8")).hexdigest()
