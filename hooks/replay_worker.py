"""Detached replay supervisor. Only the latest launch may publish project state."""

import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

from diagnostic import report

env = os.environ
live = Path(env["MP_LIVE"])
last = Path(env["MP_LAST_BOOT"])
pid = Path(env["MP_PID_FILE"])
error = Path(env["MP_ERR_MARKER"])
log = Path(str(error) + ".log")
generation = Path(str(pid) + ".generation")
token = env.get("MP_GENERATION") or uuid.uuid4().hex
stage = Path(str(live) + ".tmp." + token)
stderr = Path(str(log) + "." + token)


def locked():
    handle = open(str(pid) + ".lock", "a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def current():
    return generation.exists() and generation.read_text() == token


def notify(message):
    if sys.platform == "darwin":
        script = "on run argv\n display notification (item 1 of argv) with title (item 2 of argv)\nend run"
        try:
            subprocess.run(
                ["osascript", "-e", script, message, env["MP_NOTIFY_TITLE"]], timeout=3
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


def launch():
    with locked():
        if live.is_file():
            try:
                live.replace(last)
            except FileNotFoundError:
                pass  # claimed by boot-inject
        error.unlink(missing_ok=True)
        log.unlink(missing_ok=True)
        generation.write_text(token)
        child = subprocess.Popen(
            [sys.executable, __file__, "run"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=dict(
                env, MP_GENERATION=token, MP_BOOT_CTX=str(stage), MP_SUPERVISOR=__file__
            ),
        )
        pid.write_text(str(child.pid))


def run():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    # Exit 2 includes disabled replay. Avoid notifying on this benign path.
    with stderr.open("wb") as err:
        try:
            result = subprocess.run(
                ["node", env["MP_REPLAY"], env["MP_SESSION_ID"], env["MP_PROJECT_KEY"]],
                stdout=subprocess.PIPE,
                stderr=err,
            )
            status, output = result.returncode, result.stdout
        except OSError as exc:
            err.write(str(exc).encode())
            status, output = 3, b""
    with locked():
        if not current():
            return
        if stage.is_file() and stage.stat().st_size:
            stage.replace(live)
        if status == 0:
            if output.strip():
                stage.write_bytes(output)
                stage.replace(live)
            message = "Replay finished"
        elif status == 2:
            if not live.exists() and last.is_file():
                text = last.read_text()
                if text.startswith("[Carry-forward:"):
                    text = text.partition("\n")[2].lstrip("\n")
                stage.write_text(
                    "[Carry-forward: replay unavailable or skipped. Summary from a prior session.]\n\n"
                    + text
                )
                stage.replace(live)
            return
        else:
            stderr.replace(log)
            tail = (
                " ".join(log.read_bytes()[-400:].decode(errors="replace").split())
                or "no stderr"
            )
            error.write_text(f"exit={status}\nreason={tail}\n")
            report("replay", f"exit_{status}")
            if not live.exists():
                stage.write_text(
                    f"TITLE: Replay failed for prior session\nSUMMARY: replay.mjs exited {status}. stderr tail: {tail}\nTODO: investigate {log}\nDECISIONS: none\n"
                )
                stage.replace(live)
            message = "Replay failed"
    notify(message)


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "launch":
        launch()
    elif action == "deliver":
        with locked():
            if current():
                stage.replace(live)
    elif action == "run":
        try:
            run()
        except Exception as exc:
            report("replay", type(exc).__name__)
            raise
        finally:
            stage.unlink(missing_ok=True)
            stderr.unlink(missing_ok=True)
            with locked():
                if current():
                    pid.unlink(missing_ok=True)
                    generation.unlink(missing_ok=True)
