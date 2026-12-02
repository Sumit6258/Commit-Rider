"""Commit-only mode: aggregate daily commit counts across repositories and verify them.

This module is pure logic (no HTTP) so every rule can be tested exhaustively.

Rules, in order:

1. **Completeness first.** If GitHub's answer was cut short (more repositories than were returned,
   or a repository whose daily records continue on another page) the window is reported as
   ``incomplete``; the caller shrinks the window and asks again. Nothing is guessed.

   The only sign that a repository's daily records were cut short is ``pageInfo.hasNextPage``. A
   connection's ``totalCount`` is **not** compared with the number of records returned: GitHub documents
   it as "the total count of *commits* across days and repositories", whereas each node is one *daily
   record* carrying its own ``commitCount``. One record of 150 commits therefore comes with
   ``totalCount`` 150 and a single node, and is complete. (v1.1.0 compared the two and rejected such
   responses.) Whether the commits received add up is decided by step 3, against GitHub's own total.
2. **Aggregation.** Every node is "``commitCount`` commits on the day of ``occurredAt``". Its
   timestamp is converted to the **UTC calendar date**, and counts are *summed* per date across
   all repositories. (A node can hold many commits, so nodes are never counted.)
3. **Verification.** The sum is compared with GitHub's own ``totalCommitContributions`` and the
   number of repositories with ``totalRepositoriesWithContributedCommits``:

   * equal: verified;
   * fewer commits than GitHub reports **and** evidence of private/restricted activity
     (a restricted node, ``hasAnyRestrictedContributions`` or a non-zero
     ``restrictedContributionsCount``): the difference is *unattributed* private activity that
     GitHub only reports as an aggregate. It is disclosed, never drawn, never guessed;
   * any other difference (more commits than reported, or fewer with no private explanation,
     dates outside the window, duplicate records): a problem, rejected unless explicitly allowed.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from commit_rider.github.parser import CommitWindow


@dataclass
class WindowAggregate:
    daily: dict[dt.date, int] = field(default_factory=dict)
    nodes_total: int = 0  # sum of commitCount over every returned node
    restricted_commits: int = 0  # part of nodes_total that came from nodes flagged restricted
    unattributed: int = 0  # reported by GitHub but not available as daily counts
    incomplete: str | None = None  # why the answer was cut short (the caller must re-ask)
    problems: list[str] = field(default_factory=list)  # inconsistencies (rejected unless allowed)
    notes: list[str] = field(default_factory=list)  # disclosures that are not errors


def utc_date(moment: dt.datetime) -> dt.date:
    """The UTC calendar date of an aware timestamp (``2026-03-05T23:30:00-05:00`` is the 6th)."""
    return moment.astimezone(dt.timezone.utc).date()


def aggregate_commit_window(
    window: CommitWindow, start: dt.date, end: dt.date, max_repositories: int
) -> WindowAggregate:
    result = WindowAggregate()

    # ---- 1. completeness ----------------------------------------------------------------
    listed = len(window.entries)
    if listed >= max_repositories and window.repositories > listed:
        result.incomplete = (
            f"GitHub reports {window.repositories} repositories with commits but at most "
            f"{max_repositories} were returned"
        )
        return result
    for entry in window.entries:
        if entry.has_next_page:  # the only authoritative truncation signal; see the module docstring
            result.incomplete = (
                "a repository has more daily commit records than fit in one response page "
                "(pageInfo.hasNextPage is true)"
            )
            return result

    # ---- 2. aggregation -----------------------------------------------------------------
    restricted_nodes = False
    outside = 0
    duplicates = 0
    for entry in window.entries:
        seen: set[dt.date] = set()
        for node in entry.nodes:
            day = utc_date(node.occurred_at)
            if not start <= day <= end:
                outside += 1
                continue
            if day in seen:
                duplicates += 1
            seen.add(day)
            result.daily[day] = result.daily.get(day, 0) + node.count
            result.nodes_total += node.count
            if node.restricted:
                restricted_nodes = True
                result.restricted_commits += node.count
    if outside:
        result.problems.append(
            f"{outside} commit record(s) fall outside {start} to {end} (UTC) and were not counted"
        )
    if duplicates:
        result.problems.append(f"{duplicates} repository record(s) repeat a day, which GitHub should not do")

    # ---- 3. verification ----------------------------------------------------------------
    private_evidence = bool(window.has_restricted) or bool(window.restricted) or restricted_nodes
    difference = window.total_commits - result.nodes_total
    if difference > 0:
        if private_evidence:
            result.unattributed = difference
            result.notes.append(
                f"{difference} commit(s) in {start} to {end} are reported by GitHub only as an aggregate "
                "(private or restricted activity) and are not drawn"
            )
        else:
            result.problems.append(
                f"GitHub reports {window.total_commits} commits for {start} to {end} but the daily records add up "
                f"to {result.nodes_total}, and there is no private-activity explanation"
            )
    elif difference < 0:
        result.problems.append(
            f"The daily records add up to {result.nodes_total} commits for {start} to {end}, more than "
            f"GitHub's own total of {window.total_commits}"
        )

    if listed < window.repositories and listed < max_repositories and not private_evidence:
        result.problems.append(
            f"GitHub reports {window.repositories} repositories with commits for {start} to {end} but returned {listed}"
        )
    elif listed > window.repositories:
        result.problems.append(
            f"GitHub returned {listed} repositories for {start} to {end} but reports only {window.repositories}"
        )
    return result


def summarize_connections(windows: Sequence[CommitWindow]) -> dict[str, Any]:
    """Describe what GitHub's per-repository connections looked like (counts only: no names, no identities).

    This is diagnostics for logs and the live check; nothing here influences what is drawn. It records how
    each connection's ``totalCount`` relates to what was returned, so a real run shows what the field counts:

    * ``commits``: totalCount equals the sum of the records' commitCount (what GitHub documents)
    * ``records``: totalCount equals the number of records
    * ``indistinguishable``: both are equal everywhere (every record held exactly one commit)
    * ``mixed``/``unknown``: anything else, or nothing to look at
    """
    connections = with_next_page = most_records = 0
    seen = {"commits": 0, "records": 0, "both": 0, "neither": 0, "missing": 0}
    for window in windows:
        for entry in window.entries:
            connections += 1
            with_next_page += bool(entry.has_next_page)
            records = len(entry.nodes)
            commits = sum(node.count for node in entry.nodes)
            most_records = max(most_records, records)
            total = entry.total_count
            if total is None:
                seen["missing"] += 1
            elif total == records and total == commits:
                seen["both"] += 1
            elif total == commits:
                seen["commits"] += 1
            elif total == records:
                seen["records"] += 1
            else:
                seen["neither"] += 1
    if seen["neither"] or (seen["commits"] and seen["records"]):
        meaning = "mixed"
    elif seen["commits"]:
        meaning = "commits"
    elif seen["records"]:
        meaning = "records"
    elif seen["both"]:
        meaning = "indistinguishable"
    else:
        meaning = "unknown"
    return {
        "connections": connections,
        "connections_with_next_page": with_next_page,
        "most_records_in_a_connection": most_records,
        "total_count_matches": seen,
        "total_count_means": meaning,
    }
