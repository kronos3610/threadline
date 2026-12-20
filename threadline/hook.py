"""A Git hook that holds a commit or push until the changed methods are marked as reviewed.

When a person is at the terminal the hook opens the live review and waits for the marks;
otherwise (CI, an agent, a script) it lists what is unreviewed and fails.
"""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import coverage as review_coverage
from .changes import review_changes
from .logs import get_logger
from .service import SnapshotStore, ThreadlineError

MARKER = "# threadline-review-hook"
EVENTS = {"commit": "pre-commit", "push": "pre-push"}
ZERO = "0" * 40

logger = get_logger(__name__)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=60)


def _repository(project: Path) -> Path:
    result = _git(project, "rev-parse", "--show-toplevel")
    if result.returncode:
        raise ThreadlineError(f"not a Git repository: {project}")
    return Path(result.stdout.strip())


def _hook_file(repository: Path, on: str) -> Path:
    result = _git(repository, "rev-parse", "--git-path", "hooks")
    if result.returncode:
        raise ThreadlineError("cannot locate the Git hooks folder")
    return (repository / result.stdout.strip()).resolve() / EVENTS[on]


def install(project: str, on: str, fail_under: float, base: str | None) -> Path:
    """Write the hook; an existing hook that Threadline did not write is left alone."""
    root = Path(project).resolve()
    repository = _repository(root)
    target = _hook_file(repository, on)
    if target.exists() and MARKER not in target.read_text(encoding="utf-8", errors="replace"):
        raise ThreadlineError(
            f"{target} already exists and was not written by Threadline; "
            f"add this line to it instead: threadline hook run --on {on} --fail-under {fail_under:g}"
        )
    command = [
        Path(sys.executable).as_posix(),
        "-P",
        "-m",
        "threadline",
        "hook",
        "run",
        "--on",
        on,
        "--fail-under",
        f"{fail_under:g}",
    ]
    if base:
        command += ["--base", base]
    if root != repository.resolve():
        command += ["--project", root.relative_to(repository.resolve()).as_posix()]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"#!/bin/sh\n{MARKER}: holds a {on} until changed methods are marked as reviewed.\n"
        f"# Remove with `threadline hook uninstall --on {on}`; skip once with `git {on} --no-verify`.\n"
        f"exec {' '.join(shlex.quote(part) for part in command)}\n",
        encoding="utf-8",
    )
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    logger.info("installed %s hook at %s", EVENTS[on], target)
    return target


def uninstall(project: str, on: str) -> Path:
    target = _hook_file(_repository(Path(project).resolve()), on)
    if not target.exists():
        raise ThreadlineError(f"no {EVENTS[on]} hook is installed")
    if MARKER not in target.read_text(encoding="utf-8", errors="replace"):
        raise ThreadlineError(f"{target} was not written by Threadline; it is left in place")
    target.unlink()
    logger.info("removed %s hook at %s", EVENTS[on], target)
    return target


def _commit(root: Path, revision: str) -> str | None:
    result = _git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", revision + "^{commit}")
    return result.stdout.strip() or None if result.returncode == 0 else None


def push_base(root: Path, pushed: str) -> tuple[str | None, bool]:
    """The revision a push is compared with, and whether there is anything to check.

    Git lists each pushed ref on the hook's standard input with the commit the remote has now.
    """
    lines = [line.split() for line in pushed.splitlines() if len(line.split()) == 4]
    updates = [fields for fields in lines if fields[1] != ZERO]
    if lines and not updates:
        return None, False  # Only deletions: no code leaves this machine.
    for fields in updates:
        if fields[3] != ZERO and _commit(root, fields[3]):
            return fields[3], True
    # A new branch: compare with where it left the remote's main line.
    for candidate in ("@{upstream}", "origin/HEAD", "origin/main", "origin/master"):
        if _commit(root, candidate):
            merge = _git(root, "merge-base", "HEAD", candidate)
            if merge.returncode == 0 and merge.stdout.strip():
                return merge.stdout.strip(), True
    return None, True


def interactive() -> bool:
    """Whether a person is at a terminal who could mark methods in a browser."""
    if os.environ.get("CI") or os.environ.get("THREADLINE_HOOK_NO_OPEN"):
        return False
    return sys.stderr.isatty()


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _pending(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in result["items"] if row["status"] != "reviewed"]


def _ledger_dirty(root: Path, ledger: Path) -> bool:
    return bool(_git(root, "status", "--porcelain", "--", str(ledger)).stdout.strip())


def _wait_for_reviews(
    root: Path, base: str, fail_under: float, first: str, open_browser: Callable[[str], Any], poll: float
) -> dict[str, Any]:
    """Serve the review, open it on the first unreviewed method, and return once enough is marked."""
    from .server import make_server

    server = make_server(root, port=0, base=base)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/#{quote(first, safe='')}"
        _say(
            f"\nOpening the review: {url}\nMark each changed method as reviewed; this continues by itself. "
            "Press Ctrl+C to cancel."
        )
        open_browser(url)
        left = None
        while True:
            # The page's Refresh replaces the store, so read the one being served now.
            model = server.threadline_store.current
            result = review_coverage.report(
                model,
                review_coverage.read_ledger(review_coverage.ledger_path(root, None)),
                model.get("changes"),
            )
            if result["percent"] >= fail_under:
                return result
            if len(_pending(result)) != left:
                left = len(_pending(result))
                _say(f"  {left} changed function(s) or method(s) left to review")
            time.sleep(poll)
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def run(
    project: str,
    on: str,
    fail_under: float,
    base: str | None = None,
    pushed: str = "",
    *,
    ask: bool | None = None,
    open_browser: Callable[[str], Any] = webbrowser.open,
    poll: float = 1.0,
) -> int:
    """Check the changed methods; return the hook's exit status."""
    root = Path(project).resolve()
    if base is None and on == "push":
        base, needed = push_base(root, pushed)
        if not needed:
            logger.debug("push carries nothing to review; skipping the coverage check")
            return 0
    elif base is None:
        base = "HEAD"
    if base is None or not _commit(root, base):
        _say("threadline: nothing to compare with yet, so review coverage was not checked.")
        return 0
    store = SnapshotStore(root)
    store.refresh()
    model = store.current
    ledger = review_coverage.ledger_path(root, None)
    result = review_coverage.report(model, review_coverage.read_ledger(ledger), review_changes(root, base, None, store))
    logger.info(
        "%s check against %s: %s%% of changed lines reviewed, %s%% required",
        on,
        base,
        result["percent"],
        f"{fail_under:g}",
    )
    if result["percent"] < fail_under:
        _say("threadline: changed code has not been marked as reviewed.\n")
        _say(review_coverage.render_text(result, fail_under))
        if not (interactive() if ask is None else ask):
            _say(
                f"\nOpen `threadline review . --base {base}` and mark these, or run "
                f"`threadline coverage . --mark NAME`; then {on} again."
            )
            return review_coverage.EXIT_UNDER_THRESHOLD
        try:
            result = _wait_for_reviews(root, base, fail_under, _pending(result)[0]["id"], open_browser, poll)
        except KeyboardInterrupt:
            _say(f"\nthreadline: cancelled; the {on} was stopped.")
            return 1
        _say("threadline: the changed methods are reviewed.")
    if not _ledger_dirty(root, ledger):
        return 0
    if on == "commit":
        # The marks belong with the code they describe: put them in this commit.
        added = _git(root, "add", "--", str(ledger))
        if added.returncode:
            _say(f"threadline: could not add {ledger} to the commit: {added.stderr.strip()}")
            return 1
        return 0
    _say(
        f"threadline: the review record {ledger.relative_to(root)} has changes that are not committed, "
        "so the push would not carry them.\nCommit that file, then push again."
    )
    return 1
