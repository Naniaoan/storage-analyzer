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
DINGTALK_ICON_FILE = re.compile(r"(?:dingicon\.ttf|\.DS_Store)")
VERSION_DIRECTORY = re.compile(r"\d+(?:\.\d+){1,3}")
LARK_USER = re.compile(r"(?:[a-f0-9]{32}|global)")
LARK_CODE_FILE = re.compile(r"(?:\d+|\.DS_Store)")
GPU_CACHE_FILE = re.compile(r"(?:data_\d+|f_[a-f0-9]+|index|\.DS_Store)")
WECHAT_PROFILE = re.compile(r"(?:multitab|webview|web_shell|game)(?:_[a-f0-9]{32})?")
APP_PROCESSES = {
    "codex": re.compile(r"/(?:ChatGPT|Codex)(?: \([^/]+\))?\.app/|/CodexCLI\.app/"),
    "wechat": re.compile(r"/(?:WeChat|微信|WeChatAppEx|WeChatHelper)\.app/"),
    "wework": re.compile(r"/(?:企业微信|WeWork|WeCom)\.app/"),
    "dingtalk": re.compile(r"/(?:DingTalk(?:Mac)?|钉钉)\.app/", re.IGNORECASE),
    "lark": re.compile(r"/(?:Lark|Feishu|飞书)\.app/", re.IGNORECASE),
    "vscode": re.compile(r"/Visual Studio Code(?: - Insiders)?\.app/"),
    "npm": re.compile(r"(?mi)^\s*(?:\S*/)?(?:npm|npx)(?:\s|$)|(?:^|[ /])(?:npm|npx)-cli\.js\b"),
}


@dataclass(frozen=True)
class Candidate:
    app: str
    path: Path
    content_names: frozenset[str] | None = None
    content_pattern: re.Pattern[str] | None = None


def named_directories(root, pattern):
    if root.is_dir() and root.resolve() == root:
        for path in sorted(root.iterdir()):
            if pattern.fullmatch(path.name):
                yield path


def browser_cache_candidates(app, bases):
    for base in bases:
        yield Candidate(app, base / "Cache", CACHE_CONTENTS)
        yield Candidate(app, base / "Code Cache", CODE_CACHE_CONTENTS)


def app_candidates(home, app):
    if app == "codex":
        cache = home / "Library/Caches/Codex/Default"
        bases = (cache, cache / "Partitions/codex-browser-app", cache / "Partitions/codex-mcp-app-sandbox%3Ashared")
        yield from browser_cache_candidates(app, bases)
    elif app == "wework":
        base = home / "Library/Containers/com.tencent.WeWorkMac/Data/Documents/cefcache/Default"
        yield from browser_cache_candidates(app, (base,))
    elif app == "wechat":
        root = home / "Library/Containers/com.tencent.xinWeChat/Data/Library/Caches/profiles"
        yield from browser_cache_candidates(app, named_directories(root, WECHAT_PROFILE))
    elif app == "dingtalk":
        root = home / "Library/Containers/5ZSL2CJU2T.com.dingtalk.mac/Data/Library/Application Support/DingTalkMac"
        for folder in named_directories(root / "iconfonts/dingicon", VERSION_DIRECTORY):
            yield Candidate(app, folder, content_pattern=DINGTALK_ICON_FILE)
    elif app == "lark":
        root = home / "Library/Containers/com.bytedance.macos.feishu/Data/Library/Application Support/LarkShell"
        for folder in named_directories(root / "CodeCache", VERSION_DIRECTORY):
            yield Candidate(app, folder, content_pattern=LARK_CODE_FILE)
        for name in ("GraphiteDawnCache", "GrShaderCache", "ShaderCache"):
            yield Candidate(app, root / name, content_pattern=GPU_CACHE_FILE)
        for user in named_directories(root / "aha/users", LARK_USER):
            for profile in ("profile_explorer", "profile_main", "profile_global"):
                yield Candidate(app, user / profile / "GPUCache", content_pattern=GPU_CACHE_FILE)
    elif app == "vscode":
        yield Candidate(app, home / "Library/Application Support/Code/CachedExtensionVSIXs")
    elif app == "npm":
        yield Candidate(app, home / ".npm/_cacache", NPM_CONTENTS)


def candidates(home, apps=None):
    for app in APP_PROCESSES if apps is None else apps:
        yield from app_candidates(home, app)


def run(*args):
    return subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", timeout=45, check=False)


def disk_available():
    result = run("/bin/df", "-k", "/System/Volumes/Data")
    if result.returncode:
        return None
    return int(result.stdout.splitlines()[-1].split()[3]) * 1024


def verify_trash_move(row, path, trash, info, stdout):
    prefix = f'# Moved "{path}" to "'
    reported = None
    for line in stdout.splitlines():
        if line.startswith(prefix) and line.endswith('"'):
            destination = Path(line[len(prefix):-1])
            if destination.parent == trash:
                reported = destination
            break

    def matches(item):
        try:
            moved = item.lstat()
        except FileNotFoundError:
            return False
        return (moved.st_dev, moved.st_ino) == (info.st_dev, info.st_ino)

    if reported is not None:
        row["reported_trash_path"] = str(reported)
        try:
            if matches(reported):
                return dict(row, status="moved", trash_path=str(reported))
        except OSError:
            pass
    try:
        for item in trash.iterdir():
            if matches(item):
                return dict(row, status="moved", trash_path=str(item))
    except OSError as error:
        return dict(row, status="moved_unverified", reason="trash_destination_unreadable",
                    verification_error=type(error).__name__)
    return dict(row, status="moved_unverified", reason="trash_destination_unverified")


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
    if candidate.content_pattern is not None:
        if any(not item.is_file() or item.is_symlink() or not candidate.content_pattern.fullmatch(item.name)
               for item in path.iterdir()):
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
    return verify_trash_move(row, path, home / ".Trash", info, result.stdout)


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
    for app in dict.fromkeys(args.app or APP_PROCESSES):
        try:
            for item in candidates(home, (app,)):
                try:
                    result = inspect(item, home, args.apply)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    result = {"app": app, "path": str(item.path), "status": "failed", "reason": type(error).__name__}
                if result is not None:
                    rows.append(result)
        except OSError as error:
            rows.append({"app": app, "status": "skipped", "reason": "discovery_failed",
                         "path": error.filename, "discovery_error": type(error).__name__})
    print(json.dumps({
        "mode": "apply" if args.apply else "dry-run",
        "available_before_bytes": before,
        "available_after_bytes": disk_available(),
        "moved_allocated_bytes": sum(row["allocated_bytes"] for row in rows if row["status"] == "moved"),
        "moved_unverified_allocated_bytes": sum(row["allocated_bytes"] for row in rows if row["status"] == "moved_unverified"),
        "items": rows,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
