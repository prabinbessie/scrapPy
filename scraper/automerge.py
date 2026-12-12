"""Auto-merge the daily market data PRs opened by the scrape workflow.

Trading-day PRs are merged. Holiday PRs are closed: on a holiday every snapshot reports
``is_market_open=CLOSE`` and NEPSE still returns the previous session's business date, so
the scraper appends to the last trading day's files instead of adding new ones.

Usage: ``python -m scraper.automerge [--apply]`` (dry run without ``--apply``).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import csv
from dataclasses import dataclass
from datetime import date, datetime, time
import io
import json
import os
import re
import subprocess
import sys
from time import sleep
from typing import Literal
from zoneinfo import ZoneInfo

NPT = ZoneInfo("Asia/Kathmandu")

BRANCH_RE = re.compile(r"^auto/market-data-(\d{4}-\d{2}-\d{2})$")
DATA_FILE_RE = re.compile(
    r"^data/nepse/\d{4}/\d{2}/(?:market_summary|today_price)_(\d{4}-\d{2}-\d{2})\.csv$"
)
BOT_LOGINS = frozenset({"app/github-actions", "github-actions[bot]"})
AUTO_LABEL = "auto-scraped"

DEFAULT_SETTLE_TIME = time(15, 30)  # scraper cutoff is 15:05 NPT
MERGE_ATTEMPTS = 3
MERGE_RETRY_DELAY_SECONDS = 5.0
RATE_LIMIT_PAUSE_SECONDS = 1.0

Action = Literal["merge", "close", "wait", "skip", "error"]


@dataclass(frozen=True)
class PullRequest:
    number: int
    head_sha: str
    session_date: date
    author: str
    labels: tuple[str, ...] = ()
    is_cross_repository: bool = False
    is_draft: bool = False


@dataclass(frozen=True)
class FileChange:
    path: str
    status: str
    added_rows: list[dict[str, str]] | None  # None if the change is not append-only


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str


class CommandError(RuntimeError):
    pass


def appended_rows(base_text: str | None, head_text: str) -> list[dict[str, str]] | None:
    """Rows appended by ``head_text``, or None if the change is not append-only."""
    base = _csv_rows(base_text or "")
    head = _csv_rows(head_text)
    if not head or head[: len(base)] != base:
        return None
    header = head[0]
    return [dict(zip(header, row, strict=False)) for row in head[max(len(base), 1) :]]


def classify_changes(session_date: date, changes: Sequence[FileChange]) -> Decision:
    day = session_date.isoformat()
    if not changes:
        return Decision("skip", "no file changes")

    foreign = [change.path for change in changes if not DATA_FILE_RE.match(change.path)]
    if foreign:
        return Decision("skip", f"changes non-market files: {_join(foreign)}")

    modified = [
        change.path
        for change in changes
        if change.status not in ("A", "M") or change.added_rows is None
    ]
    if modified:
        return Decision("skip", f"modifies existing rows: {_join(modified)}")

    rows = [row for change in changes for row in change.added_rows or ()]
    if not rows:
        return Decision("skip", "adds no rows")

    other_days = sorted({_scrape_day(row) for row in rows} - {day})
    if other_days:
        return Decision("skip", f"has rows scraped on {_join(other_days)}")

    snapshots: dict[str, bool] = {}
    for row in rows:
        is_open = row.get("is_market_open", "").strip().upper() == "OPEN"
        stamp = row.get("scraped_at_utc", "")
        snapshots[stamp] = snapshots.get(stamp, False) or is_open
    open_count = sum(snapshots.values())
    business_days = {_business_day(row) for row in rows} - {""}
    file_days = sorted({_file_day(change.path) for change in changes})

    traded = open_count > 0 or day in business_days
    if traded and file_days == [day] and business_days <= {day}:
        return Decision("merge", f"market open ({open_count}/{len(snapshots)} snapshots OPEN)")
    if not traded and business_days and max(business_days) < day:
        return Decision(
            "close",
            f"market closed (all {len(snapshots)} snapshots CLOSE, "
            f"last session {max(business_days)})",
        )
    if not traded:
        return Decision("skip", "all snapshots CLOSE, but no business date confirms a holiday")
    stale = sorted((business_days | set(file_days)) - {day})
    return Decision("skip", f"trading day, but data is dated {_join(stale)}")


def gate(
    pr: PullRequest, now: datetime, settle_time: time = DEFAULT_SETTLE_TIME
) -> Decision | None:
    """Decide from PR metadata alone; None means the PR's data has to be inspected."""
    if pr.is_cross_repository:
        return Decision("skip", "opened from a fork")
    if pr.author not in BOT_LOGINS:
        return Decision("skip", f"not opened by the scrape workflow ({pr.author or 'unknown'})")
    if pr.is_draft:
        return Decision("skip", "draft")
    extra_labels = [label for label in pr.labels if label.lower() != AUTO_LABEL]
    if extra_labels:
        return Decision("skip", f"labeled {_join(extra_labels)}")

    local = now.astimezone(NPT)
    if pr.session_date > local.date():
        return Decision("skip", "dated in the future")
    if pr.session_date == local.date() and local.time() < settle_time:
        return Decision("wait", f"session not settled until {settle_time:%H:%M} NPT")
    return None


def list_market_prs(repo: str, base: str) -> list[PullRequest]:
    output = gh(
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--base",
        base,
        "--limit",
        "1000",
        "--json",
        "number,headRefName,headRefOid,author,labels,isCrossRepository,isDraft",
    )
    prs = []
    for item in json.loads(output):
        match = BRANCH_RE.match(item.get("headRefName", ""))
        if not match:
            continue
        try:
            session_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        prs.append(
            PullRequest(
                number=item["number"],
                head_sha=item["headRefOid"],
                session_date=session_date,
                author=(item.get("author") or {}).get("login", ""),
                labels=tuple(label["name"] for label in item.get("labels") or ()),
                is_cross_repository=bool(item.get("isCrossRepository")),
                is_draft=bool(item.get("isDraft")),
            )
        )
    return sorted(prs, key=lambda pr: (pr.session_date, pr.number))


def load_changes(pr: PullRequest, base_ref: str) -> list[FileChange]:
    """Changes on the PR branch since its merge base with ``base_ref``."""
    _ensure_commit(pr)
    merge_base = git("merge-base", base_ref, pr.head_sha).strip()
    entries = git("diff", "--name-status", "--no-renames", "-z", merge_base, pr.head_sha)
    fields = entries.split("\0")
    changes = []
    for status, path in zip(fields[0::2], fields[1::2], strict=False):
        added = None
        if status in ("A", "M") and DATA_FILE_RE.match(path):
            base_text = git("show", f"{merge_base}:{path}") if status == "M" else None
            added = appended_rows(base_text, git("show", f"{pr.head_sha}:{path}"))
        changes.append(FileChange(path, status, added))
    return changes


def merge_pr(repo: str, pr: PullRequest, method: str) -> None:
    for attempt in range(1, MERGE_ATTEMPTS + 1):
        try:
            gh(
                "api",
                "--method",
                "PUT",
                f"repos/{repo}/pulls/{pr.number}/merge",
                "-f",
                f"merge_method={method}",
                "-f",
                f"sha={pr.head_sha}",
            )
            return
        except CommandError:
            # Back-to-back merges into the same base can fail with "Base branch was modified".
            if attempt == MERGE_ATTEMPTS:
                raise
            sleep(MERGE_RETRY_DELAY_SECONDS)


def close_pr(repo: str, pr: PullRequest, reason: str) -> None:
    body = (
        f"Closed automatically: {reason}. No trading data to merge for {pr.session_date}.\n\n"
        "To keep this PR, reopen it and add a label; labeled PRs are skipped."
    )
    gh("api", "--method", "POST", f"repos/{repo}/issues/{pr.number}/comments", "-f", f"body={body}")
    gh("api", "--method", "PATCH", f"repos/{repo}/pulls/{pr.number}", "-f", "state=closed")


def git(*args: str) -> str:
    return _run("git", *args)


def gh(*args: str) -> str:
    return _run("gh", *args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Merge market data PRs for trading days and close those for market holidays."
    )
    parser.add_argument("--apply", action="store_true", help="merge and close (default: dry run)")
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY"),
        help="owner/name (default: $GITHUB_REPOSITORY, else the current repo)",
    )
    parser.add_argument("--base", default="dev", help="base branch of the PRs (default: dev)")
    parser.add_argument(
        "--merge-method",
        choices=("merge", "squash", "rebase"),
        default="merge",
        help="GitHub merge method (default: merge)",
    )
    parser.add_argument(
        "--settle-time",
        type=_parse_hhmm,
        default=DEFAULT_SETTLE_TIME,
        help="NPT time after which today's PR is handled (default: 15:30)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run_once(args)
    except CommandError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


def _run_once(args: argparse.Namespace) -> int:
    repo = args.repo or gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner")
    repo = repo.strip()
    now = datetime.now(NPT)

    git("fetch", "--no-tags", "--quiet", "origin", args.base)
    base_ref = f"origin/{args.base}"

    plan: list[tuple[PullRequest, Decision]] = []
    for pr in list_market_prs(repo, args.base):
        decision = gate(pr, now, args.settle_time)
        if decision is None:
            try:
                decision = classify_changes(pr.session_date, load_changes(pr, base_ref))
            except CommandError as error:
                decision = Decision("error", f"could not read PR data: {error}")
        plan.append((pr, decision))

    results: list[tuple[PullRequest, Decision, str]] = []
    failed = any(decision.action == "error" for _, decision in plan)
    for pr, decision in plan:
        outcome = ""
        if decision.action in ("merge", "close"):
            if not args.apply:
                outcome = f"would {decision.action}"
            else:
                try:
                    outcome = _execute(repo, pr, decision, args.merge_method)
                except CommandError as error:
                    failed = True
                    outcome = f"failed: {error}"
                sleep(RATE_LIMIT_PAUSE_SECONDS)
        results.append((pr, decision, outcome))

    _report(repo, results, applied=args.apply, now=now)
    return 1 if failed else 0


def _execute(repo: str, pr: PullRequest, decision: Decision, merge_method: str) -> str:
    if decision.action == "merge":
        merge_pr(repo, pr, merge_method)
        return "merged"
    close_pr(repo, pr, decision.reason)
    return "closed"


def _report(
    repo: str, results: list[tuple[PullRequest, Decision, str]], applied: bool, now: datetime
) -> None:
    mode = "applied" if applied else "dry run"
    title = f"Market data PRs in {repo} at {now:%Y-%m-%d %H:%M} NPT ({mode})"
    print(title)
    if not results:
        print("No open auto/market-data PRs.")
    for pr, decision, outcome in results:
        print(
            f"  #{pr.number:<5} {pr.session_date}  {decision.action:<6} {outcome:<12} {decision.reason}"
        )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = [f"### {title}", ""]
    if results:
        lines += ["| PR | Day | Decision | Result | Reason |", "| --- | --- | --- | --- | --- |"]
        for pr, decision, outcome in results:
            cells = [
                f"#{pr.number}",
                str(pr.session_date),
                decision.action,
                outcome,
                decision.reason,
            ]
            lines.append("| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |")
    else:
        lines.append("No open auto/market-data PRs.")
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _ensure_commit(pr: PullRequest) -> None:
    try:
        git("cat-file", "-e", f"{pr.head_sha}^{{commit}}")
    except CommandError:
        git("fetch", "--no-tags", "--quiet", "origin", f"refs/pull/{pr.number}/head")


def _run(*command: str) -> str:
    result = subprocess.run(command, capture_output=True, check=False)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip() or f"exit {result.returncode}"
        raise CommandError(f"{' '.join(command[:2])}: {detail}")
    return result.stdout.decode("utf-8", "replace")


def _csv_rows(text: str) -> list[list[str]]:
    return [row for row in csv.reader(io.StringIO(text, newline="")) if row]


def _scrape_day(row: dict[str, str]) -> str:
    return (row.get("npt_date") or row.get("scraped_at_npt") or "")[:10]


def _business_day(row: dict[str, str]) -> str:
    return (row.get("business_date") or row.get("as_of_date") or "")[:10]


def _file_day(path: str) -> str:
    match = DATA_FILE_RE.match(path)
    return match.group(1) if match else ""


def _join(items: Sequence[str]) -> str:
    return ", ".join(items)


def _parse_hhmm(value: str) -> time:
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"expected HH:MM, got {value!r}") from error


if __name__ == "__main__":
    sys.exit(main())
