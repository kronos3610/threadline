"""Review coverage counts only reviews whose code and reach are unchanged."""

import contextlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from threadline.changes import review_changes
from threadline.cli import main
from threadline.coverage import EXIT_UNDER_THRESHOLD, review_plan, review_state, set_review
from threadline.server import make_server
from threadline.service import SnapshotStore, ThreadlineError

SOURCE = (
    "def helper(value):\n"
    "    return value\n\n"
    "def entry(value):\n"
    "    if value:\n"
    "        return helper(value)\n"
    "    return 0\n"
)


class ReviewCoverageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "app.py").write_text(SOURCE, encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def run_cli(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main(["coverage", str(self.root), "--reviewer", "tester", *arguments])
        return status, output.getvalue(), errors.getvalue()

    def coverage(self, *arguments):
        status, output, _ = self.run_cli("--format", "json", *arguments)
        return status, json.loads(output)["result"]

    def statuses(self, result):
        return {row["symbol"]: row["status"] for row in result["items"]}

    def test_unreviewed_project_fails_a_threshold_and_passes_without_one(self):
        status, result = self.coverage()
        self.assertEqual((status, result["percent"], result["lines"], result["methods"]), (0, 0.0, 6, 2))
        status, output, _ = self.run_cli("--fail-under", "50")
        self.assertEqual(status, EXIT_UNDER_THRESHOLD)
        self.assertIn("FAILED: 0.0% is under the required 50%", output)
        self.assertFalse((self.root / ".threadline").exists())

    def test_mark_records_a_review_and_counts_its_lines(self):
        status, result = self.coverage("--mark", "app:entry", "--fail-under", "60")
        self.assertEqual(status, 0)
        self.assertEqual((result["reviewedLines"], result["lines"], result["passed"]), (4, 6, True))
        ledger = json.loads((self.root / ".threadline/reviews.json").read_text(encoding="utf-8"))
        entry = ledger["reviews"]["app:entry:function"]
        self.assertEqual(entry["reviewer"], "tester")
        self.assertEqual(self.coverage("--fail-under", "70")[0], EXIT_UNDER_THRESHOLD)

    def test_threshold_uses_the_exact_figure_not_the_rounded_one(self):
        (self.root / "app.py").write_text(
            "def a():\n" + "    pass\n" * 4997 + "def b():\n    pass\n",
            encoding="utf-8",
        )
        status, output, _ = self.run_cli("--mark", "app:a", "--fail-under", "100")
        self.assertEqual(status, EXIT_UNDER_THRESHOLD)
        self.assertIn("FAILED: 99.9% is under", output)

    def test_code_edit_makes_a_review_stale_but_a_move_does_not(self):
        self.coverage("--mark", "app:helper", "--mark", "app:entry")
        (self.root / "app.py").write_text("# moved down\n\n" + SOURCE, encoding="utf-8")
        self.assertEqual(self.coverage()[1]["percent"], 100.0)
        (self.root / "app.py").write_text(SOURCE.replace("return 0", "return 1"), encoding="utf-8")
        status, result = self.coverage()
        self.assertEqual(self.statuses(result), {"app:helper": "reviewed", "app:entry": "stale"})
        self.assertEqual(result["items"][1]["reason"], "its code changed")
        self.assertEqual(result["reviewedLines"], 2)

    def test_effect_added_in_a_callee_makes_the_callers_review_stale(self):
        self.coverage("--mark", "app:entry")
        (self.root / "app.py").write_text(
            SOURCE.replace("    return value\n", "    open('log.txt', 'w').write(value)\n    return value\n"),
            encoding="utf-8",
        )
        row = next(row for row in self.coverage()[1]["items"] if row["symbol"] == "app:entry")
        self.assertEqual((row["status"], row["reason"]), ("stale", "what it calls or affects changed"))

    def test_unmark_removes_a_review_and_reports_a_missing_one(self):
        self.coverage("--mark", "app:helper")
        self.assertEqual(self.coverage("--unmark", "app:helper")[1]["reviewedMethods"], 0)
        status, _, errors = self.run_cli("--unmark", "app:helper")
        self.assertEqual(status, 2)
        self.assertIn("no review is recorded", errors)

    def test_failed_mark_writes_nothing_and_reports_in_plain_text(self):
        status, output, errors = self.run_cli("--mark", "app:helper", "--mark", "app:missing")
        self.assertEqual((status, output), (2, ""))
        self.assertIn("threadline: error: symbol must identify exactly one definition", errors)
        self.assertFalse((self.root / ".threadline").exists())

    def test_deleted_function_is_reported_as_an_orphaned_review(self):
        self.coverage("--mark", "app:helper")
        (self.root / "app.py").write_text("def entry(value):\n    return 0\n", encoding="utf-8")
        self.assertEqual(self.coverage()[1]["orphanedReviews"], ["app:helper:function"])

    def test_symlinked_ledger_folder_is_refused(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (self.root / ".threadline").symlink_to(outside.name, target_is_directory=True)
        status, _, errors = self.run_cli("--mark", "app:helper")
        self.assertEqual(status, 2)
        self.assertIn("must not be a symbolic link", errors)
        self.assertEqual(list(Path(outside.name).iterdir()), [])

    def test_malformed_ledger_is_rejected(self):
        (self.root / ".threadline").mkdir()
        (self.root / ".threadline/reviews.json").write_text('{"format": "other"}', encoding="utf-8")
        status, _, errors = self.run_cli()
        self.assertEqual(status, 2)
        self.assertIn("review ledger format is unsupported", errors)

    def test_threshold_outside_zero_to_one_hundred_is_rejected(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
            main(["coverage", str(self.root), "--fail-under", "101"])
        self.assertEqual(raised.exception.code, 2)

    def test_base_counts_only_functions_changed_since_that_revision(self):
        def git(*arguments):
            subprocess.run(
                ["git", "-c", "user.name=tester", "-c", "user.email=tester@example.invalid", *arguments],
                cwd=self.root,
                check=True,
                capture_output=True,
            )

        git("init", "-q")
        git("add", "app.py")
        git("commit", "-q", "-m", "initial")
        status, result = self.coverage("--base", "HEAD", "--fail-under", "100")
        self.assertEqual((status, result["methods"], result["percent"]), (0, 0, 100.0))
        (self.root / "app.py").write_text(SOURCE.replace("return 0", "return 1"), encoding="utf-8")
        status, result = self.coverage("--base", "HEAD", "--fail-under", "100")
        self.assertEqual(status, EXIT_UNDER_THRESHOLD)
        self.assertEqual(self.statuses(result), {"app:entry": "unreviewed"})
        status, result = self.coverage("--base", "HEAD", "--fail-under", "100", "--mark", "app:entry")
        self.assertEqual((status, result["percent"]), (0, 100.0))


class ReviewPageTests(unittest.TestCase):
    """The review page records a review through the server with the session token."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "app.py").write_text(SOURCE, encoding="utf-8")
        self.server = make_server(self.root, port=0)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.token = self.get("/api/session")["token"]
        scopes = self.server.threadline_store.current["scopes"].values()
        self.ids = {scope["qualified"]: scope["id"] for scope in scopes}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()
        self.temporary.cleanup()

    def get(self, path, **params):
        with urlopen(self.url + path + "?" + urlencode(params)) as response:
            return json.load(response)

    def post(self, headers=None, **params):
        request = Request(
            self.url + "/api/review?" + urlencode(params),
            method="POST",
            headers={"X-Threadline-Token": self.token} if headers is None else headers,
        )
        with urlopen(request) as response:
            return json.load(response)

    def test_mark_and_undo_update_the_record_the_command_reads(self):
        entry = self.ids["entry"]
        before = self.get("/api/review", symbol=entry)
        self.assertEqual((before["status"], before["coverage"]["displayPercent"]), ("unreviewed", 0.0))
        marked = self.post(symbol=entry, action="mark")
        self.assertEqual(marked["status"], "reviewed")
        self.assertTrue(marked["reviewer"])
        self.assertEqual(marked["coverage"]["reviewedLines"], 4)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = main(["coverage", str(self.root), "--fail-under", "60"])
        self.assertEqual(status, 0)
        self.assertEqual(self.post(symbol=entry, action="unmark")["status"], "unreviewed")

    def test_record_made_on_the_page_goes_stale_when_the_source_is_refreshed(self):
        self.post(symbol=self.ids["entry"], action="mark")
        (self.root / "app.py").write_text(SOURCE.replace("return 0", "return 1"), encoding="utf-8")
        with urlopen(
            Request(self.url + "/api/reindex", method="POST", headers={"X-Threadline-Token": self.token})
        ) as response:
            json.load(response)
        entry = next(
            scope["id"]
            for scope in self.server.threadline_store.current["scopes"].values()
            if scope["qualified"] == "entry"
        )
        record = self.get("/api/review", symbol=entry)
        self.assertEqual((record["status"], record["reason"]), ("stale", "its code changed"))

    def test_modules_are_not_offered_for_marking(self):
        self.assertFalse(self.get("/api/review", symbol=self.ids["<module>"])["countable"])
        with self.assertRaises(HTTPError) as error:
            self.post(symbol=self.ids["<module>"], action="mark")
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

    def test_writes_need_the_token_same_origin_and_a_known_action(self):
        entry = self.ids["entry"]
        attempts = (
            ({}, {"symbol": entry, "action": "mark"}, 403),
            ({"X-Threadline-Token": "wrong"}, {"symbol": entry, "action": "mark"}, 403),
            (
                {"X-Threadline-Token": self.token, "Origin": "https://unrelated.example"},
                {"symbol": entry, "action": "mark"},
                403,
            ),
            (None, {"symbol": entry, "action": "approve"}, 400),
            (None, {"symbol": "missing", "action": "mark"}, 400),
        )
        for headers, params, code in attempts:
            with self.assertRaises(HTTPError) as error:
                self.post(headers, **params)
            self.assertEqual(error.exception.code, code)
            error.exception.close()
        self.assertFalse((self.root / ".threadline").exists())


PLAN_SOURCE = {
    "routes.py": (
        "from fastapi import APIRouter\nfrom audit import record\nrouter = APIRouter()\n"
        "@router.get('/health')\ndef health():\n    return {}\n"
        "@router.post('/orders')\ndef create(order):\n    record(order)\n    return tidy(order)\n"
        "def tidy(order):\n    return order\n"
    ),
    "audit.py": (
        "import json\ndef record(event):\n    with open('audit.log', 'a') as stream:\n        json.dump(event, stream)\n"
        "def unused():\n    return 0\n"
    ),
}


class ReviewPlanTests(unittest.TestCase):
    """The plan orders reading by entry point, with functions that write first."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        for name, text in PLAN_SOURCE.items():
            (self.root / name).write_text(text, encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def store(self, base=None):
        store = SnapshotStore(self.root)
        store.refresh()
        if base:
            store.current["changes"] = review_changes(self.root, base, None, store)
        return store

    def ids(self, store):
        return {scope["qualified"]: scope["id"] for scope in store.current["scopes"].values()}

    def test_entries_show_reach_and_writes_and_the_riskiest_comes_first(self):
        store = self.store()
        plan = review_plan(store)
        self.assertEqual(plan["totals"], {"methods": 5, "reviewedMethods": 0, "writes": 1, "reviewedWrites": 0})
        self.assertEqual(
            [(row["label"], row["methods"], row["writes"]) for row in plan["entries"]],
            [
                ("POST /orders", 3, 1),
                ("GET /health", 1, 0),
                ("Not reached from an entry point", 1, 0),
            ],
        )
        detail = review_plan(store, entry=self.ids(store)["create"])
        self.assertEqual(
            [(row["symbol"], row["writes"]) for row in detail["methods"]],
            [
                ("audit:record", ["file write"]),
                ("routes:create", []),
                ("routes:tidy", []),
            ],
        )

    def test_next_unreviewed_follows_the_plan_and_reviewed_methods_sink(self):
        store = self.store()
        ids = self.ids(store)
        queue = review_state(store, None)["queue"]
        self.assertEqual((queue["left"], queue["total"], queue["next"]["name"]), (5, 5, "audit:record"))
        self.assertEqual(queue["next"]["writes"], ["file write"])
        state = set_review(store, ids["record"], None, "mark")
        self.assertEqual(
            (state["writes"], state["queue"]["left"], state["queue"]["next"]["name"]),
            (["file write"], 4, "routes:create"),
        )
        detail = review_plan(store, entry=ids["create"])
        self.assertEqual(detail["methods"][-1]["symbol"], "audit:record")
        self.assertEqual(detail["totals"]["reviewedWrites"], 1)

    def test_without_routes_the_plan_starts_from_functions_nothing_calls(self):
        (self.root / "routes.py").write_text(
            "from audit import record\ndef job(event):\n    record(event)\n", encoding="utf-8"
        )
        plan = review_plan(self.store())
        self.assertEqual(
            [row["label"] for row in plan["entries"]], ["job (nothing calls it)", "Not reached from an entry point"]
        )

    def test_change_review_plans_only_changed_methods_and_lists_changed_lines(self):
        def git(*arguments):
            subprocess.run(
                ["git", "-c", "user.name=tester", "-c", "user.email=tester@example.invalid", *arguments],
                cwd=self.root,
                check=True,
                capture_output=True,
            )

        git("init", "-q")
        git("add", ".")
        git("commit", "-q", "-m", "initial")
        (self.root / "routes.py").write_text(
            PLAN_SOURCE["routes.py"].replace("    return order\n", "    order = dict(order)\n    return order\n"),
            encoding="utf-8",
        )
        (self.root / "new.py").write_text("def added():\n    return 1\n", encoding="utf-8")
        store = self.store("HEAD")
        plan = review_plan(store)
        self.assertEqual((plan["scope"], plan["base"], plan["totals"]["methods"]), ("changed", "HEAD", 2))
        self.assertEqual([row["label"] for row in plan["entries"]], ["POST /orders", "Not reached from an entry point"])
        self.assertEqual(review_plan(store, scope="all")["totals"]["methods"], 6)
        self.assertEqual(store.summary()["changes"]["changedLines"], {"routes.py": [[12, 12]], "new.py": [[1, 2]]})
        self.assertTrue(review_state(store, None)["queue"]["changed"])
        with self.assertRaisesRegex(ThreadlineError, "scope must be"):
            review_plan(self.store(), scope="changed")

    def test_only_writes_gates_on_the_functions_that_write(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = main(
                [
                    "coverage",
                    str(self.root),
                    "--only",
                    "writes",
                    "--fail-under",
                    "100",
                    "--mark",
                    "audit:record",
                    "--reviewer",
                    "tester",
                ]
            )
        self.assertEqual(status, 0)
        self.assertIn("1 of 1 functions and methods that write", output.getvalue())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["coverage", str(self.root)])
        self.assertIn("Writes (database, network, files, processes): 1 of 1", output.getvalue())


if __name__ == "__main__":
    unittest.main()
