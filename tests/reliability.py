"""Isolated cross-process regressions. Run from the checkout root."""

import concurrent.futures
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest


class Reliability(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.home = home = Path(work.name)
        self.prefix = home / "mp"
        self.conf = home / ".claude"
        self.mem = self.conf / "projects/-demo/memory"
        self.mem.mkdir(parents=True)
        self.settings = self.conf / "settings.json"
        self.state = self.conf / "hook_state"
        self.db = self.prefix / "index/search.db"
        self.env = dict(
            PATH=os.environ["PATH"], HOME=str(home), MEMORY_PACK_HOME=str(self.prefix)
        )
        stub = home / "osascript"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        self.env["PATH"] = str(home) + ":" + self.env["PATH"]
        self.hooks = home / "hooks"
        self.hooks.mkdir()
        for pattern in ("*.sh", "*.mjs", "*.py"):
            for f in Path("hooks").glob(pattern):
                shutil.copy(f, self.hooks)
        self.tr = self.mem.parent / "s.jsonl"
        self.tr.write_text('{"type":"user","message":{"content":"hey"}}\n' * 6)
        self.payload = dict(session_id="s", cwd="/demo", transcript_path=str(self.tr))
        self.idx = ["python3", "index/index-memories.py"]

    def call(self, *args, data=None, check=True, **env):
        return subprocess.run(
            args,
            env={**self.env, **env},
            text=True,
            capture_output=True,
            input=json.dumps(data or self.payload),
            check=check,
            timeout=15,
        )

    def test_unowned(self):
        self.prefix.mkdir()
        note = self.prefix / "important.txt"
        note.write_text("original")
        for flags in ([], ["--uninstall", "--purge"]):
            self.assertNotEqual(
                self.call("./install.sh", *flags, check=False).returncode, 0
            )
            self.assertEqual(note.read_text(), "original")

    def test_links(self):
        original = {
            "hooks": {
                "SessionEnd": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "/foreign/hooks/session-end.sh",
                            }
                        ]
                    }
                ]
            },
            "statusLine": {
                "type": "command",
                "command": "bash /foreign/statusline-command.sh",
            },
        }
        self.settings.write_text(json.dumps(original))
        links = [
            self.conf / "statusline-command.sh",
            self.conf / "skills/memory-search",
        ]
        for link in links:
            link.parent.mkdir(exist_ok=True)
            link.symlink_to(self.home / "mine")
        self.call("./install.sh")
        self.call("./install.sh", "--uninstall")
        self.assertEqual(json.loads(self.settings.read_text()), original)
        for link in links:
            self.assertEqual(os.readlink(link), str(self.home / "mine"))

    def test_prefix_and_doctor(self):
        p = self.home / "Nam's 本 pack"
        args = ["./install.sh", "--prefix", str(p)]
        self.call(*args)
        config = json.loads(self.settings.read_text())
        cmd = config["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertEqual(shlex.split(cmd), [str(p / "hooks/boot-inject.sh")])
        self.call("bash", "-c", cmd)
        self.assertTrue((p / ".memory-pack-install.json").exists())
        self.call(*args, "--doctor")
        (p / "hooks/boot-inject.sh").unlink()
        self.assertNotEqual(self.call(*args, "--doctor", check=False).returncode, 0)
        self.call(*args, "--uninstall", "--purge")
        self.assertFalse(p.exists())

    def test_relocate(self):
        self.call("./install.sh")
        extra = self.prefix / "unrelated.txt"
        extra.write_text("mine")
        self.call("./install.sh")
        self.assertEqual(extra.read_text(), "mine")
        new = self.home / "new pack"
        self.call("./install.sh", "--prefix", new)
        self.assertNotIn(str(self.prefix) + "/", self.settings.read_text())
        self.assertEqual(
            os.readlink(self.conf / "skills/memory-lint"),
            str(new / "skills/memory-lint"),
        )
        self.call("./install.sh", "--prefix", new, "--uninstall")
        self.assertEqual(json.loads(self.settings.read_text()), {})

    def test_uninstall_without_engine(self):
        self.call("./install.sh")
        shutil.rmtree(self.prefix)
        self.call("./install.sh", "--uninstall")
        self.assertFalse((self.conf / "statusline-command.sh").is_symlink())
        self.assertFalse((self.conf / "skills/memory-search").is_symlink())
        self.assertEqual(json.loads(self.settings.read_text()), {})

    def test_purge_keeps_extra_files(self):
        self.call("./install.sh")
        extra = self.prefix / "personal.md"
        extra.write_text("private")
        self.call("./install.sh", "--uninstall", "--purge", check=False)
        self.assertTrue(extra.is_file())
        self.assertEqual(extra.read_text(), "private")

    def test_stale_index(self):
        self.call("./install.sh")
        (self.mem / "new.md").write_text("new memory")
        result = self.call("./install.sh", "--doctor", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale index", result.stdout)
        self.call(*self.idx)
        self.call("./install.sh", "--doctor")

    def test_diagnostic_rotation(self):
        self.state.mkdir()
        log = self.state / "diagnostics.jsonl"
        log.write_bytes(b" " * (256 * 1024))
        self.call("python3", self.hooks / "diagnostic.py", "test", "fixture")
        self.assertEqual(json.loads(log.read_text())["event"], "fixture")
        self.assertTrue((self.state / "diagnostics.jsonl.1").is_file())

    def test_supervised_delivery(self):
        sdk = self.home / "sdk.mjs"
        sdk.write_text(
            """
import fs from 'node:fs';
export async function getSessionMessages() {
  return [{type:"user",message:{content:"real prompt"}}];
}
let calls = 0;
export async function* query() {
  if (++calls === 1) yield {type:"result",subtype:"success",result:"TITLE: delivered early"};
  else {
    for (let i=0; i<150 && !fs.existsSync(process.env.HOME+"/release"); i++)
      await new Promise(r=>setTimeout(r,20));
    yield {type:"result",subtype:"success",result:"PROPOSAL"};
  }
}
"""
        )
        ctx = self.context()
        self.call(self.hooks / "session-end.sh", CLAUDE_AGENT_SDK=str(sdk))
        for _ in range(120):
            if ctx.exists():
                break
            time.sleep(0.02)
        self.assertIn("delivered early", ctx.read_text())
        self.assertFalse((self.mem / "PENDING_MEMORIES.md").exists())
        ctx.rename(self.home / "consumed")
        ctx.write_text("fresh")
        (self.home / "release").touch()
        for _ in range(150):
            if not list(self.hooks.glob(".replay-pid-*.generation")):
                break
            time.sleep(0.02)
        self.assertTrue((self.mem / "PENDING_MEMORIES.md").exists())
        self.assertEqual(ctx.read_text(), "fresh")

    def test_direct_checkout_doctor(self):
        # Simulate the linked development workflow without writing to this repo.
        self.call("./install.sh")
        (self.prefix / ".memory-pack-install.json").unlink()
        (self.prefix / ".git").mkdir()
        self.call(self.prefix / "install.sh", "--doctor", MEMORY_PACK_HOME="")

    def test_busy(self):
        for name in ("one.md", "two.md"):
            (self.mem / name).write_text("note")
        self.call(*self.idx)
        inode = self.db.stat().st_ino
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        db.execute("BEGIN EXCLUSIVE")
        ret = self.call(*self.idx, "--file", self.mem / name, check=False)
        db.rollback()
        self.assertEqual(self.db.stat().st_ino, inode)
        self.assertNotEqual(ret.returncode, 0)
        self.assertIn("busy", (self.state / "diagnostics.jsonl").read_text().lower())
        self.call(*self.idx)
        self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 2)

    def test_edit(self):
        note = self.mem / "note.md"
        note.write_text("---\ntype: project\n---\nold\n")
        shim = self.home / "edit.cjs"
        shim.write_text(
            """
const fs = require('node:fs'), original = fs.writeFileSync;
let edited = false;
fs.writeFileSync = (p,...args) => {
  original(p,...args);
  if (!edited && String(p).includes('.recall.tmp.')) {
    edited = true;
    fs.appendFileSync(process.argv[2], 'correction');
  }
};
require('node:module').syncBuiltinESMExports();
"""
        )
        self.call(
            "node", "--require", shim, self.hooks / "update-recall.mjs", note, "s"
        )
        self.assertIn("correction", note.read_text())
        self.assertIn("recall_count: 1", note.read_text())

    def test_concurrent_recall(self):
        note = self.mem / "note.md"
        note.write_text("---\ntype: project\n---\n" + "note\n" * 40000)

        def recall(i):
            self.call("node", self.hooks / "update-recall.mjs", note, str(i % 5))

        with concurrent.futures.ThreadPoolExecutor(10) as pool:
            list(pool.map(recall, range(10)))
        self.assertIn("recall_count: 5\n", note.read_text()[:150])

    def context(self):
        key = self.call(
            "bash", "-c", "source hooks/_lib.sh; printf /demo | _mp_hash"
        ).stdout
        return self.hooks / (".boot-context-" + key)

    def test_archive_conflict(self):
        note = self.mem / "feedback_fixture.md"
        archived = self.mem / "archive" / note.name
        archived.parent.mkdir()
        note.write_text("---\ntype: feedback\n---\nnew")
        archived.write_text("---\ntype: feedback\nrecall_count: 7\n---\nold")
        shim = self.home / "edit.cjs"
        shim.write_text(
            """
const fs=require('node:fs'), path=require('node:path'), original=fs.writeFileSync;
let edited=false;
fs.writeFileSync=(p,...args)=>{
  original(p,...args);
  if (!edited && String(p).includes('.resurrect.tmp.')) {
    edited=true;
    fs.appendFileSync(process.argv[2], ' correction');
    fs.appendFileSync(path.join(path.dirname(process.argv[2]),'archive',path.basename(process.argv[2])), ' revision');
  }
};
require('node:module').syncBuiltinESMExports();
"""
        )
        self.call("node", "--require", shim, self.hooks / "archive-resurrect.mjs", note)
        self.assertIn("new correction", note.read_text())
        self.assertIn("old revision", archived.read_text())

    def test_parallel_promotion(self):
        (self.mem / "archive").mkdir()
        index = self.mem / "MEMORY.md"
        index.write_text("# Index\n## Projects\n")

        def promote(i):
            note = self.mem / "archive" / f"project_{i}.md"
            note.write_text("---\ntype: project\nrecall_count: 2\n---\nnote")
            self.call("node", self.hooks / "update-recall.mjs", note, "s")

        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(promote, range(4)))
        for i in range(4):
            self.assertEqual(index.read_text().count(f"](project_{i}.md)"), 1)

    def test_claim(self):
        ctx = self.context()
        ctx.write_text("TITLE: one\n")

        def start(i):
            return self.call(
                self.hooks / "boot-inject.sh",
                data=dict(
                    self.payload, session_id=str(i), hook_event_name="SessionStart"
                ),
            ).stdout

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(start, range(8)))
        self.assertEqual(sum("TITLE: one" in r for r in results), 1)
        self.assertEqual(
            (self.mem / "sessions.log.md").read_text().count("TITLE: one"), 1
        )
        Path(str(ctx) + ".claim.99999999").write_text("TITLE: abandoned\n")
        self.assertIn("TITLE: abandoned", start(99))

    def test_generation(self):
        ctx = self.context()
        b = self.home / "bin"
        b.mkdir()
        stub = b / "node"
        stub.write_text(
            """#!/bin/sh
if [ "$2" = old ]; then
  touch "$HOME/ready"
  while [ ! -f "$HOME/go" ]; do sleep .02; done
fi
echo "TITLE: $2" > "$MP_BOOT_CTX"
touch "$HOME/$2"
"""
        )
        stub.chmod(0o755)

        def launch(sid):
            self.call(
                self.hooks / "session-end.sh",
                data=dict(self.payload, session_id=sid),
                PATH=str(b) + ":" + self.env["PATH"],
            )

        def wait(path):
            for _ in range(150):
                if path.exists():
                    return
                time.sleep(0.02)
            self.fail(str(path))

        launch("old")
        try:
            wait(self.home / "ready")
            launch("latest")
            wait(self.home / "latest")
            wait(ctx)
        finally:
            (self.home / "go").touch()
        wait(self.home / "old")
        time.sleep(0.25)
        self.assertEqual(ctx.read_text().strip(), "TITLE: latest")

    def test_missing_sdk(self):
        lib = self.hooks / "_lib.mjs"
        lib.write_text(
            lib.read_text().replace(
                "export function resolveSdkSpecifier(",
                "export function resolveSdkSpecifier(){ return SDK_PKG; }\nfunction unused(",
            )
        )
        # Isolate resolution even on hosts with an engine-local SDK.
        result = self.call("node", self.hooks / "replay.mjs", check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        ctx = self.context()
        ctx.write_text("TITLE: before SDK")
        self.call(self.hooks / "session-end.sh")
        for _ in range(150):
            if ctx.exists():
                break
            time.sleep(0.02)
        self.assertIn("TITLE: before SDK", ctx.read_text())
        self.assertFalse(list(self.hooks.glob(".replay-error-*")))

    def test_incremental(self):
        stop = self.hooks / "auto-save-stop.sh"
        self.call(stop)
        cache = self.state / "s_transcript.json"
        self.assertTrue(cache.is_file())
        off = self.tr.stat().st_size
        with self.tr.open("a") as f:
            f.write('{"type":"user","message":{"content":"new"}}\n{"type":')
        self.call(stop)
        self.assertEqual(json.loads(cache.read_text())["scan_start"], off)
        self.assertEqual((self.state / "s_turns").read_text().split()[0], "7")
        self.tr.write_text('{"type":"user","message":{"content":"reset"}}\n')
        self.call(stop)
        self.assertEqual((self.state / "s_turns").read_text().split()[0], "1")

    def test_relevance(self):
        phrase = "kafka partition rebalancing ingest cluster"

        def query(prompt=phrase, **env):
            return self.call(
                self.hooks / "memory-search-inject.sh",
                data=dict(self.payload, prompt=prompt),
                **env,
            ).stdout

        remote = self.conf / "projects/-another/memory"
        remote.mkdir(parents=True)
        (remote / "foreign.md").write_text(phrase)
        self.call(*self.idx)
        self.assertIn("foreign.md", query())
        self.assertFalse(query("kafka garden soil compost humidity"))
        self.assertFalse(query(MEMORY_SEARCH_SCOPE="project"))
        (self.mem / "local.md").write_text(phrase)
        self.call(*self.idx)
        self.assertLess(query().index("local.md"), query().index("foreign.md"))
        self.assertFalse(query(MEMORY_SEARCH_THRESHOLD="-999"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
