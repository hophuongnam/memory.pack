"""Serialize hook writers, and protect external edits during metadata updates."""

import ctypes
import fcntl
import os
from pathlib import Path
import sys

from diagnostic import report


def exchange(a, b):
    # Preserve the displaced file even if another editor saved after the check.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        result = libc.renamex_np(os.fsencode(a), os.fsencode(b), 2)  # RENAME_SWAP
    else:
        result = libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2)
    if result:
        raise OSError(ctypes.get_errno(), "atomic exchange failed")


def publish(path, tmp, expected):
    if path.is_symlink() or path.read_bytes() != expected:
        tmp.unlink()
        return 2
    tmp.chmod(path.stat().st_mode & 0o777)
    proposed = tmp.read_bytes()
    exchange(path, tmp)
    if tmp.read_bytes() == expected:
        tmp.unlink()
        return 0
    # An uncoordinated editor won the race. Restore their version and retry.
    # Never discard either file if there was yet another concurrent save.
    if path.read_bytes() == proposed:
        exchange(path, tmp)
        if tmp.read_bytes() == proposed:
            tmp.unlink()
            return 2
    report("memory", "concurrent_versions_retained")
    return 1


def retire(path, expected):
    # Compare the actual displaced file. A replacement saved between a
    # check and unlink must survive, even if a third writer took the path.
    import uuid

    displaced = path.with_name(path.name + ".retired." + uuid.uuid4().hex)
    path.rename(displaced)
    if not displaced.is_symlink() and displaced.read_bytes() == expected:
        displaced.unlink()
        return 0
    try:
        os.link(displaced, path, follow_symlinks=False)
        displaced.unlink()
    finally:
        report("memory", "archive_changed")
    return 2


if __name__ == "__main__":
    try:
        action, root, *args = sys.argv[1:]
        if action == "lock":
            # Inherit the descriptor into Node. A crash releases the lock.
            with (Path(root) / ".memory-pack.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                os.set_inheritable(lock.fileno(), True)
                os.environ["MP_MEMORY_LOCK_FD"] = str(lock.fileno())
                os.execv(args[0], args)
        if action == "retire":
            sys.exit(retire(Path(root), sys.stdin.buffer.read()))
        sys.exit(publish(Path(root), Path(args[0]), sys.stdin.buffer.read()))
    except (OSError, AttributeError) as exc:
        report("memory", type(exc).__name__)
        raise
