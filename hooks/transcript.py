"""One incremental JSONL reader for autosave, replay eligibility and token rate."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from diagnostic import report

EDIT = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
EXEC = {"Bash", "remote_run", "remote_script"}
USAGE = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def consume(state, row):
    if not isinstance(row, dict):
        return
    role = row.get("type")
    if role not in ("user", "assistant") or (role == "user" and row.get("isMeta")):
        return
    message = row.get("message") or {}
    if not isinstance(message, dict):
        return
    content = message.get("content")
    blocks = (
        [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    )
    texts = [
        b["text"]
        for b in blocks
        if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"]
    ]
    results = [b for b in blocks if b.get("type") == "tool_result"]
    if (
        role == "user"
        and not results
        and isinstance(content, (str, list))
        and state["pending"]
    ):
        state["bounds"].append(state["pending"])
    state["pending"] = 0
    if role == "assistant":
        chars = len(texts[0]) if texts else 0
        usage = message.get("usage")
        if isinstance(usage, dict):
            state["pending"] = sum(
                v for k in USAGE if isinstance(v := usage.get(k), int)
            )
        for b in blocks:
            if b.get("type") != "tool_use":
                continue
            name = b.get("name") or ""
            if name.split("__")[-1] in EXEC and b.get("id"):
                state["exec"][b["id"]] = True
            if name in EDIT:
                state["relevant"] += len(compact(b.get("input") or {}))
    elif results:
        chars = 0
        for b in results:
            if state["exec"].pop(b.get("tool_use_id"), None):
                value = b.get("content")
                state["relevant"] += len(
                    value if isinstance(value, str) else compact(value)
                )
    elif isinstance(content, str):
        chars = len(content)
        state["turns"] += int("<command-message>" not in content)
    elif isinstance(content, list):
        chars = len("\n".join(texts))
        state["turns"] += 1
    else:
        return
    state["conversation"] += chars
    state["relevant"] += chars


def anchor(stream, end):
    # Verify prefix and checkpoint boundary with bounded reads.
    stream.seek(0)
    first = stream.read(min(4096, end))
    stream.seek(max(0, end - 4096))
    return hashlib.sha256(first + stream.read(min(4096, end))).hexdigest()


def scan(stream, cache):
    stat = os.fstat(stream.fileno())
    identity = [stat.st_dev, stat.st_ino]
    state = dict(
        version=1,
        identity=identity,
        offset=0,
        turns=0,
        conversation=0,
        relevant=0,
        pending=0,
        bounds=[],
        exec={},
    )
    if cache:
        try:
            prev = json.loads(cache.read_bytes())
            if (
                isinstance(prev, dict)
                and all(type(prev.get(k)) is type(v) for k, v in state.items())
                and prev["version"] == 1
                and prev["identity"] == identity
                and 0 <= prev["offset"] <= stat.st_size
                and (stat.st_size > prev["size"] or stat.st_mtime_ns == prev["mtime"])
                and prev["anchor"] == anchor(stream, prev["offset"])
            ):
                state = prev
        except (OSError, ValueError, KeyError, TypeError):
            pass
    stream.seek(state["offset"])
    state["scan_start"] = state["offset"]
    # Never checkpoint a partial record. Include a complete last record
    # without a newline in this response, then re-read it next time.
    tail = None
    while stream.tell() < stat.st_size:
        line = stream.readline(stat.st_size - stream.tell())
        if not line.endswith(b"\n"):
            tail = line
            break
        try:
            consume(state, json.loads(line))
        except ValueError:
            pass
        state["offset"] = stream.tell()
    if cache:
        state.update(
            mtime=stat.st_mtime_ns,
            size=stat.st_size,
            anchor=anchor(stream, state["offset"]),
        )
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as out:
                out.write(compact(state).encode())
            os.replace(out.name, cache)
        except OSError:
            report("transcript", "cache_write_failed")
    if tail:
        try:
            consume(state, json.loads(tail))
        except ValueError:
            pass
    return state


def main():
    path, sid, *mode = sys.argv[1:]
    cache = None
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", sid):
        cache = Path.home() / ".claude/hook_state" / (sid + "_transcript.json")
    try:
        with open(path, "rb") as stream:
            state = scan(stream, cache)
    except OSError:
        if path:
            report("transcript", "read_failed")
        if not mode:
            print("0 0 0")
        return
    if not mode:
        print(state["turns"], state["conversation"], state["relevant"])
        return
    last = int(mode[0])
    bounds = state["bounds"] + [state["pending"]]
    if max(bounds) < last:
        last = 0
    for value in bounds:
        if value > last:
            print(value)
            last = value


if __name__ == "__main__":
    main()
