"""Offline smoke benchmark for injected relevance, noise and context size."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
NOTES = {
    "queue": "kafka partition rebalancing ingest cluster",
    "database": "sqlite checkpoint latency contention journal",
    "network": "proxy timeout routing upstream retry",
    "garden": "greenhouse seedlings irrigation timer compost",
}
QUERIES = [
    ("kafka partition rebalancing ingest cluster", "queue"),
    ("sqlite checkpoint latency contention journal", "database"),
    ("proxy upstream retry routing timeout", "network"),
    ("check greenhouse seedlings irrigation timer compost", "garden"),
    ("kafka chocolate volcano glacier mars", None),
    ("greenhouse shard latency timeout orbit", None),
    ("rebuild android notification launcher", None),
    ("review recent commits please", None),
]


def benchmark(size):
    with tempfile.TemporaryDirectory() as scratch:
        env = dict(PATH=os.environ["PATH"], HOME=scratch, MEMORY_PACK_HOME=scratch)
        memory = Path(scratch) / ".claude/projects/-demo/memory"
        memory.mkdir(parents=True)
        for name, text in NOTES.items():
            (memory / (name + ".md")).write_text(
                f"---\nname: {name}\ndescription: {text}\ntype: reference\n---\n{text}\n"
            )
        for i in range(size - len(NOTES)):
            (memory / f"other{i}.md").write_text(
                f"Unrelated astronomy observation number {i}"
            )
        subprocess.run(
            ["python3", ROOT / "index/index-memories.py", "--quiet"],
            env=env,
            check=True,
        )
        hits = false_hits = total = 0
        start = time.monotonic()
        for query, expected in QUERIES:
            result = subprocess.check_output(
                ["bash", ROOT / "hooks/memory-search-inject.sh"],
                env=env,
                text=True,
                input=json.dumps(dict(prompt=query, cwd="/demo")),
            )
            context = (
                json.loads(result)["hookSpecificOutput"]["additionalContext"]
                if result
                else ""
            )
            paths = re.findall(r"/memory/(\w+)\.md", context)
            hits += int(expected is not None and paths[:1] == [expected])
            false_hits += sum(name != expected for name in paths)
            total += len(context.encode())
        ms = 1000 * (time.monotonic() - start) / len(QUERIES)
        positives = sum(name is not None for _, name in QUERIES)
        print(
            f"{size} notes, top result correct {hits}/{positives}, unrelated hits {false_hits}, "
            f"{total/len(QUERIES):.0f} bytes/prompt, {ms:.1f} ms/prompt"
        )
        return hits == positives and false_hits == 0


if __name__ == "__main__":
    raise SystemExit(0 if all([benchmark(4), benchmark(80)]) else 1)
