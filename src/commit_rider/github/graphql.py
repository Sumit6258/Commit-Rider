"""The GraphQL queries and date-window helpers.

Only aggregate data is requested. For the contribution calendar: per-day counts, the calendar
total, the aggregate count of contributions the viewer cannot see per day, and the official
commit total. For commit-only mode: the same totals plus, per repository, the *daily commit
counts* (``occurredAt`` and ``commitCount``). Repository names, URLs, commit messages and any other
repository detail are never requested, so none can leak into an animation or a log.
"""

from __future__ import annotations

import datetime as dt

GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
# contributionsCollection spans at most one year per request; longer ranges are chunked.
MAX_WINDOW_DAYS = 365
# Commit mode: each repository's nested connection holds one node per day, so a window of at most
# this many days always fits in one page of COMMIT_NODES_PER_PAGE nodes per repository.
COMMIT_WINDOW_DAYS = 90
COMMIT_NODES_PER_PAGE = 100

CONTRIBUTIONS_QUERY = """
query CommitRiderContributions($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    login
    contributionsCollection(from: $from, to: $to) {
      restrictedContributionsCount
      hasAnyRestrictedContributions
      totalCommitContributions
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
""".strip()

COMMITS_QUERY = f"""
query CommitRiderCommits($login: String!, $from: DateTime!, $to: DateTime!, $maxRepositories: Int!) {{
  user(login: $login) {{
    login
    contributionsCollection(from: $from, to: $to) {{
      totalCommitContributions
      totalRepositoriesWithContributedCommits
      restrictedContributionsCount
      hasAnyRestrictedContributions
      contributionCalendar {{
        totalContributions
      }}
      commitContributionsByRepository(maxRepositories: $maxRepositories) {{
        contributions(first: {COMMIT_NODES_PER_PAGE}) {{
          totalCount
          pageInfo {{
            hasNextPage
            endCursor
          }}
          nodes {{
            occurredAt
            commitCount
            isRestricted
          }}
        }}
      }}
    }}
  }}
}}
""".strip()


def windows(start: dt.date, end: dt.date, size: int = MAX_WINDOW_DAYS) -> list[tuple[dt.date, dt.date]]:
    """Split ``[start, end]`` (inclusive) into consecutive windows of at most ``size`` days."""
    if start > end:
        raise ValueError("start must not be after end")
    out = []
    cursor = start
    while cursor <= end:
        last = min(end, cursor + dt.timedelta(days=size - 1))
        out.append((cursor, last))
        cursor = last + dt.timedelta(days=1)
    return out


def build_variables(login: str, start: dt.date, end: dt.date) -> dict[str, str]:
    """UTC day boundaries: from 00:00:00Z on ``start`` to 23:59:59Z on ``end``."""
    return {
        "login": login,
        "from": f"{start.isoformat()}T00:00:00Z",
        "to": f"{end.isoformat()}T23:59:59Z",
    }


def build_commit_variables(
    login: str, start: dt.date, end: dt.date, max_repositories: int
) -> dict[str, str | int]:
    return {**build_variables(login, start, end), "maxRepositories": max_repositories}
