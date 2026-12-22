from contextlib import closing, redirect_stdout
import http.client
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import clean_macos_caches as caches
from build_report import folder_locations, render_report
import server


class CleanupAndShortcutTests(unittest.TestCase):
    def test_folder_shortcut_points_to_the_parent_of_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "带空格 folder"
            folder.mkdir()
            file = folder / "cache.bin"
            file.touch()
            missing = folder / "missing"
            locations = folder_locations({
                "object_decisions": [
                    {"path": str(folder), "member_paths": None},
                    {"path": str(file)},
                    {"path": str(missing)},
                    {"path": "relative"},
                ],
            })
            self.assertEqual(locations[str(folder)]["path"], str(folder))
            self.assertEqual(locations[str(file)]["path"], str(folder))
            self.assertNotIn(str(missing), locations)
            self.assertNotIn("relative", locations)

    def test_report_data_cannot_end_script_or_replace_a_placeholder(self):
        template = "<script>const a=__REPORT_DATA__, b=__DELETE_CONFIG__, c=__FINDER_CONFIG__;</script>"
        text = "<" + "/script> __FINDER_CONFIG__"
        expected = json.dumps({"path": text}, ensure_ascii=False).replace("<", "\\u003c")
        html = render_report(template, {"path": text}, finder={"endpoint": "http://127.0.0.1/"})
        self.assertIn(expected, html)
        self.assertIn('"endpoint": "http://127.0.0.1/"', html)
        self.assertEqual(html.count("</script>"), 1)

    def test_finder_post_rejects_unauthorized_paths_and_makes_no_write_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "cache"
            target.mkdir()
            with patch.multiple(server, HOME=str(root), OPEN_ONLY=True, OPEN_ALLOW={str(target)}):
                with patch.object(server, "open_in_file_manager") as reveal:
                    with server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as httpd:
                        worker = Thread(target=httpd.serve_forever, daemon=True)
                        worker.start()
                        try:
                            with closing(http.client.HTTPConnection("127.0.0.1", httpd.server_port)) as browser:
                                def post(route, fields, encoding="application/x-www-form-urlencoded"):
                                    body = urlencode(fields) if encoding.startswith("application/x-www-form") else json.dumps(fields)
                                    browser.request("POST", route, body, {"Content-Type": encoding})
                                    response = browser.getresponse()
                                    response.read()
                                    return response.status

                                self.assertEqual(post("/reveal", {"path": str(target), "token": "wrong"}), 403)
                                self.assertEqual(post("/reveal", {"path": str(root), "token": server.TOKEN}), 403)
                                self.assertEqual(post("/action", {
                                    "mode": "trash", "paths": [str(target)], "token": server.TOKEN,
                                }, "application/json"), 403)
                                reveal.assert_not_called()
                                self.assertEqual(post("/reveal", {"path": str(target), "token": server.TOKEN}), 204)
                                reveal.assert_called_once_with(str(target))
                                self.assertTrue(target.is_dir())
                        finally:
                            httpd.shutdown()
                            worker.join()

    def test_cache_execution_checks_scope_and_verifies_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cache = root / "Cache"
            cache.mkdir()
            (cache / "Cache_Data").mkdir()
            trash = root / ".Trash"
            trash.mkdir()
            item = caches.Candidate("wework", cache, caches.CACHE_CONTENTS)

            def command(*args):
                program = Path(args[0]).name
                if program == "du":
                    return CompletedProcess(args, 0, "4 path", "")
                if program == "ps":
                    return CompletedProcess(args, 0, "/bin/sh", "")
                if program == "lsof":
                    return CompletedProcess(args, 1, "", "")
                if program == "trash":
                    cache.rename(trash / cache.name)
                    return CompletedProcess(args, 0, "", "")
                raise AssertionError(args)

            with patch.object(caches, "run", side_effect=command):
                self.assertEqual(caches.inspect(item, root, False)["status"], "candidate")
                extra = cache / "IndexedDB"
                extra.mkdir()
                self.assertEqual(caches.inspect(item, root, True)["reason"], "unexpected_cache_layout")
                extra.rmdir()
                self.assertTrue(cache.exists())
                result = caches.inspect(item, root, True)
                self.assertEqual(result["status"], "moved")
                self.assertEqual(Path(result["trash_path"]), trash / cache.name)
                self.assertFalse(cache.exists())

    def test_app_filter_does_not_discover_other_apps(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with patch.object(caches, "named_directories", side_effect=PermissionError) as discover:
                rows = list(caches.candidates(home, ("codex",)))
                self.assertEqual(len(rows), 6)
                self.assertTrue(all(row.app == "codex" for row in rows))
                discover.assert_not_called()

    def test_discovery_failure_does_not_abort_other_selected_apps(self):
        with tempfile.TemporaryDirectory() as tmp, StringIO() as stdout:
            home = Path(tmp).resolve()
            with patch.object(caches, "named_directories", side_effect=PermissionError), \
                    patch.object(caches, "disk_available", return_value=0), \
                    patch.object(Path, "home", return_value=home), \
                    patch.object(caches.sys, "platform", "darwin"), \
                    patch.object(caches.sys, "argv", ["clean", "--app", "wechat", "--app", "codex"]), \
                    patch.object(caches, "inspect", return_value=None) as inspect, redirect_stdout(stdout):
                caches.main()
            self.assertEqual(inspect.call_count, 6)
            self.assertTrue(all(call.args[0].app == "codex" for call in inspect.call_args_list))
            self.assertEqual(json.loads(stdout.getvalue())["items"][0]["reason"], "discovery_failed")

    def test_trash_lookup_falls_back_to_the_reported_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            source = home / "Code Cache"
            trash = home / ".Trash"
            trash.mkdir()
            destination = trash / "Code Cache 2"
            destination.mkdir()
            info = destination.lstat()
            output = f'# Moved "{source}" to "{destination}"\n'
            with patch.object(Path, "iterdir", side_effect=PermissionError) as listing:
                row = caches.verify_trash_move({}, source, trash, info, output)
            listing.assert_not_called()
            self.assertEqual(row["status"], "moved")
            self.assertEqual(row["trash_path"], str(destination))

    def test_successful_move_with_unreadable_trash_remains_in_apply_report(self):
        with tempfile.TemporaryDirectory() as tmp, StringIO() as stdout:
            home = Path(tmp).resolve()
            source = home / "Library/Caches/Codex/Default/Cache"
            source.mkdir(parents=True)
            trash = home / ".Trash"
            trash.mkdir()
            destination = trash / "Cache"
            actual_lstat, actual_iterdir = Path.lstat, Path.iterdir

            def lstat(path, *args, **kwargs):
                if path == destination:
                    raise PermissionError
                return actual_lstat(path, *args, **kwargs)

            def iterdir(path):
                if path == trash:
                    raise PermissionError
                return actual_iterdir(path)

            def command(*args):
                program = Path(args[0]).name
                if program == "du":
                    return CompletedProcess(args, 0, "4 path", "")
                if program == "ps":
                    return CompletedProcess(args, 0, "/bin/sh", "")
                if program == "lsof":
                    return CompletedProcess(args, 1, "", "")
                if program == "trash":
                    source.rename(destination)
                    return CompletedProcess(args, 0, f'# Moved "{source}" to "{destination}"\n', "")
                raise AssertionError(args)

            with patch.object(caches, "run", side_effect=command), \
                    patch.object(caches, "disk_available", return_value=0), \
                    patch.object(Path, "home", return_value=home), \
                    patch.object(Path, "lstat", lstat), patch.object(Path, "iterdir", iterdir), \
                    patch.object(caches.sys, "platform", "darwin"), \
                    patch.object(caches.sys, "argv", ["clean", "--app", "codex", "--apply"]), redirect_stdout(stdout):
                caches.main()
            report = json.loads(stdout.getvalue())
            self.assertFalse(source.exists())
            self.assertTrue(destination.exists())
            self.assertEqual(report["items"][0]["status"], "moved_unverified")
            self.assertEqual(report["items"][0]["reason"], "trash_destination_unreadable")
            self.assertEqual(report["items"][0]["reported_trash_path"], str(destination))
            self.assertEqual(report["moved_allocated_bytes"], 0)
            self.assertEqual(report["moved_unverified_allocated_bytes"], 4096)

    def test_dingtalk_and_lark_discover_only_rebuildable_subdirectories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            support = Path("Data/Library/Application Support")
            dingtalk = root / "Library/Containers/5ZSL2CJU2T.com.dingtalk.mac" / support / "DingTalkMac"
            lark = root / "Library/Containers/com.bytedance.macos.feishu" / support / "LarkShell"
            font_cache = dingtalk / "iconfonts/dingicon/0.1.104"
            code_cache = lark / "CodeCache/14.7.173.25"
            gpu_cache = lark / "aha/users/global/profile_global/GPUCache"
            chat_resources = dingtalk / "user_v3/resource_cache"
            sdk_storage = lark / "sdk_storage"
            for directory in (font_cache, code_cache, gpu_cache, chat_resources, sdk_storage):
                directory.mkdir(parents=True)

            candidates = {item.path: item for item in caches.candidates(root)}
            self.assertEqual(candidates[font_cache].app, "dingtalk")
            self.assertEqual(candidates[code_cache].app, "lark")
            self.assertEqual(candidates[gpu_cache].app, "lark")
            self.assertNotIn(chat_resources, candidates)
            self.assertNotIn(sdk_storage, candidates)
            (code_cache / "IndexedDB").mkdir()
            with patch.object(caches, "run") as run:
                result = caches.inspect(candidates[code_cache], root, True)
                self.assertEqual(result["reason"], "unexpected_cache_layout")
                run.assert_not_called()

    def test_dingtalk_and_lark_processes_defer_execution(self):
        for app, process in (
            ("dingtalk", "/Applications/DingTalk.app/Contents/MacOS/DingTalk"),
            ("lark", "/Applications/Lark.app/Contents/MacOS/Lark"),
        ):
            with self.subTest(app=app), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                path = root / "cache"
                path.mkdir()
                item = caches.Candidate(app, path)
                responses = [CompletedProcess([], 0, "4 path", ""), CompletedProcess([], 0, process, "")]
                with patch.object(caches, "run", side_effect=responses):
                    self.assertEqual(caches.inspect(item, root, True)["status"], "deferred")
                    self.assertTrue(path.is_dir())

    def test_running_application_defers_cache_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / "Code Cache"
            path.mkdir()
            responses = [
                CompletedProcess([], 0, "4 path", ""),
                CompletedProcess([], 0, "/Applications/WeChat.app/Contents/MacOS/WeChat", ""),
            ]
            with patch.object(caches, "run", side_effect=responses) as run:
                item = caches.Candidate("wechat", path, caches.CODE_CACHE_CONTENTS)
                self.assertEqual(caches.inspect(item, root, True)["status"], "deferred")
                self.assertEqual(run.call_count, 2)
                self.assertTrue(path.is_dir())


if __name__ == "__main__":
    unittest.main()
