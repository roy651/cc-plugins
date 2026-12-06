"""Write a board snapshot (open.md, archived.md and a lossless snapshot.json), or plan a restore from one.

Usage:
  python3 snapshot.py <read_dir> <board_dir> <board_url>
  python3 snapshot.py restore-plan [--missing-only] <snapshot.json> <target_read_dir> <plan_dir>

<read_dir> and <target_read_dir> hold a board's documents as ArtifactData saves them with `out_dir`:
<collection>/<doc_id>.json, one file per document, its fields only. snapshot.json keeps every document as
{"id", "data"}, data exactly as read.

restore-plan writes nothing to any board. It refuses unless the target board's `streams` and `items` were read and
are both empty. Then it writes each document's data to <plan_dir>/<collection>/<doc_id>.json and prints, per
collection, one ArtifactData batch entry per document. The session sends those entries itself, in batches.

--missing-only finishes a restore of the same snapshot that stopped part way. It needs every collection of the
target read, refuses a target that holds a card or item the snapshot does not have, and lists only the documents
the target lacks.
"""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

COLLECTIONS = ["meta", "streams", "items", "talk", "log", "reads", "pins"]
BATCH_LIMIT = 50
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


def read_documents(folder):
    """The documents saved in one collection folder, by id. None when the folder was never made."""
    if not folder.is_dir():
        return None
    return {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in sorted(folder.glob("*.json"))}


def check_snapshot(snapshot_path, snapshot):
    """Stop with a clear message unless the snapshot is one this plugin wrote and every id can be written back."""
    collections = snapshot.get("collections") if isinstance(snapshot, dict) else None
    if not isinstance(collections, dict):
        sys.exit("Not a board snapshot: " + str(snapshot_path) + " has no 'collections'.")
    unknown = [name for name in collections if name not in COLLECTIONS]
    if unknown:
        sys.exit("Refusing to plan a restore: the snapshot has collections this plugin does not know: " + ", ".join(unknown) + ".")
    for name in ["streams", "items"]:
        if not isinstance(collections.get(name), list):
            sys.exit("Refusing to plan a restore: the snapshot's '" + name + "' is missing or not a list.")
    for name, docs in collections.items():
        if not isinstance(docs, list):
            sys.exit("Refusing to plan a restore: the snapshot's '" + name + "' is not a list.")
        for doc in docs:
            if not isinstance(doc, dict) or not isinstance(doc.get("data"), dict) or not DOC_ID.match(str(doc.get("id", ""))):
                sys.exit("Refusing to plan a restore: '" + name + "' has a document with a missing or bad id (an id is one segment, no '/'): " + json.dumps(doc.get("id") if isinstance(doc, dict) else doc) + ".")
    return collections


def restore_plan(snapshot_path, target_dir, plan_dir, missing_only):
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    collections = check_snapshot(snapshot_path, snapshot)
    plan_dir = plan_dir.resolve()

    target = {name: read_documents(target_dir / name) for name in COLLECTIONS}
    needed = COLLECTIONS if missing_only else ["streams", "items"]
    for name in needed:
        if target[name] is None:
            sys.exit("Refusing to plan a restore: the target board's '" + name + "' was not read. List it into " + str(target_dir / name) + " first, and create the folder empty if it has no documents.")
    if missing_only:
        # Finish only a restore of this same snapshot: every card and item on the target must come from it.
        for name in ["streams", "items"]:
            foreign = sorted(set(target[name]) - {doc["id"] for doc in collections[name]})
            if foreign:
                sys.exit("Refusing to plan a restore: the target board has " + name + " that are not in this snapshot (" + ", ".join(foreign) + "). --missing-only only finishes a restore of the same snapshot.")
    elif target["streams"] or target["items"]:
        # Restore only into an empty board, so no card or item the person has is overwritten.
        sys.exit("Refusing to plan a restore: the target board is not empty (streams " + str(len(target["streams"])) + ", items " + str(len(target["items"])) + "). Restore only into a new board that has no cards and no items.")

    names = [n for n in COLLECTIONS if n in collections]
    print("Restore plan from " + str(snapshot_path) + ": board '" + str(snapshot.get("title", "")) + "', taken " + str(snapshot.get("takenAt", "")) + (", only the documents the target lacks." if missing_only else "."))
    total = 0
    for name in names:
        existing = target.get(name) or {}
        docs = [doc for doc in collections[name] if not (missing_only and doc["id"] in existing)]
        print(name + ": " + str(len(docs)) + " document" + ("" if len(docs) == 1 else "s"))
        folder = plan_dir / name
        folder.mkdir(parents=True, exist_ok=True)
        for doc in docs:
            data_file = folder / (doc["id"] + ".json")
            data_file.write_text(json.dumps(doc["data"], indent=2, ensure_ascii=False), encoding="utf-8")
            entry = {"op": "set", "collection": name, "doc_id": doc["id"], "file_path": str(data_file)}
            if doc["id"] in existing:
                # The new board already has this document (its first meta or log line): the write needs its version.
                entry["exists"] = True
            print(json.dumps(entry, ensure_ascii=False))
        total += len(docs)
    batches = (total + BATCH_LIMIT - 1) // BATCH_LIMIT
    print("Total: " + str(total) + " documents, " + str(batches) + " batch" + ("" if batches == 1 else "es") + " of at most " + str(BATCH_LIMIT) + ".")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "restore-plan":
        args = sys.argv[2:]
        missing_only = "--missing-only" in args
        args = [a for a in args if a != "--missing-only"]
        restore_plan(Path(args[0]), Path(args[1]), Path(args[2]), missing_only)
        return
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
