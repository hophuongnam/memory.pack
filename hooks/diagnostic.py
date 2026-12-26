"""Bounded worker diagnostics. Do not log transcripts, queries or file contents."""

import fcntl
import json
import os
from pathlib import Path
import sys
import time


def report(worker, event):
    state = Path.home() / ".claude/hook_state"
    path = state / "diagnostics.jsonl"
    try:
        state.mkdir(parents=True, exist_ok=True)
        with (state / ".diagnostics.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if path.exists() and path.stat().st_size >= 256 * 1024:
                os.replace(path, state / "diagnostics.jsonl.1")
            with path.open("a") as stream:
                print(
                    json.dumps(dict(time=int(time.time()), worker=worker, event=event)),
                    file=stream,
                )
    except OSError:
        pass


if __name__ == "__main__":
    report(*sys.argv[1:])
