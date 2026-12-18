#!/usr/bin/env python3
"""Report or move known, reproducible macOS application caches to the Trash."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import stat
import subprocess
import sys

CACHE_CONTENTS = frozenset({"Cache_Data", "No_Vary_Search", ".DS_Store"})
CODE_CACHE_CONTENTS = frozenset({"js", "wasm", ".DS_Store"})
NPM_CONTENTS = frozenset({"content-v2", "index-v5", "tmp", ".DS_Store"})
WECHAT_PROFILE = re.compile(r"(?:multitab|webview|web_shell|game)(?:_[a-f0-9]{32})?")
APP_PROCESSES = {
    "codex": re.compile(r"/(?:ChatGPT|Codex)(?: \([^/]+\))?\.app/|/CodexCLI\.app/"),
    "wechat": re.compile(r"/(?:WeChat|微信|WeChatAppEx|WeChatHelper)\.app/"),
    "wework": re.compile(r"/(?:企业微信|WeWork|WeCom)\.app/"),
    "vscode": re.compile(r"/Visual Studio Code(?: - Insiders)?\.app/"),
    "npm": re.compile(r"(?mi)^\s*(?:\S*/)?(?:npm|npx)(?:\s|$)|(?:^|[ /])(?:npm|npx)-cli\.js\b"),
}


@dataclass(frozen=True)
class Candidate:
    app: str
    path: Path
    content_names: frozenset[str] | None = None


def candidates(home):
    cache = home / "Library/Caches/Codex/Default"
    bases = [cache, cache / "Partitions/codex-browser-app", cache / "Partitions/codex-mcp-app-sandbox%3Ashared"]
    wework = home / "Library/Containers/com.tencent.WeWorkMac/Data/Documents/cefcache/Default"
    wechat = home / "Library/Containers/com.tencent.xinWeChat/Data/Library/Caches/profiles"
    groups = [("codex", base) for base in bases] + [("wework", wework)]
    if wechat.is_dir() and wechat.resolve() == wechat:
        groups.extend(("wechat", base) for base in sorted(wechat.iterdir()) if WECHAT_PROFILE.fullmatch(base.name))
    for app, base in groups:
        yield Candidate(app, base / "Cache", CACHE_CONTENTS)
        yield Candidate(app, base / "Code Cache", CODE_CACHE_CONTENTS)
    yield Candidate("vscode", home / "Library/Application Support/Code/CachedExtensionVSIXs")
    yield Candidate("npm", home / ".npm/_cacache", NPM_CONTENTS)


def run(*args):
    return subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", timeout=45, check=False)


def disk_available():
    result = run("/bin/df", "-k", "/System/Volumes/Data")
    if result.returncode:
        return None
    return int(result.stdout.splitlines()[-1].split()[3]) * 1024


def inspect(candidate, home, apply):
    path = candidate.path
    row = {"app": candidate.app, "path": str(path)}
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or not path.is_relative_to(home) or path.resolve() != path:
        return dict(row, status="skipped", reason="path_is_not_a_plain_directory")
    if candidate.content_names is not None and any(item.name not in candidate.content_names for item in path.iterdir()):
        return dict(row, status="skipped", reason="unexpected_cache_layout")
    measurement = run("/usr/bin/du", "-xsk", str(path))
    if measurement.returncode or measurement.stderr or not measurement.stdout:
        return dict(row, status="skipped", reason="measurement_failed")
    row["allocated_bytes"] = int(measurement.stdout.split()[0]) * 1024
    if row["allocated_bytes"] == 0:
        return None
    column = "args=" if candidate.app == "npm" else "comm="
    processes = run("/bin/ps", "-axo", column)
    if processes.returncode or not processes.stdout:
        return dict(row, status="skipped", reason="process_check_failed")
    if APP_PROCESSES[candidate.app].search(processes.stdout):
        return dict(row, status="deferred", reason="app_or_install_task_running")
    opened = run("/usr/sbin/lsof", "-nP", "-Fn", "+D", str(path))
    if opened.stdout:
        return dict(row, status="deferred", reason="open_files")
    if opened.returncode != 1 or opened.stderr:
        return dict(row, status="skipped", reason="open_file_check_failed")
    if not apply:
        return dict(row, status="candidate")
    before_move = path.lstat()
    if (before_move.st_dev, before_move.st_ino, before_move.st_mtime_ns) != (info.st_dev, info.st_ino, info.st_mtime_ns) or path.resolve() != path:
        return dict(row, status="skipped", reason="path_changed")
    result = run("/usr/bin/trash", "-v", str(path))
    if result.returncode or path.exists():
        return dict(row, status="failed", reason="move_failed")
    for item in (home / ".Trash").iterdir():
        try:
            moved = item.lstat()
        except FileNotFoundError:
            continue
        if (moved.st_dev, moved.st_ino) == (info.st_dev, info.st_ino):
            return dict(row, status="moved", trash_path=str(item))
    return dict(row, status="failed", reason="trash_destination_unverified")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Move eligible caches to the Trash with existing user authorization")
    parser.add_argument("--app", action="append", choices=sorted(APP_PROCESSES), help="Limit to named apps")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("This tool supports macOS only")
    home = Path.home().resolve()
    before = disk_available()
    rows = []
    for item in candidates(home):
        if args.app and item.app not in args.app:
            continue
        try:
            result = inspect(item, home, args.apply)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result = {"app": item.app, "path": str(item.path), "status": "failed", "reason": type(error).__name__}
        if result is not None:
            rows.append(result)
    print(json.dumps({
        "mode": "apply" if args.apply else "dry-run",
        "available_before_bytes": before,
        "available_after_bytes": disk_available(),
        "moved_allocated_bytes": sum(row["allocated_bytes"] for row in rows if row["status"] == "moved"),
        "items": rows,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
