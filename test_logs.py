import contextlib
import io
import json
import logging
import os
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from threading import Thread
from unittest import mock

from threadline import logs
from threadline.agent_cli import main
from threadline.server import make_server

EXAMPLE = str(Path(__file__).parent / "example")


def run(*argv, env=None):
    """Run the command line; return (exit status, standard output, standard error)."""
    out, err = io.StringIO(), io.StringIO()
    cleared = {name: "" for name in (logs.ENV_LEVEL, logs.ENV_FILE, logs.ENV_FORMAT)}
    with mock.patch.dict(os.environ, {**cleared, **(env or {})}):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                status = main(list(argv))
            except SystemExit as exc:
                status = exc.code
    return status, out.getvalue(), err.getvalue()


class LoggingTests(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger(logs.ROOT)
        saved = (list(logger.handlers), logger.level, logger.propagate)

        def restore():
            for handler in list(logger.handlers):
                if handler not in saved[0]:
                    logger.removeHandler(handler)
                    handler.close()
            logger.handlers[:] = saved[0]
            logger.setLevel(saved[1])
            logger.propagate = saved[2]

        self.addCleanup(restore)

    def test_default_level_leaves_both_streams_as_before(self):
        status, out, err = run("summary", EXAMPLE, "--compact")
        self.assertEqual(status, 0)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out)["operation"], "summary")

    def test_info_goes_to_standard_error_and_keeps_standard_output_json(self):
        status, out, err = run("summary", EXAMPLE, "--compact", "--log-level", "info")
        self.assertEqual(status, 0)
        self.assertIn("threadline: INFO: threadline.service: analyzed", err)
        self.assertEqual(json.loads(out)["operation"], "summary")

    def test_options_are_accepted_before_the_command(self):
        status, _, err = run("--log-level", "info", "summary", EXAMPLE, "--compact")
        self.assertEqual(status, 0)
        self.assertIn("analyzed", err)

    def test_environment_sets_the_level_and_the_option_overrides_it(self):
        _, _, err = run("summary", EXAMPLE, "--compact", env={logs.ENV_LEVEL: "INFO"})
        self.assertIn("analyzed", err)
        _, _, err = run("summary", EXAMPLE, "--compact", "--log-level", "error", env={logs.ENV_LEVEL: "info"})
        self.assertEqual(err, "")

    def test_json_format_is_one_object_per_line(self):
        _, _, err = run("summary", EXAMPLE, "--compact", "--log-level", "debug", "--log-format", "json")
        entries = [json.loads(line) for line in err.splitlines()]
        self.assertTrue(entries)
        for entry in entries:
            self.assertEqual({"time", "level", "logger", "message"}, set(entry))
        self.assertIn("info", {entry["level"] for entry in entries})

    def test_json_format_carries_the_traceback(self):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            record = logging.LogRecord(
                "threadline.x", logging.ERROR, __file__, 1, "failed %s", ("here",), sys.exc_info()
            )
        entry = json.loads(logs.JSONFormatter().format(record))
        self.assertEqual(entry["message"], "failed here")
        self.assertIn("RuntimeError: boom", entry["exception"])

    def test_log_file_receives_the_lines_instead_of_standard_error(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "threadline.log"
            _, _, err = run("summary", EXAMPLE, "--compact", "--log-level", "info", "--log-file", str(target))
            logs.configure()  # Close the file before the folder is removed.
            self.assertEqual(err, "")
            self.assertIn("INFO threadline.service: analyzed", target.read_text(encoding="utf-8"))

    def test_unknown_level_in_the_environment_is_an_argument_error(self):
        status, out, _ = run("summary", EXAMPLE, env={logs.ENV_LEVEL: "loud"})
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(out)["error"]["code"], "invalid_arguments")

    def test_unwritable_log_file_is_an_argument_error(self):
        with tempfile.TemporaryDirectory() as directory:
            status, out, _ = run("summary", EXAMPLE, "--log-file", str(Path(directory) / "missing" / "x.log"))
        self.assertEqual(status, 2)
        self.assertIn("cannot set up logging", json.loads(out)["error"]["message"])

    def test_configuring_twice_keeps_one_handler(self):
        logs.configure("info")
        logs.configure("debug")
        named = [handler for handler in logging.getLogger(logs.ROOT).handlers if handler.get_name() == logs.ROOT]
        self.assertEqual(len(named), 1)
        self.assertEqual(logging.getLogger(logs.ROOT).level, logging.DEBUG)

    def test_library_use_is_silent_without_configuration(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            logs.get_logger("threadline.service").warning("not shown")
        self.assertEqual(err.getvalue(), "")

    def test_failed_command_logs_its_traceback_at_debug(self):
        status, _, err = run("summary", EXAMPLE + "-missing", "--log-level", "debug")
        self.assertEqual(status, 2)
        self.assertIn("Traceback", err)
        self.assertIn("ThreadlineError", err)

    def test_server_logs_requests_at_debug_only(self):
        server = make_server(EXAMPLE, port=0)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/api/session"
        with self.assertLogs("threadline.server", "DEBUG") as captured:
            urllib.request.urlopen(url, timeout=5).read()
        self.assertTrue(any("GET /api/session" in line and "200" in line for line in captured.output))
        with self.assertNoLogs("threadline.server", "INFO"):
            urllib.request.urlopen(url, timeout=5).read()


if __name__ == "__main__":
    unittest.main()
