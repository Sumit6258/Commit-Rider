"""An in-memory GitHub GraphQL server for tests (a ``transport`` for GitHubClient).

It holds *ground truth* for one user (commits per repository per day, other contributions per day)
and answers the two queries Commit Rider sends the way GitHub does, including the awkward parts:
per-repository page limits (``contributions(first: 100)``), the ``maxRepositories`` cap, private
repositories whose daily records are hidden but still counted in the totals, restricted nodes,
timezone-offset timestamps and calendars padded to whole weeks. Knobs let a test corrupt a total or
the login to exercise the verification rules.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass

from commit_rider.github.client import GitHubClient, TransportResponse

TOKEN = "ghp_FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE0123"

# What a repository's ``contributions { totalCount }`` counts. GitHub's schema documents it as "the total
# count of commits across days and repositories in the connection" (NOT the number of daily records), so
# a single daily record of 150 commits comes with totalCount 150 and one node. v1.1.0 wrongly assumed
# "nodes"; the whole suite now runs with the documented behaviour, and the commit-mode client tests run a
# second time with "nodes" to prove the result does not depend on that interpretation.
DEFAULT_CONNECTION_TOTAL = "commits"


@dataclass
class Repo:
    commits: dict[dt.date, int]
    private: bool = False


def daterange(first: dt.date, last: dt.date):
    cursor = first
    while cursor <= last:
        yield cursor
        cursor += dt.timedelta(days=1)


class FakeGitHub:
    def __init__(
        self,
        repos=(),
        other: dict[dt.date, int] | None = None,
        *,
        login: str = "octocat",
        returned_login: str | None = None,
        private_visible: bool = False,  # private repositories' daily records are visible to the viewer
        restricted_nodes: bool = False,  # ...and flagged isRestricted
        private_in_totals: bool = True,  # hidden private commits are counted in totalCommitContributions
        private_in_calendar: bool = True,  # ...and in the contribution calendar
        hidden_repos_in_total: bool = True,  # ...and in totalRepositoriesWithContributedCommits
        restricted_extra: int = 0,  # restrictedContributionsCount beyond hidden commits
        max_nodes: int = 100,  # contributions(first: 100)
        tz_offset_hours: int = 0,  # represent occurredAt in another timezone (same instant)
        commit_total_delta: int = 0,  # corrupt totalCommitContributions
        calendar_total_delta: int = 0,  # corrupt totalContributions
        duplicate_nodes: bool = False,  # repeat a node
        pad_weeks: bool = False,  # the calendar comes padded to whole weeks
        total_covers_padding: bool = False,  # ...and its total covers the padding too
        drop_days=(),  # calendar days GitHub "forgets" to return
        connection_total: str | None = None,  # what contributions.totalCount counts: "commits" | "nodes"
    ) -> None:
        self.connection_total = connection_total or DEFAULT_CONNECTION_TOTAL
        if self.connection_total not in ("commits", "nodes"):
            raise ValueError("connection_total must be 'commits' or 'nodes'")
        self.repos = list(repos)
        self.other = dict(other or {})
        self.login = login
        self.returned_login = returned_login
        self.private_visible = private_visible
        self.restricted_nodes = restricted_nodes
        self.private_in_totals = private_in_totals
        self.private_in_calendar = private_in_calendar
        self.hidden_repos_in_total = hidden_repos_in_total
        self.restricted_extra = restricted_extra
        self.max_nodes = max_nodes
        self.tz_offset_hours = tz_offset_hours
        self.commit_total_delta = commit_total_delta
        self.calendar_total_delta = calendar_total_delta
        self.duplicate_nodes = duplicate_nodes
        self.pad_weeks = pad_weeks
        self.total_covers_padding = total_covers_padding
        self.drop_days = set(drop_days)
        self.calls: list[dict] = []

    # ------------------------------------------------------------------ ground truth helpers
    def _visible(self, repo: Repo) -> bool:
        return (not repo.private) or self.private_visible

    @staticmethod
    def _in_window(repo: Repo, start: dt.date, end: dt.date) -> dict[dt.date, int]:
        return {d: n for d, n in repo.commits.items() if start <= d <= end and n > 0}

    def commits_on(self, day: dt.date, include_hidden: bool = True) -> int:
        return sum(
            r.commits.get(day, 0) for r in self.repos if self._visible(r) or (include_hidden and self.private_in_calendar)
        )

    def truth_commits(self, start: dt.date, end: dt.date, visible_only: bool = True) -> dict[dt.date, int]:
        """Ground-truth commits per day the viewer can see (the answer a correct client must produce)."""
        out = {d: 0 for d in daterange(start, end)}
        for repo in self.repos:
            if visible_only and not self._visible(repo):
                continue
            for day, n in self._in_window(repo, start, end).items():
                out[day] += n
        return out

    def truth_contributions(self, start: dt.date, end: dt.date) -> dict[dt.date, int]:
        out = {d: self.day_contributions(d) for d in daterange(start, end)}
        return out

    def day_contributions(self, day: dt.date) -> int:
        return self.commits_on(day) + self.other.get(day, 0)

    def stamp(self, day: dt.date) -> str:
        if self.tz_offset_hours == 0:
            return f"{day.isoformat()}T00:00:00Z"
        utc_midnight = dt.datetime.combine(day, dt.time(0), tzinfo=dt.timezone.utc)
        return utc_midnight.astimezone(dt.timezone(dt.timedelta(hours=self.tz_offset_hours))).isoformat()

    # ------------------------------------------------------------------------- the "server"
    def __call__(self, url, headers, body, timeout) -> TransportResponse:
        payload = json.loads(body)
        query, variables = payload["query"], payload["variables"]
        kind = "commits" if "commitContributionsByRepository" in query else "calendar"
        self.calls.append({"kind": kind, "variables": dict(variables), "query": query, "headers": dict(headers)})
        if variables["login"].lower() != self.login.lower():
            return self._ok({"data": {"user": None}, "errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a User"}]})
        start = dt.date.fromisoformat(variables["from"][:10])
        end = dt.date.fromisoformat(variables["to"][:10])
        common = self._totals(start, end)
        if kind == "commits":
            collection = {**common, **self._commit_part(start, end, int(variables["maxRepositories"]))}
        else:
            collection = {**common, **self._calendar_part(start, end)}
        user = {"login": self.returned_login or self.login, "contributionsCollection": collection}
        return self._ok({"data": {"user": user}})

    @staticmethod
    def _ok(payload) -> TransportResponse:
        return TransportResponse(200, {}, json.dumps(payload).encode())

    def _totals(self, start: dt.date, end: dt.date) -> dict:
        visible = sum(sum(self._in_window(r, start, end).values()) for r in self.repos if self._visible(r))
        hidden = sum(sum(self._in_window(r, start, end).values()) for r in self.repos if not self._visible(r))
        restricted = (hidden if self.private_in_totals else 0) + self.restricted_extra
        return {
            "totalCommitContributions": visible + (hidden if self.private_in_totals else 0) + self.commit_total_delta,
            "restrictedContributionsCount": restricted,
            "hasAnyRestrictedContributions": restricted > 0,
        }

    def _commit_part(self, start: dt.date, end: dt.date, max_repositories: int) -> dict:
        windowed = [(i, r, self._in_window(r, start, end)) for i, r in enumerate(self.repos)]
        visible = [(i, r, c) for i, r, c in windowed if c and self._visible(r)]
        hidden = [(i, r, c) for i, r, c in windowed if c and not self._visible(r)]
        visible.sort(key=lambda t: (-sum(t[2].values()), t[0]))
        entries = []
        for index, repo, commits in visible[:max_repositories]:
            nodes = [
                {"occurredAt": self.stamp(day), "commitCount": commits[day], "isRestricted": bool(repo.private and self.restricted_nodes)}
                for day in sorted(commits)
            ]
            if self.duplicate_nodes and nodes:
                nodes.append(dict(nodes[0]))
            page = nodes[: self.max_nodes]
            total = sum(n["commitCount"] for n in nodes) if self.connection_total == "commits" else len(nodes)
            entries.append(
                {"contributions": {"totalCount": total, "nodes": page,
                                   "pageInfo": {"hasNextPage": len(nodes) > len(page), "endCursor": f"cursor-{index}-{len(page)}"}}}
            )
        repositories = len(visible) + (len(hidden) if self.hidden_repos_in_total else 0)
        calendar_total = sum(self.day_contributions(d) for d in daterange(start, end)) + self.calendar_total_delta
        return {
            "totalRepositoriesWithContributedCommits": repositories,
            "contributionCalendar": {"totalContributions": calendar_total},
            "commitContributionsByRepository": entries,
        }

    def _calendar_part(self, start: dt.date, end: dt.date) -> dict:
        first, last = start, end
        if self.pad_weeks:  # whole Sunday..Saturday weeks
            first -= dt.timedelta(days=(first.weekday() + 1) % 7)
            last += dt.timedelta(days=(5 - last.weekday()) % 7)
        days = [d for d in daterange(first, last) if d not in self.drop_days]
        entries = [{"date": d.isoformat(), "contributionCount": self.day_contributions(d)} for d in days]
        weeks = [{"contributionDays": entries[i : i + 7]} for i in range(0, len(entries), 7)]
        in_range = sum(self.day_contributions(d) for d in days if start <= d <= end)
        everything = sum(e["contributionCount"] for e in entries)
        total = (everything if (self.pad_weeks and self.total_covers_padding) else in_range) + self.calendar_total_delta
        return {"contributionCalendar": {"totalContributions": total, "weeks": weeks}}

    # ----------------------------------------------------------------------------- helpers
    def client(self, **kwargs) -> GitHubClient:
        kwargs.setdefault("sleep", lambda seconds: None)
        return GitHubClient(TOKEN, transport=self, **kwargs)

    def calls_of(self, kind: str) -> list[dict]:
        return [c for c in self.calls if c["kind"] == kind]


JAN_2_2026 = dt.date(2026, 1, 2)


def january_2_2026(**kwargs) -> FakeGitHub:
    """A MODEL (not a recording) of the account state that made v1.1.0 fail on the real API.

    On 2026-01-02 one repository has a single daily record of 150 commits and another has 3, so GitHub
    reports ``totalCount`` = commits next to ``len(nodes)`` = 1 for the first repository. Around it:
    ordinary days, a day with only issues/reviews (so the two modes differ) and a long quiet stretch.
    """
    big = Repo({dt.date(2026, 1, 1): 1, JAN_2_2026: 150, dt.date(2026, 1, 5): 12, dt.date(2026, 2, 10): 7, dt.date(2026, 3, 3): 2})
    small = Repo({JAN_2_2026: 3, dt.date(2026, 1, 20): 4, dt.date(2026, 2, 11): 1})
    other = {JAN_2_2026: 4, dt.date(2026, 1, 8): 2, dt.date(2026, 2, 14): 5}
    return FakeGitHub([big, small], other, **kwargs)
