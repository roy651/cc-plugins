"""Write a board snapshot (open.md, archived.md and a lossless snapshot.json) from a board read off claude.ai.

Usage:
  python3 snapshot.py <read_dir> <board_dir> <board_url>

<read_dir> holds a board's documents as ArtifactData saves them with `out_dir`: <collection>/<doc_id>.json, one file
per document, its fields only. snapshot.json keeps every document as {"id", "data"}, data exactly as read. The skill
uses this only to move a claude.ai board to a local one. board.py imports the md writer and the snapshot check.
"""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

COLLECTIONS = ["meta", "streams", "items", "talk", "log", "reads", "pins"]
# A document id as the board's database accepts it: one path segment, never "." or "..".
DOC_ID = re.compile(r"^(?!\.\.?$)[A-Za-z0-9_\-.~:@+]{1,200}$")


def read_collections(read_dir):
    collections = {}
    for name in COLLECTIONS:
        folder = read_dir / name
        if not folder.is_dir():
            sys.exit("No folder for the collection '" + name + "' in " + str(read_dir) + ". Read it first, or create the folder empty if the collection has no documents.")
        files = sorted(folder.glob("*.json"))
        collections[name] = [{"id": f.stem, "data": json.loads(f.read_text(encoding="utf-8"))} for f in files]
    return collections


def flat(docs):
    """Fields with the document id added, for building the md files."""
    return [dict(doc["data"], id=doc["id"]) for doc in docs]


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def blocks_to_md(blocks):
    lines = []
    for block in blocks if isinstance(blocks, list) else []:
        kind = block.get("t") if isinstance(block, dict) else None
        if kind == "p":
            lines += [str(block.get("v", "")), ""]
        elif kind == "h":
            lines += ["**" + str(block.get("v", "")) + "**", ""]
        elif kind == "list":
            lines += ["- " + str(x) for x in block.get("v") or []] + [""]
        elif kind in ("code", "note"):
            if block.get("label"):
                lines.append(str(block["label"]) + ":")
            lines += ["```", str(block.get("v", "")), "```", ""]
        elif kind == "table":
            # A table comes as head and rows, or as v with the header row first.
            if "head" in block or "rows" in block:
                head, rows = block.get("head") or [], block.get("rows") or []
            else:
                table = block.get("v") or [[]]
                head, rows = table[0], table[1:]
            width = max([len(head)] + [len(r) for r in rows]) or 1
            head = list(head) + [""] * (width - len(head))
            lines.append("| " + " | ".join(cell(h) for h in head) + " |")
            lines.append("|" + " --- |" * width)
            for row in rows:
                row = list(row) + [""] * (width - len(row))
                lines.append("| " + " | ".join(cell(x) for x in row) + " |")
            lines.append("")
    return lines


def item_to_md(item):
    lines = ["#### " + str(item.get("kind", "item")) + ", " + str(item.get("status", "")) + ": " + str(item.get("title", "")), ""]
    lines += blocks_to_md(item.get("blocks"))
    if item.get("options"):
        lines += ["Options: " + " / ".join(str(o) for o in item["options"]), ""]
    if item.get("recommend"):
        lines += ["Claude recommends: " + str(item["recommend"]), ""]
    mine = "\n".join(str(x) for x in [item.get("choice"), item.get("reply")] if x)
    if mine:
        lines += ["You: " + mine, ""]
    if item.get("answer"):
        lines += ["Claude: " + str(item["answer"]), ""]
    return lines


def stream_to_md(stream, items, talk):
    lines = ["## " + str(stream.get("title") or stream["id"]), ""]
    lines += ["State: " + str(stream.get("state", "")) + ". Updated: " + str(stream.get("updated", "")), ""]
    if stream.get("summary"):
        lines += [str(stream["summary"]), ""]
    for label, key in [("Running", "running"), ("Blocked on", "blocked"), ("Next", "next")]:
        if stream.get(key):
            lines.append("- " + label + ": " + str(stream[key]))
    lines.append("")
    lines += blocks_to_md(stream.get("blocks"))

    mine = sorted((i for i in items if i.get("stream") == stream["id"]), key=lambda i: i.get("order") or 0)
    if mine:
        lines += ["### Items", ""]
        for item in mine:
            lines += item_to_md(item)

    said = sorted((t for t in talk if t.get("stream") == stream["id"]), key=lambda t: str(t.get("at", "")))
    if said:
        lines += ["### Transcript", ""]
        for line in said:
            who = "Claude" if line.get("who") == "claude" else "You"
            when = str(line.get("at", ""))[:16].replace("T", " ")
            lines.append("- " + when + " UTC, " + who + ", " + str(line.get("kind", "")) + ": " + str(line.get("text", "")))
        lines.append("")
    return lines


def write_md(path, heading, streams, items, talk):
    lines = ["# " + heading, ""]
    for stream in sorted(streams, key=lambda s: s.get("order") or 0):
        lines += stream_to_md(stream, items, talk)
    if not streams:
        lines += ["No cards.", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def check_snapshot(snapshot_path, snapshot):
    """Stop with a clear message unless the snapshot is one this plugin wrote and every id can be written back."""
    collections = snapshot.get("collections") if isinstance(snapshot, dict) else None
    if not isinstance(collections, dict):
        sys.exit("Not a board snapshot: " + str(snapshot_path) + " has no 'collections'.")
    unknown = [name for name in collections if name not in COLLECTIONS]
    if unknown:
        sys.exit("Refusing to restore: the snapshot has collections this plugin does not know: " + ", ".join(unknown) + ".")
    for name in ["streams", "items"]:
        if not isinstance(collections.get(name), list):
            sys.exit("Refusing to restore: the snapshot's '" + name + "' is missing or not a list.")
    for name, docs in collections.items():
        if not isinstance(docs, list):
            sys.exit("Refusing to restore: the snapshot's '" + name + "' is not a list.")
        for doc in docs:
            if not isinstance(doc, dict) or not isinstance(doc.get("data"), dict) or not DOC_ID.match(str(doc.get("id", ""))):
                sys.exit("Refusing to restore: '" + name + "' has a document with a missing or bad id (an id is one segment, no '/'): " + json.dumps(doc.get("id") if isinstance(doc, dict) else doc) + ".")
    return collections


def main():
    read_dir, board_dir, url = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    collections = read_collections(read_dir)
    meta = next((m for m in flat(collections["meta"]) if m["id"] == "board"), {})
    title = str(meta.get("title") or "Board")
    taken_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    board_dir.mkdir(parents=True, exist_ok=True)
    snapshot = {"url": url, "title": title, "takenAt": taken_at, "collections": collections}
    (board_dir / "snapshot.json").write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")

    streams, items, talk = flat(collections["streams"]), flat(collections["items"]), flat(collections["talk"])
    open_streams = [s for s in streams if not s.get("archived")]
    archived_streams = [s for s in streams if s.get("archived")]
    write_md(board_dir / "open.md", title + ": open cards, " + taken_at, open_streams, items, talk)
    write_md(board_dir / "archived.md", title + ": archived cards, " + taken_at, archived_streams, items, talk)

    counts = ", ".join(name + " " + str(len(docs)) for name, docs in collections.items())
    print("Snapshot written to " + str(board_dir) + ": " + counts)


if __name__ == "__main__":
    main()
