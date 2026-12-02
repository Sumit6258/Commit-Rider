"""Plain data containers shared by every stage of the pipeline."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


@dataclass(frozen=True, order=True)
class ContributionDay:
    """Contributions made on one calendar day (UTC date)."""

    date: dt.date
    count: int


@dataclass(frozen=True)
class ContributionSeries:
    """A contiguous, chronological run of days.

    ``restricted`` is GitHub's *aggregate* count of contributions the viewer is not
    allowed to see per day (private repositories). It is never spread over days.

    ``activity`` says what each daily count measures. ``verification`` says whether the daily
    counts were checked against GitHub's own totals: ``verified`` (they add up exactly),
    ``partial`` (they add up except for ``unattributed`` private activity that GitHub only
    reports as an aggregate), ``unverified`` (a mismatch was explicitly allowed) or
    ``not-applicable`` (demo and JSON data have no official total).
    """

    days: tuple[ContributionDay, ...]
    username: str | None = None
    source: str = "unknown"
    reported_total: int | None = None
    restricted: int | None = None
    filled_days: int = 0
    # ---- provenance (what the counts mean, and how far they could be checked) ----
    activity: str = "contributions"  # "contributions" (GitHub's calendar) or "commits"
    contributions_total: int | None = None  # GitHub's calendar total for the same period, if known
    commits_total: int | None = None  # GitHub's totalCommitContributions for the same period, if known
    unattributed: int = 0  # counted by GitHub but only available as an aggregate (private/restricted)
    repositories: int | None = None  # repositories with contributed commits (commits mode, one request)
    verification: str = "not-applicable"  # verified | partial | unverified | not-applicable
    notes: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.days)

    @property
    def counts(self) -> list[int]:
        return [day.count for day in self.days]

    @property
    def start(self) -> dt.date:
        return self.days[0].date

    @property
    def end(self) -> dt.date:
        return self.days[-1].date

    @property
    def total(self) -> int:
        return sum(day.count for day in self.days)
