from contextlib import closing
import http.client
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
