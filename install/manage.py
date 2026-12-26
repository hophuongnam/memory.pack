"""Ownership and settings for the POSIX installer. Called from install.sh."""

import argparse
import fnmatch
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import sys
import tempfile

MARKER = ".memory-pack-install.json"
CONFIG = Path.home() / ".claude"
SETTINGS = CONFIG / "settings.json"
GUIDE = CONFIG / "CLAUDE.md"
SL = CONFIG / "statusline-command.sh"


def save(path, contents):
    if path.is_symlink():
        path = path.resolve()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(contents)
    os.replace(out.name, path)


def commands(prefix, entries):
    return [shlex.quote(str(prefix / "hooks" / e["script"])) for e in entries]


def merge(cfg, prefix, entries, sl, uninstall, previous):
    """Use the previous receipt for relocation and removed hooks, never basenames."""
    old = previous.get("prefix", cfg.get("env", {}).get("MEMORY_PACK_HOME"))
    owned = set(previous.get("commands", []))
    for root in [prefix] + ([Path(old)] if old and not uninstall else []):
        owned.update(commands(root, entries))
        owned.update(str(root / "hooks" / e["script"]) for e in entries)
    hooks = cfg.setdefault("hooks", {})
    for event, groups in list(hooks.items()):
        keep = []
        for group in groups:
            before = group.get("hooks", [])
            kept = [h for h in before if h.get("command") not in owned]
            if kept or not before:
                if before:
                    group["hooks"] = kept
                keep.append(group)
        if keep or not groups:
            hooks[event] = keep
        else:
            del hooks[event]
    env = cfg.setdefault("env", {})
    if uninstall:
        if env.get("MEMORY_PACK_HOME") == str(prefix):
            env.pop("MEMORY_PACK_HOME")
        for key in ("env", "hooks"):
            if not cfg[key] and not previous.get("empty_" + key):
                del cfg[key]
    else:
        env["MEMORY_PACK_HOME"] = str(prefix)
        for e, cmd in zip(entries, commands(prefix, entries)):
            hook = {"type": "command", "command": cmd}
            if "timeout" in e:
                hook["timeout"] = e["timeout"]
            group = {"hooks": [hook]}
            if "matcher" in e:
                group["matcher"] = e["matcher"]
            hooks.setdefault(e["event"], []).append(group)
    if sl:
        cmd = "bash " + shlex.quote(str(sl))
        known = {cmd, "bash " + str(sl)}
        if old:
            known.add("bash " + str(Path(old) / "statusline-command.sh"))
        line = cfg.get("statusLine") or {}
        if uninstall:
            if line.get("command") in known:
                cfg.pop("statusLine", None)
        elif "statusLine" not in cfg or line.get("command") in known:
            cfg["statusLine"] = dict(line, type="command", command=cmd)
    return cfg


def receipt(prefix):
    marker = prefix / MARKER
    if not marker.exists():
        return {}
    if marker.is_symlink():
        sys.exit("refusing a symlinked installation receipt")
    data = json.loads(marker.read_text())
    if (
        data.get("version") != 1
        or data.get("prefix") != str(prefix)
        or not {"install.sh", "hooks/_lib.sh", "install/manage.py"}.issubset(
            data.get("files", [])
        )
    ):
        sys.exit("invalid installation receipt at " + str(prefix))
    return data


def validate(prefix, source, cfg, prior, args):
    p = prefix.resolve()
    home = Path.home().resolve()
    if (
        prefix.is_symlink()
        or p == home
        or p in home.parents
        or p in source.parents
        or p == CONFIG.resolve()
        or (p / ".git").exists()
        or (not args.uninstall and (source == p or source in p.parents))
    ):
        sys.exit("refusing unsafe installation path " + str(prefix))
    if args.purge and (not args.uninstall or not prior):
        sys.exit("purge requires --uninstall and a matching installation receipt")
    if args.purge:
        # Never recursively remove arbitrary contents just because the parent
        # was installed here once. Explicit SDK installs own their npm tree.
        tracked = set(prior["files"]) | {MARKER}
        runtime = [
            "hooks/.boot-context-*",
            "hooks/.boot-marker-*",
            "hooks/.skip-replay-*",
            "hooks/.replay-*",
            "hooks/.statusline-clock-*",
            "index/search.db",
            "index/search.db-*",
            "*/__pycache__/*.pyc",
        ]
        if prior.get("sdk"):
            runtime += ["node_modules/*", "package.json", "package-lock.json"]
        purge_files = []
        for item in prefix.rglob("*"):
            name = str(item.relative_to(prefix))
            if item.is_dir() and not item.is_symlink():
                continue
            if name not in tracked and not any(
                fnmatch.fnmatchcase(name, x) for x in runtime
            ):
                sys.exit("purge refused, unrelated file at " + str(item))
            purge_files.append(item)
        return purge_files
    if args.uninstall or prior or not prefix.exists() or not any(prefix.iterdir()):
        return
    # Upgrade pre-receipt installations only when the host wiring agrees.
    if cfg.get("env", {}).get("MEMORY_PACK_HOME") == str(prefix) and all(
        (prefix / f).is_file()
        for f in [
            "install/hooks.manifest.json",
            "hooks/_lib.sh",
            "index/index-memories.py",
            "install.sh",
        ]
    ):
        return
    sys.exit("refusing nonempty unrecognized prefix " + str(prefix))


def place(source, prefix, exclude, previous):
    files = []
    for folder, dirs, names in os.walk(source):
        rel = Path(folder).relative_to(source)

        def included(name):
            return not any(
                fnmatch.fnmatchcase(str(rel / name) if "/" in x else name, x)
                for x in exclude
            )

        dirs[:] = [d for d in dirs if included(d)]
        for name in names:
            if included(name) and not (Path(folder) / name).is_symlink():
                files.append(str(rel / name))
    prefix.mkdir(parents=True, exist_ok=True)
    # Only prune paths recorded by a previous installation. Unrelated files,
    # SDK packages and runtime state are never candidates for removal.
    for name in set(previous.get("files", [])) | set(files):
        dest = prefix / name
        if (
            Path(name).is_absolute()
            or ".." in Path(name).parts
            or dest.parent.resolve() != prefix.resolve() / Path(name).parent
            or dest.is_symlink()
        ):
            sys.exit("unsafe managed path " + str(dest))
    for name in files:
        dest = prefix / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
            tmp = Path(out.name)
        shutil.copy2(source / name, tmp)
        if dest.suffix in (".sh", ".mjs", ".py"):
            tmp.chmod(tmp.stat().st_mode | 0o111)
        os.replace(tmp, dest)
    for name in set(previous.get("files", [])) - set(files):
        dest = prefix / name
        if dest.is_file():
            dest.unlink()
    return sorted(files)


def doctor(prefix, cfg, entries, prior):
    errors = []
    if not prior:
        if (prefix / ".git").exists() and (prefix / "install/manage.py").is_file():
            print("Checking a linked development checkout")
            prior = {
                "links": {str(SL): str(prefix / SL.name)},
                "files": [
                    "hooks/transcript.py",
                    "hooks/replay_worker.py",
                    "hooks/diagnostic.py",
                    "hooks/_lib.mjs",
                    "hooks/_lib.sh",
                    "hooks/memory_write.py",
                ],
            }
            for folder in (prefix / "skills").glob("*/SKILL.md"):
                prior["links"][str(CONFIG / "skills" / folder.parent.name)] = str(
                    folder.parent
                )
        else:
            errors.append("installation receipt missing")
    if cfg.get("env", {}).get("MEMORY_PACK_HOME") != str(prefix):
        errors.append("settings env.MEMORY_PACK_HOME is incorrect")
    for required in prior.get("files", []):
        if (
            required.startswith(("hooks/", "index/", "install/"))
            and not (prefix / required).is_file()
        ):
            errors.append("missing " + required)
    for e, cmd in zip(entries, commands(prefix, entries)):
        groups = cfg.get("hooks", {}).get(e["event"], [])
        count = sum(
            h.get("command") == cmd
            for g in groups
            if g.get("matcher") == e.get("matcher")
            for h in g.get("hooks", [])
        )
        if count != 1 or not os.access(prefix / "hooks" / e["script"], os.X_OK):
            errors.append("check " + e["event"] + " " + e["script"])
    for path, target in prior.get("links", {}).items():
        if (
            not Path(path).is_symlink()
            or os.readlink(path) != target
            or not Path(path).exists()
        ):
            errors.append("check symlink " + path)
    if (
        prior.get("statusline")
        and cfg.get("statusLine", {}).get("command") != prior["statusline"]
    ):
        errors.append("statusLine command changed")
    try:
        db = prefix / "index/search.db"
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            count = conn.execute("SELECT count(*) FROM memories").fetchone()[0]
            indexed = dict(conn.execute("SELECT abs_path,mtime FROM files"))
        paths = (CONFIG / "projects").glob("*/memory/**/*.md")
        current = {
            str(f): f.stat().st_mtime_ns
            for f in paths
            if not f.name.startswith(".")
            and f.name
            not in {"MEMORY.md", "SESSIONS.md", "SCHEMA.md", "PENDING_MEMORIES.md"}
        }
        if current != indexed or count != len(indexed):
            errors.append("stale index, run index/index-memories.py")
    except (OSError, sqlite3.Error) as exc:
        errors.append("index unavailable " + str(exc))
    for problem in errors:
        print("FAIL", problem)
    if errors:
        sys.exit(1)
    print("OK installation, commands, links and search index")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--statusline", type=Path)
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--purge", action="store_true")
    parser.add_argument("--with-sdk", action="store_true")
    parser.add_argument("--doctor", action="store_true")
    parser.add_argument("exclude", nargs="*")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1]
    prefix = args.prefix
    manifest = args.manifest or source / "install/hooks.manifest.json"
    entries = json.loads(manifest.read_text())["entries"]
    if args.manifest:
        json.dump(
            merge(
                json.load(sys.stdin),
                prefix,
                entries,
                args.statusline,
                args.uninstall,
                {},
            ),
            sys.stdout,
            indent=2,
        )
        return
    cfg = json.loads((SETTINGS.read_bytes() if SETTINGS.exists() else b"") or b"{}")
    if not isinstance(cfg, dict):
        sys.exit("settings.json must contain a JSON object")
    prior = receipt(prefix)
    if args.doctor:
        doctor(prefix, cfg, entries, prior)
        return
    purge_files = validate(prefix, source, cfg, prior, args)
    CONFIG.mkdir(parents=True, exist_ok=True)
    old = cfg.get("env", {}).get("MEMORY_PACK_HOME")
    if args.uninstall and old and old != str(prefix):
        sys.exit("different active prefix, specify --prefix " + shlex.quote(old))
    previous = prior
    if not args.uninstall and old and old != str(prefix):
        previous = receipt(Path(old))
    ptr = (
        "See `"
        + str(prefix)
        + "/SCHEMA.md` for the canonical auto-memory schema (Memory.Pack)."
    )
    lines = GUIDE.read_bytes().splitlines(keepends=True) if GUIDE.exists() else []
    if previous.get("pointer") or (not previous and old == str(prefix)):
        line = previous.get("pointer", ptr).encode() + b"\n"
        if line in lines:
            lines.remove(line)
    if args.uninstall:
        # A pre-receipt or manually removed engine can still have exact,
        # dangling links. Never follow or delete a different target.
        links = prior.get("links")
        if links is None and old == str(prefix):
            links = {str(SL): str(prefix / SL.name)}
            links.update(
                {
                    str(CONFIG / "skills" / f.name): str(prefix / "skills" / f.name)
                    for f in (source / "skills").iterdir()
                    if f.is_dir()
                }
            )
        for name, target in (links or {}).items():
            link = Path(name)
            if link != SL and link.parent != CONFIG / "skills":
                continue
            expected = prefix / SL.name if link == SL else prefix / "skills" / link.name
            if (
                target == str(expected)
                and link.is_symlink()
                and os.readlink(link) == target
            ):
                link.unlink()
        sl = (
            SL
            if prior.get("statusline")
            or (not prior and old == str(prefix) and not os.path.lexists(SL))
            else None
        )
        merge(cfg, prefix, entries, sl, True, prior)
    else:
        files = place(source, prefix, args.exclude, prior)
        info = dict(
            version=1,
            prefix=str(prefix),
            files=files,
            links={},
            commands=commands(prefix, entries),
        )
        info["sdk"] = prior.get("sdk", False) or args.with_sdk
        for key in ("hooks", "env"):
            info["empty_" + key] = previous.get("empty_" + key, cfg.get(key) == {})
        (CONFIG / "skills").mkdir(exist_ok=True)
        skills = sorted(
            {
                prefix / Path(name).parent
                for name in files
                if name.startswith("skills/") and name.endswith("/SKILL.md")
            }
        )
        for target in [prefix / SL.name, *skills]:
            link = SL if target == prefix / SL.name else CONFIG / "skills" / target.name
            if os.path.lexists(link):
                if not link.is_symlink() or os.readlink(link) not in (
                    str(target),
                    previous.get("links", {}).get(str(link)),
                ):
                    print("preserved existing", link, file=sys.stderr)
                    continue
                if os.readlink(link) != str(target):
                    link.unlink()
            if not link.is_symlink():
                link.symlink_to(target)
            info["links"][str(link)] = str(target)
        sl = SL if str(SL) in info["links"] else None
        merge(cfg, prefix, entries, sl, False, previous)
        if sl and cfg["statusLine"].get("command") == "bash " + shlex.quote(str(SL)):
            info["statusline"] = cfg["statusLine"]["command"]
        if not any(ptr.encode() in line for line in lines):
            if lines and not lines[-1].endswith(b"\n"):
                lines.append(b"\n")
            lines.append(ptr.encode() + b"\n")
            info["pointer"] = ptr
        save(prefix / MARKER, json.dumps(info, indent=2).encode())
        backup = CONFIG / "settings.json.mp-bak"
        if not backup.exists():
            save(backup, SETTINGS.read_bytes() if SETTINGS.exists() else b"{}")
    if SETTINGS.exists() or not args.uninstall:
        save(SETTINGS, (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode())
    if lines or GUIDE.exists():
        content = b"".join(lines)
        if not GUIDE.exists() or GUIDE.read_bytes() != content:
            save(GUIDE, content)
    if args.purge:
        # A file created during uninstall was never approved for removal.
        for item in purge_files:
            if item != prefix / MARKER:
                item.unlink(missing_ok=True)
        for root, dirs, _ in os.walk(prefix, topdown=False):
            for name in dirs:
                (Path(root) / name).rmdir()
        (prefix / MARKER).unlink()
        prefix.rmdir()


if __name__ == "__main__":
    main()
