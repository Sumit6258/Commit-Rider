"""Commit-only mode: aggregate daily commit counts across repositories and verify them.

This module is pure logic (no HTTP) so every rule can be tested exhaustively.

Rules, in order:

1. **Completeness first.** If GitHub's answer was cut short (more repositories than were returned,
   or a repository with more daily records than fit in one page) the window is reported as
   ``incomplete``; the caller shrinks the window and asks again. Nothing is guessed.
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
from dataclasses import dataclass, field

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
        if entry.has_next_page or (entry.total_count is not None and entry.total_count > len(entry.nodes)):
            result.incomplete = "a repository has more daily commit records than fit in one response page"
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
