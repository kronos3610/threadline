"""The Git hook holds a commit or push until changed methods are marked as reviewed."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from threadline import hook
from threadline.cli import main
from threadline.coverage import EXIT_UNDER_THRESHOLD

SOURCE = "def helper(value):\n    return value\n\ndef entry(value):\n    return helper(value)\n"
ROOT = Path(__file__).resolve().parent


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "work"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "tester")
        self.git("config", "user.email", "tester@example.invalid")
        (self.root / "app.py").write_text(SOURCE, encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-q", "-m", "initial")

    def tearDown(self):
        self.temporary.cleanup()

    def git(self, *arguments, check=True, cwd=None):
        # CI marks the run as unattended, so an installed hook never opens a browser here.
        environment = {**os.environ, "CI": "1", "PYTHONPATH": str(ROOT)}
        return subprocess.run(["git", *arguments], cwd=cwd or self.root, check=check,
                              capture_output=True, text=True, env=environment)

    def cli(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main(list(arguments))
        return status, output.getvalue(), errors.getvalue()

    def run_hook(self, on, pushed="", **options):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            status = hook.run(str(self.root), on, 100.0, None, pushed, **options)
        return status, errors.getvalue()

    def edit(self):
        (self.root / "app.py").write_text(SOURCE.replace("return value\n", "return value or 0\n", 1), encoding="utf-8")

    def test_install_writes_an_executable_hook_and_uninstall_removes_only_its_own(self):
        status, output, _ = self.cli("hook", "install", str(self.root))
        target = self.root / ".git/hooks/pre-push"
        self.assertEqual(status, 0)
        self.assertIn(str(target), output)
        self.assertTrue(os.access(target, os.X_OK))
        self.assertIn("hook run --on push --fail-under 100", target.read_text(encoding="utf-8"))
        self.assertEqual(self.cli("hook", "install", str(self.root), "--fail-under", "80")[0], 0)
        self.assertIn("--fail-under 80", target.read_text(encoding="utf-8"))
        self.assertEqual(self.cli("hook", "uninstall", str(self.root))[0], 0)
        self.assertFalse(target.exists())
        target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        for action in ("install", "uninstall"):
            status, _, errors = self.cli("hook", action, str(self.root))
            self.assertEqual(status, 2)
            self.assertIn("not written by Threadline", errors)
        self.assertEqual(target.read_text(encoding="utf-8"), "#!/bin/sh\nexit 0\n")

    def test_commit_is_held_until_the_changed_method_is_marked_and_carries_the_record(self):
        self.assertEqual(self.cli("hook", "install", str(self.root), "--on", "commit")[0], 0)
        self.edit()
        blocked = self.git("commit", "-q", "-am", "edit", check=False)
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("app:helper", blocked.stderr)
        self.assertNotIn("app:entry", blocked.stderr.split("Not reviewed")[1])
        self.assertEqual(self.cli("coverage", str(self.root), "--mark", "app:helper", "--reviewer", "tester")[0], 0)
        self.git("commit", "-q", "-am", "edit")
        committed = self.git("show", "--name-only", "--format=", "HEAD").stdout.split()
        self.assertEqual(sorted(committed), [".threadline/reviews.json", "app.py"])

    def test_commit_that_changes_no_method_passes(self):
        (self.root / "notes.txt").write_text("notes\n", encoding="utf-8")
        self.assertEqual(self.run_hook("commit")[0], 0)

    def test_unattended_run_lists_what_is_unreviewed_and_fails(self):
        self.edit()
        status, errors = self.run_hook("commit", ask=False)
        self.assertEqual(status, EXIT_UNDER_THRESHOLD)
        self.assertIn("threadline coverage . --mark NAME", errors)

    def test_attended_run_opens_the_review_and_continues_once_marked(self):
        self.edit()
        opened = []

        def reviewer(url):
            # Stands in for the person: mark the method the page opened on, through the page's own request.
            opened.append(url)
            parts = urlsplit(url)
            origin = f"{parts.scheme}://{parts.netloc}"
            def press():
                with urlopen(origin + "/api/session") as response:
                    token = json.load(response)["token"]
                from urllib.parse import unquote
                query = urlencode({"symbol": unquote(parts.fragment), "action": "mark"})
                with urlopen(Request(origin + "/api/review?" + query, method="POST",
                                     headers={"X-Threadline-Token": token})) as response:
                    self.assertEqual(json.load(response)["queue"]["left"], 0)
            threading.Thread(target=press).start()

        status, errors = self.run_hook("commit", ask=True, open_browser=reviewer, poll=0.05)
        self.assertEqual(status, 0, errors)
        self.assertEqual(len(opened), 1)
        self.assertIn("1 changed function(s) or method(s) left", errors)
        self.assertIn(".threadline/reviews.json", self.git("diff", "--cached", "--name-only").stdout)

    def test_push_compares_with_the_remote_and_needs_the_record_committed(self):
        remote = Path(self.temporary.name) / "remote.git"
        self.git("init", "-q", "--bare", str(remote), cwd=self.temporary.name)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.assertEqual(self.cli("hook", "install", str(self.root))[0], 0)
        self.edit()
        self.git("commit", "-q", "-am", "edit")
        blocked = self.git("push", "-q", check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("app:helper", blocked.stderr)
        self.cli("coverage", str(self.root), "--mark", "app:helper", "--reviewer", "tester")
        uncommitted = self.git("push", "-q", check=False)
        self.assertNotEqual(uncommitted.returncode, 0)
        self.assertIn("Commit that file, then push again", uncommitted.stderr)
        self.git("add", ".threadline/reviews.json")
        self.git("commit", "-q", "-m", "record review")
        self.git("push", "-q")
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, self.git("rev-parse", "origin/main").stdout)

    def test_push_that_only_deletes_a_branch_is_not_checked(self):
        self.edit()
        zero = "0" * 40
        self.assertEqual(self.run_hook("push", f"(delete) {zero} refs/heads/old {'1' * 40}\n")[0], 0)

    def test_new_repository_without_a_commit_is_not_checked(self):
        empty = Path(self.temporary.name) / "empty"
        empty.mkdir()
        self.git("init", "-q", cwd=empty)
        (empty / "app.py").write_text(SOURCE, encoding="utf-8")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            status = hook.run(str(empty), "commit", 100.0)
        self.assertEqual(status, 0)
        self.assertIn("nothing to compare with yet", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
