"""Validate and convert GraphQL responses into plain data."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from commit_rider.data.models import ContributionDay
from commit_rider.data.validation import parse_count, parse_date
from commit_rider.errors import APIResponseError, DataError, UserNotFoundError


# --------------------------------------------------------------------------- shared helpers
def _mapping(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise APIResponseError(f"Unexpected GitHub response: {where} is missing or not an object")
    return value


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise APIResponseError(f"Unexpected GitHub response: '{name}' is not a non-negative whole number")
    return value


def _optional_count(value: Any) -> int | None:
    return None if value is None or isinstance(value, bool) or not isinstance(value, int) or value < 0 else value


def parse_timestamp(value: Any) -> dt.datetime:
    """An ISO-8601 timestamp as an *aware* datetime. A timestamp without an offset is read as UTC."""
    if not isinstance(value, str):
        raise APIResponseError(f"Unexpected GitHub response: timestamp {value!r} is not a string")
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise APIResponseError(f"Unexpected GitHub response: {value!r} is not an ISO-8601 timestamp") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _collection(payload: Any) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    root = _mapping(payload, "the response")
    data = _mapping(root.get("data"), "'data'")
    user = data.get("user")
    if user is None:
        raise UserNotFoundError("GitHub reports that this user does not exist")
    user = _mapping(user, "'data.user'")
    return user, _mapping(user.get("contributionsCollection"), "'contributionsCollection'")


# ----------------------------------------------------------------------- contribution calendar
@dataclass(frozen=True)
class CalendarWindow:
    login: str
    days: list[ContributionDay]
    total: int
    restricted: int | None
    commit_total: int | None = None  # GitHub's totalCommitContributions for the same window


def parse_calendar_response(payload: Any) -> CalendarWindow:
    user, collection = _collection(payload)
    calendar = _mapping(collection.get("contributionCalendar"), "'contributionCalendar'")
    weeks = calendar.get("weeks")
    if not isinstance(weeks, list):
        raise APIResponseError("Unexpected GitHub response: 'weeks' is not a list")
    total = calendar.get("totalContributions")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise APIResponseError("Unexpected GitHub response: 'totalContributions' is not a count")

    days: list[ContributionDay] = []
    for week in weeks:
        week = _mapping(week, "a calendar week")
        entries = week.get("contributionDays")
        if not isinstance(entries, list):
            raise APIResponseError("Unexpected GitHub response: a week has no 'contributionDays'")
        for entry in entries:
            entry = _mapping(entry, "a contribution day")
            try:
                days.append(
                    ContributionDay(parse_date(entry.get("date")), parse_count(entry.get("contributionCount")))
                )
            except DataError as exc:
                raise APIResponseError(f"Unexpected GitHub response: {exc}") from None

    login = user.get("login")
    return CalendarWindow(
        login=login if isinstance(login, str) else "",
        days=days,
        total=total,
        restricted=_optional_count(collection.get("restrictedContributionsCount")),
        commit_total=_optional_count(collection.get("totalCommitContributions")),
    )


# -------------------------------------------------------------------------------- commit mode
@dataclass(frozen=True)
class CommitNode:
    """One day of commits in one repository (no repository identity is ever requested)."""

    occurred_at: dt.datetime  # timezone-aware
    count: int
    restricted: bool


@dataclass(frozen=True)
class RepoContributions:
    nodes: tuple[CommitNode, ...]
    total_count: int | None
    has_next_page: bool


@dataclass(frozen=True)
class CommitWindow:
    login: str
    total_commits: int  # totalCommitContributions
    repositories: int  # totalRepositoriesWithContributedCommits
    restricted: int | None  # restrictedContributionsCount (aggregate, all contribution types)
    has_restricted: bool | None  # hasAnyRestrictedContributions
    calendar_total: int | None  # contributionCalendar.totalContributions for the same window
    entries: tuple[RepoContributions, ...]


def parse_commit_response(payload: Any) -> CommitWindow:
    user, collection = _collection(payload)
    by_repo = collection.get("commitContributionsByRepository")
    if not isinstance(by_repo, list):
        raise APIResponseError("Unexpected GitHub response: 'commitContributionsByRepository' is not a list")

    entries = []
    for entry in by_repo:
        entry = _mapping(entry, "a repository entry")
        contributions = _mapping(entry.get("contributions"), "a repository's 'contributions'")
        raw_nodes = contributions.get("nodes")
        if not isinstance(raw_nodes, list):
            raise APIResponseError("Unexpected GitHub response: a repository's 'nodes' is not a list")
        nodes = []
        for node in raw_nodes:
            node = _mapping(node, "a commit contribution")
            nodes.append(
                CommitNode(
                    occurred_at=parse_timestamp(node.get("occurredAt")),
                    count=_count(node.get("commitCount"), "commitCount"),
                    restricted=node.get("isRestricted") is True,
                )
            )
        page_info = _mapping(contributions.get("pageInfo"), "a repository's 'pageInfo'")
        has_next = page_info.get("hasNextPage")
        if not isinstance(has_next, bool):
            raise APIResponseError("Unexpected GitHub response: 'hasNextPage' is not a boolean")
        entries.append(RepoContributions(tuple(nodes), _optional_count(contributions.get("totalCount")), has_next))

    calendar = collection.get("contributionCalendar")
    login = user.get("login")
    has_restricted = collection.get("hasAnyRestrictedContributions")
    return CommitWindow(
        login=login if isinstance(login, str) else "",
        total_commits=_count(collection.get("totalCommitContributions"), "totalCommitContributions"),
        repositories=_count(
            collection.get("totalRepositoriesWithContributedCommits"), "totalRepositoriesWithContributedCommits"
        ),
        restricted=_optional_count(collection.get("restrictedContributionsCount")),
        has_restricted=has_restricted if isinstance(has_restricted, bool) else None,
        calendar_total=_optional_count(calendar.get("totalContributions")) if isinstance(calendar, Mapping) else None,
        entries=tuple(entries),
    )
