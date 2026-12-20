"""Review coverage: which functions and methods a person has marked as reviewed.

A review is recorded against two fingerprints of a method: its own source, and what it
reaches (resolved project calls and effects). A recorded review stops counting when either
changes. A record says who marked the method and when; it is not evidence that the code
was understood.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import math
import os
import subprocess
import tempfile
import textwrap
from datetime import date
from pathlib import Path
from typing import Any

from .logs import get_logger
from .service import ThreadlineError
from .testlinks import is_test_file

LEDGER_FORMAT = "threadline-reviews-1"
DEFAULT_LEDGER = ".threadline/reviews.json"
COUNTED_KINDS = ("function", "method")
ENTRY_CATEGORIES = ("http", "commands", "tasks")
# Effects that change something outside the program. A database call with no known direction counts.
WRITE_CATEGORIES = ("db", "network", "file", "process")
OTHER_ENTRY = "other"
# Exit status for a result under --fail-under; 1 and 2 already mean I/O and query errors.
EXIT_UNDER_THRESHOLD = 4

logger = get_logger(__name__)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:20]


def fingerprints(model: dict[str, Any], scope: dict[str, Any]) -> dict[str, str]:
    """Hash a method's source and what it reaches, independent of its line position."""
    span = scope["span"]
    lines = model["files"][scope["file"]]["source"].splitlines()[span["start"] - 1 : span["end"]]
    code = textwrap.dedent("\n".join(line.rstrip() for line in lines))
    scopes = model["scopes"]
    calls = sorted(
        {
            (scopes[callee["id"]]["symbolKey"] if callee["id"] in scopes else callee["id"], callee["status"])
            for callee in scope.get("callees", [])
        }
    )
    effects = sorted(
        {
            (
                item["effect"],
                item["category"],
                item["mode"],
                item["detail"] or "",
                item["certainty"],
                "/".join(item.get("via") or []),
            )
            for item in scope.get("sideEffects", [])
        }
    )
    return {"code": _digest(code), "reach": _digest(json.dumps([calls, effects]))}


def ledger_path(root: Path, ledger: str | None) -> Path:
    if ledger:
        return Path(ledger).expanduser().resolve()
    path = root / DEFAULT_LEDGER
    # A repository must not be able to redirect the record outside itself.
    if path.parent.is_symlink() or path.is_symlink():
        raise ThreadlineError(f"review ledger must not be a symbolic link: {path}")
    return path


def read_ledger(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ThreadlineError(f"review ledger is not valid UTF-8 JSON: {path}") from exc
    reviews = document.get("reviews") if isinstance(document, dict) else None
    if not isinstance(document, dict) or document.get("format") != LEDGER_FORMAT or not isinstance(reviews, dict):
        raise ThreadlineError(f"review ledger format is unsupported: {path}")
    for key, entry in reviews.items():
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("code"), str)
            or not isinstance(entry.get("reach"), str)
        ):
            raise ThreadlineError(f"review ledger entry is malformed: {key}")
    return reviews


def write_ledger(path: Path, reviews: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".threadline-reviews-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            # Sorted, one field per line: two people marking different methods merge cleanly.
            json.dump(
                {"format": LEDGER_FORMAT, "reviews": reviews}, stream, ensure_ascii=False, indent=2, sort_keys=True
            )
            stream.write("\n")
        os.replace(temporary, path)
        logger.info("wrote review ledger %s (%d reviews)", path, len(reviews))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def default_reviewer(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "config", "user.name"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git config user.name failed: %s: %s", type(exc).__name__, exc)
        return None
    return result.stdout.strip() or None


def _counted(model: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [scope for scope in model["scopes"].values() if scope["kind"] in COUNTED_KINDS]
    return sorted(rows, key=lambda scope: (scope["file"], scope["span"]["start"]))


def write_effects(scope: dict[str, Any]) -> list[str]:
    """The outside-world changes a method makes in its own body, not through the code it calls."""
    return sorted(
        {
            item["effect"]
            for item in scope.get("sideEffects", [])
            if not item.get("via") and item["category"] in WRITE_CATEGORIES and item["mode"] != "read"
        }
    )


_PLANS: dict[str, dict[str, Any]] = {}


def _plan(model: dict[str, Any]) -> dict[str, Any]:
    """Entry points and the functions each reaches, in call order. Depends only on the snapshot."""
    cached = _PLANS.get(model["snapshotId"])
    if cached is not None:
        return cached
    scopes = model["scopes"]
    inner: dict[str, list[str]] = {}
    for scope in scopes.values():
        # Nested functions, lambdas, and a class's initializer are read with what encloses them.
        if scope["parent"] and (scope["kind"] not in COUNTED_KINDS or scope["name"] == "__init__"):
            inner.setdefault(scope["parent"], []).append(scope["id"])

    def reach(start: str) -> list[str]:
        seen, order, queue = {start}, [], [start]
        for current in queue:
            scope = scopes[current]
            if scope["kind"] in COUNTED_KINDS:
                order.append(current)
            following = [
                callee["id"] for callee in scope.get("callees", []) if callee["status"] in ("supported", "possible")
            ]
            for target in following + inner.get(current, []):
                if target in scopes and target not in seen:
                    seen.add(target)
                    queue.append(target)
        return order

    labels: dict[str, list[str]] = {}
    for row in model["catalog"]:
        if row["category"] in ENTRY_CATEGORIES and row["id"] in scopes:
            labels.setdefault(row["id"], []).append(row["label"])
    entries = [
        {
            "id": entry,
            "label": " · ".join(dict.fromkeys(names)),
            "file": scopes[entry]["file"],
            "line": scopes[entry]["span"]["start"],
            "methods": reach(entry),
        }
        for entry, names in labels.items()
    ]
    if not entries:
        # No route or command was recognized. Start from `main`-like names, then from functions nothing
        # calls that lead somewhere, largest first; a function that calls nothing is left for the last group.
        suggested = [row for row in model["entrypoints"] if row["id"] in scopes and not is_test_file(row["file"])]
        named = [row for row in suggested if row["reason"] == "conventional entrypoint name"]
        tops = [row for row in suggested if row not in named]
        candidates = [
            {
                "id": row["id"],
                "label": row["name"] + ("" if row in named else " (nothing calls it)"),
                "file": row["file"],
                "line": row["line"],
                "methods": reach(row["id"]),
            }
            for row in named + tops
        ]
        leading = [item for item in candidates[: len(named)] if item["methods"]]
        others = sorted(
            (item for item in candidates[len(named) :] if len(item["methods"]) > 1),
            key=lambda item: -len(item["methods"]),
        )
        entries = (leading + others)[:50]
    reached = {method for entry in entries for method in entry["methods"]}
    rest = [scope["id"] for scope in _counted(model) if scope["id"] not in reached]
    if rest:
        entries.append(
            {"id": OTHER_ENTRY, "label": "Not reached from an entry point", "file": "", "line": 0, "methods": rest}
        )
    plan = {"entries": entries, "writes": {scope["id"]: write_effects(scope) for scope in _counted(model)}}
    if len(_PLANS) >= 4:
        _PLANS.pop(next(iter(_PLANS)))
    _PLANS[model["snapshotId"]] = plan
    return plan


def _plan_rows(
    model: dict[str, Any], reviews: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], set[str] | None]:
    """The plan, each function's review record, and in a change review the functions that changed."""
    records = {row["id"]: row for row in report(model, reviews)["items"]}
    changes = model.get("changes")
    changed = {row["id"] for row in report(model, reviews, changes)["items"]} if changes else None
    return _plan(model), records, changed


def _reading_order(plan: dict[str, Any], records: dict[str, dict[str, Any]], only: set[str] | None) -> list[str]:
    """Every function once: those that write first, entry point by entry point, then the rest."""
    ordered: dict[str, None] = {}
    # Entries that reach the most writers come first, as on the plan page.
    entries = sorted(
        plan["entries"],
        key=lambda item: (item["id"] == OTHER_ENTRY, -sum(bool(plan["writes"][method]) for method in item["methods"])),
    )
    for writes in (True, False):
        for entry in entries:
            for method in entry["methods"]:
                if bool(plan["writes"][method]) == writes and (only is None or method in only):
                    ordered.setdefault(method)
    return list(ordered)


def review_plan(
    store: Any, snapshot_id: str | None = None, entry: str | None = None, scope: str = "auto"
) -> dict[str, Any]:
    """Where to read first: each entry point with how much of what it reaches is reviewed.

    With an entry, also lists that entry's functions, unreviewed writers first.
    """
    model = store.model(snapshot_id)
    plan, records, changed = _plan_rows(model, read_ledger(ledger_path(Path(store.root), None)))
    if scope not in ("auto", "all", "changed") or scope == "changed" and changed is None:
        raise ThreadlineError("scope must be all, or changed in a change review")
    only = changed if scope == "changed" or scope == "auto" and changed is not None else None

    def counts(methods: list[str]) -> dict[str, int]:
        writers = [method for method in methods if plan["writes"][method]]
        done = lambda rows: sum(records[method]["status"] == "reviewed" for method in rows)
        return {
            "methods": len(methods),
            "reviewedMethods": done(methods),
            "writes": len(writers),
            "reviewedWrites": done(writers),
        }

    entries = []
    for item in plan["entries"]:
        methods = [method for method in item["methods"] if only is None or method in only]
        if methods:
            entries.append(
                {
                    "id": item["id"],
                    "label": item["label"],
                    "file": item["file"],
                    "line": item["line"],
                    **counts(methods),
                }
            )
    # Entries with the most unreviewed writers first; the group reached from no entry stays last.
    entries.sort(key=lambda item: (item["id"] == OTHER_ENTRY, item["reviewedWrites"] - item["writes"]))
    result: dict[str, Any] = {
        "available": True,
        "scope": "all" if only is None else "changed",
        "changeReview": changed is not None,
        "base": model["changes"]["base"] if changed is not None else None,
        "totals": counts(_reading_order(plan, records, only)),
        "entries": entries,
    }
    if entry is not None:
        selected = next((item for item in plan["entries"] if item["id"] == entry), None)
        if selected is None:
            raise ThreadlineError("Unknown entry point")
        position = {method: index for index, method in enumerate(selected["methods"])}
        methods = [method for method in selected["methods"] if only is None or method in only]
        # Unreviewed before reviewed, writers before the rest, then the order the calls are reached.
        methods.sort(
            key=lambda method: (records[method]["status"] == "reviewed", not plan["writes"][method], position[method])
        )
        result["entry"] = entry
        result["methods"] = [
            {
                **{
                    field: records[method].get(field)
                    for field in ("id", "symbol", "file", "line", "lines", "status", "reason")
                },
                "writes": plan["writes"][method],
            }
            for method in methods[:500]
        ]
        result["omitted"] = max(0, len(methods) - 500)
    return result


def mark(
    model: dict[str, Any], reviews: dict[str, dict[str, Any]], selected: list[dict[str, Any]], reviewer: str
) -> None:
    for scope in selected:
        if scope["kind"] not in COUNTED_KINDS:
            raise ThreadlineError(
                f"only functions and methods can be marked; {scope['qualified']!r} is a {scope['kind']}"
            )
        reviews[scope["symbolKey"]] = {
            **fingerprints(model, scope),
            "reviewer": reviewer,
            "reviewedAt": date.today().isoformat(),
        }


def unmark(reviews: dict[str, dict[str, Any]], selected: list[dict[str, Any]]) -> None:
    for scope in selected:
        if reviews.pop(scope["symbolKey"], None) is None:
            raise ThreadlineError(f"no review is recorded for {scope['qualified']!r}")


def report(
    model: dict[str, Any],
    reviews: dict[str, dict[str, Any]],
    changes: dict[str, Any] | None = None,
    *,
    only_writes: bool = False,
) -> dict[str, Any]:
    """Count reviewed lines in functions and methods; with changes, only in changed ones.

    With only_writes, count only those that change something outside the program themselves.
    """
    scopes = _counted(model)
    if only_writes:
        scopes = [scope for scope in scopes if write_effects(scope)]
    if changes is not None:
        changed: dict[str, list[tuple[int, int]]] = {}
        for row in changes.get("changedMethods", []):
            changed.setdefault(row["file"], []).append((row["span"]["start"], row["span"]["end"]))
        scopes = [
            scope
            for scope in scopes
            if any(
                scope["span"]["start"] <= end and start <= scope["span"]["end"]
                for start, end in changed.get(scope["file"], [])
            )
        ]
    methods = []
    totals = {
        "lines": 0,
        "reviewedLines": 0,
        "methods": len(scopes),
        "reviewedMethods": 0,
        "staleMethods": 0,
        "writes": 0,
        "reviewedWrites": 0,
    }
    for scope in scopes:
        lines = scope["span"]["end"] - scope["span"]["start"] + 1
        entry = reviews.get(scope["symbolKey"])
        record: dict[str, Any] = {
            "id": scope["id"],
            "symbol": f"{scope['module']}:{scope['qualified']}",
            "file": scope["file"],
            "line": scope["span"]["start"],
            "lines": lines,
            "status": "unreviewed",
            "writes": write_effects(scope),
        }
        totals["writes"] += bool(record["writes"])
        if entry is not None:
            current = fingerprints(model, scope)
            reasons = [
                text
                for field, text in (("code", "its code changed"), ("reach", "what it calls or affects changed"))
                if entry[field] != current[field]
            ]
            record.update(reviewer=entry.get("reviewer"), reviewedAt=entry.get("reviewedAt"))
            if reasons:
                record.update(status="stale", reason=" and ".join(reasons))
                totals["staleMethods"] += 1
            else:
                record["status"] = "reviewed"
                totals["reviewedMethods"] += 1
                totals["reviewedWrites"] += bool(record["writes"])
                totals["reviewedLines"] += lines
        totals["lines"] += lines
        methods.append(record)
    # Nothing to review is full coverage, so a change that touches no method passes a gate.
    percent = 100.0 if not totals["lines"] else 100.0 * totals["reviewedLines"] / totals["lines"]
    known = {scope["symbolKey"] for scope in _counted(model)}
    return {
        "percent": percent,
        # Rounded down, so a displayed figure never reaches a threshold the exact one misses.
        "displayPercent": math.floor(percent * 10) / 10,
        **totals,
        "base": changes["base"] if changes is not None else None,
        "onlyWrites": only_writes,
        "unparsedFiles": len(model["errors"]),
        "orphanedReviews": sorted(key for key in reviews if key not in known),
        "items": methods,
        "notice": "Counts lines inside functions and methods. A review record says who marked "
        "a method and when; it does not show that the code was understood.",
    }


SUMMARY_FIELDS = (
    "displayPercent",
    "lines",
    "reviewedLines",
    "methods",
    "reviewedMethods",
    "staleMethods",
    "writes",
    "reviewedWrites",
)


def review_state(store: Any, symbol: str | None, snapshot_id: str | None = None) -> dict[str, Any]:
    """The project figure and, with a symbol, that method's review record, for the review page."""
    model = store.model(snapshot_id)
    scope = model["scopes"].get(symbol) if symbol else None
    if symbol and scope is None:
        raise ThreadlineError("Unknown symbol")
    reviews = read_ledger(ledger_path(Path(store.root), None))
    result = report(model, reviews)
    state: dict[str, Any] = {
        "available": True,
        "countable": scope is not None and scope["kind"] in COUNTED_KINDS,
        "coverage": {field: result[field] for field in SUMMARY_FIELDS},
    }
    # What is left to read and which comes next: functions that write first, entry point by entry point.
    # In a change review only the changed functions are queued.
    plan, records, changed = _plan_rows(model, reviews)
    order = _reading_order(plan, records, changed)
    position = order.index(symbol) if symbol in order else -1
    waiting = [
        method
        for method in order[position + 1 :] + order[: max(position, 0)]
        if records[method]["status"] != "reviewed"
    ]
    state["queue"] = {
        "changed": changed is not None,
        "total": len(order),
        "left": sum(records[method]["status"] != "reviewed" for method in order),
        "next": {"id": waiting[0], "name": records[waiting[0]]["symbol"], "writes": plan["writes"][waiting[0]]}
        if waiting
        else None,
    }
    if scope is not None and symbol in plan["writes"]:
        state["writes"] = plan["writes"][symbol]
    if state["countable"]:
        record = next(item for item in result["items"] if item["id"] == symbol)
        state.update({field: record.get(field) for field in ("status", "reviewer", "reviewedAt", "reason")})
    return state


def set_review(store: Any, symbol: str, snapshot_id: str | None, action: str) -> dict[str, Any]:
    """Record or remove a review of the method as the given snapshot shows it."""
    if action not in ("mark", "unmark"):
        raise ThreadlineError("action must be mark or unmark")
    model = store.model(snapshot_id)
    scope = model["scopes"].get(symbol)
    if scope is None:
        raise ThreadlineError("Unknown symbol")
    if model["snapshotId"] == store.current.get("changes", {}).get("baseSnapshotId") != store.current_id:
        raise ThreadlineError("This is the earlier version of the code; mark the current version instead")
    root = Path(store.root)
    path = ledger_path(root, None)
    reviews = read_ledger(path)
    if action == "mark":
        # The fingerprint is of the snapshot the reader has open, so a later edit shows as a change.
        mark(model, reviews, [scope], default_reviewer(root) or getpass.getuser())
    else:
        unmark(reviews, [scope])
    write_ledger(path, reviews)
    logger.info(
        "%s review of %s at snapshot %s", "recorded" if action == "mark" else "removed", symbol, model["snapshotId"]
    )
    return review_state(store, symbol, snapshot_id)


def render_text(result: dict[str, Any], fail_under: float | None, *, limit: int = 20) -> str:
    scope = f" changed since {result['base']}" if result["base"] else ""
    kind = "functions and methods that write" if result["onlyWrites"] else "functions and methods"
    out = [
        f"Review coverage: {result['displayPercent']:.1f}% "
        f"({result['reviewedLines']} of {result['lines']} lines, "
        f"{result['reviewedMethods']} of {result['methods']} {kind}{scope})"
    ]
    if result["writes"] and not result["onlyWrites"]:
        out.append(
            f"Writes (database, network, files, processes): {result['reviewedWrites']} of "
            f"{result['writes']} functions and methods that make them are reviewed"
        )
    for status, title in (("stale", "Reviewed, then changed"), ("unreviewed", "Not reviewed")):
        # Those that write come first: they are the ones to read first.
        rows = sorted((row for row in result["items"] if row["status"] == status), key=lambda row: not row["writes"])
        if not rows:
            continue
        out.append(f"\n{title} ({len(rows)}):")
        for row in rows[:limit]:
            detail = row["reason"] if status == "stale" else f"{row['lines']} lines"
            if row["writes"]:
                detail += "; " + ", ".join(row["writes"])
            out.append(f"  {row['file']}:{row['line']}  {row['symbol']}  ({detail})")
        if len(rows) > limit:
            out.append(f"  … and {len(rows) - limit} more; use --format json for the full list")
    if result["unparsedFiles"]:
        out.append(
            f"\n{result['unparsedFiles']} file(s) could not be read and are not counted; see `threadline diagnostics`."
        )
    if result["orphanedReviews"]:
        out.append(
            f"\n{len(result['orphanedReviews'])} recorded review(s) match no current function "
            "(renamed, moved, deleted, or outside the analyzed source)."
        )
    if fail_under is not None:
        passed = result["percent"] >= fail_under
        out.append(
            f"\n{'PASSED' if passed else 'FAILED'}: {result['displayPercent']:.1f}% is "
            f"{'at or above' if passed else 'under'} the required {fail_under:g}%"
        )
    return "\n".join(out)
