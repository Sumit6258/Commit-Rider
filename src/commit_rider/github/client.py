"""GitHub GraphQL client: authentication, bounded retries, error mapping.

The HTTP layer is a plain callable (``transport``) so tests never touch the network. The
default transport uses only the standard library (``urllib``), so the package needs no HTTP
dependency. The token lives only in the request header: it is never logged, never put in
an exception message and never stored on disk.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
import random
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from commit_rider import __version__
from commit_rider.data.models import ContributionDay, ContributionSeries
from commit_rider.data.normalization import normalize_series
from commit_rider.data.validation import validate_username
from commit_rider.config.defaults import DEFAULT_MAX_REPOSITORIES, MAX_REPOSITORIES, MIN_REPOSITORIES
from commit_rider.errors import (
    APIResponseError,
    AuthenticationError,
    ConfigError,
    GitHubError,
    IncompleteDataError,
    InconsistentDataError,
    MissingTokenError,
    NetworkError,
    RateLimitError,
    UserNotFoundError,
)
from commit_rider.github.commits import WindowAggregate, aggregate_commit_window, summarize_connections
from commit_rider.github.graphql import (
    COMMIT_WINDOW_DAYS,
    COMMITS_QUERY,
    CONTRIBUTIONS_QUERY,
    GRAPHQL_ENDPOINT,
    build_commit_variables,
    build_variables,
    windows,
)
from commit_rider.github.parser import CommitWindow, parse_calendar_response, parse_commit_response

log = logging.getLogger("commit_rider")
MAX_RETRY_AFTER = 60.0
MAX_COMMIT_REQUESTS = 200  # hard bound on requests for one commit-mode fetch (window splitting)


@dataclass(frozen=True)
class TransportResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


Transport = Callable[[str, Mapping[str, str], bytes, float], TransportResponse]


def urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> TransportResponse:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (https enforced)
            return TransportResponse(response.status, {k.lower(): v for k, v in response.headers.items()}, response.read())
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:  # noqa: BLE001
            payload = b""
        return TransportResponse(exc.code, {k.lower(): v for k, v in exc.headers.items()}, payload)
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise NetworkError(f"Could not reach GitHub ({type(reason).__name__}: {reason})") from None


class GitHubClient:
    def __init__(
        self,
        token: str | None,
        *,
        endpoint: str = GRAPHQL_ENDPOINT,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        backoff_cap: float = 16.0,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        strict: bool | None = None,
        commit_window_days: int = COMMIT_WINDOW_DAYS,
        max_requests: int = MAX_COMMIT_REQUESTS,
    ) -> None:
        if not token or not token.strip():
            raise MissingTokenError(
                "GitHub's GraphQL API requires an access token, even for public data. "
                "Set GITHUB_TOKEN (or COMMIT_RIDER_TOKEN), or use --source demo for an offline preview."
            )
        if not endpoint.lower().startswith("https://"):
            raise ConfigError("The GitHub endpoint must use HTTPS")
        if timeout <= 0 or max_retries < 0:
            raise ConfigError("timeout must be positive and max_retries must not be negative")
        if not 1 <= commit_window_days <= 365 or max_requests < 1:
            raise ConfigError("commit_window_days must be 1-365 and max_requests at least 1")
        self._token = token.strip()
        self.endpoint = endpoint
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._transport = transport or urllib_transport
        self._sleep = sleep
        self._rng = rng or random.Random()
        # strict=True rejects data that fails verification; False only warns; None means "the
        # mode's default": calendar mode warns (as in v1.0.0), commit mode rejects.
        self.strict = strict
        self.commit_window_days = commit_window_days
        self.max_requests = max_requests
        # What the last fetch_commits() saw (counts only, no repository identity): see summarize_connections().
        self.last_commit_diagnostics: dict[str, Any] = {}

    def __repr__(self) -> str:  # never reveal the token
        return f"GitHubClient(endpoint={self.endpoint!r}, token=***)"

    # ------------------------------------------------------------------ HTTP -----
    def _backoff(self, attempt: int) -> float:
        delay = min(self.backoff_cap, self.backoff_base * (2**attempt))
        return delay + self._rng.uniform(0, 0.25 * delay)

    def _post(self, query: str, variables: Mapping[str, Any]) -> Mapping[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"commit-rider/{__version__}",
        }
        body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        last_error: GitHubError | None = None
        for attempt in range(self.max_retries + 1):
            wait: float | None = None
            try:
                response = self._transport(self.endpoint, headers, body, self.timeout)
                return self._interpret(response)
            except NetworkError as exc:
                last_error, wait = exc, self._backoff(attempt)
            except _Retry as retry:
                last_error = retry.error
                wait = retry.delay if retry.delay is not None else self._backoff(attempt)
            if attempt < self.max_retries:
                log.warning("GitHub request failed (%s); retrying in %.1fs (%d/%d)", last_error, wait, attempt + 1, self.max_retries)
                self._sleep(wait)
        assert last_error is not None
        raise last_error

    def _interpret(self, response: TransportResponse) -> Mapping[str, Any]:
        status = response.status
        text = response.body.decode("utf-8", errors="replace")
        if status == 401:
            raise AuthenticationError(
                "GitHub rejected the token (HTTP 401). Check that the secret is set, has not "
                "expired and was not revoked."
            )
        if status in (403, 429):
            remaining = response.headers.get("x-ratelimit-remaining")
            retry_after = _number(response.headers.get("retry-after"))
            lowered = text.lower()
            if status == 429 or remaining == "0" or "rate limit" in lowered or retry_after is not None:
                reset = _number(response.headers.get("x-ratelimit-reset"))
                reset_at = dt.datetime.fromtimestamp(reset, dt.timezone.utc) if reset else None
                error = RateLimitError(
                    "GitHub rate limit reached"
                    + (f"; it resets at {reset_at:%Y-%m-%d %H:%M} UTC" if reset_at else "")
                    + ". Try again later.",
                    reset_at,
                )
                if retry_after is not None and retry_after <= MAX_RETRY_AFTER:
                    raise _Retry(error, retry_after)
                raise error
            raise AuthenticationError(
                "GitHub refused the request (HTTP 403). The token lacks permission; see docs/installation.md."
            )
        if status >= 500:
            raise _Retry(NetworkError(f"GitHub is temporarily unavailable (HTTP {status})"))
        if status != 200:
            raise APIResponseError(f"Unexpected HTTP status {status} from GitHub")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            raise APIResponseError("GitHub returned a response that is not valid JSON") from None
        if not isinstance(payload, Mapping):
            raise APIResponseError("GitHub returned an unexpected JSON document")
        errors = payload.get("errors")
        if errors:
            self._raise_graphql_errors(errors)
        return payload

    @staticmethod
    def _raise_graphql_errors(errors: Any) -> None:
        items = errors if isinstance(errors, list) else [errors]
        types = {str(e.get("type", "")) for e in items if isinstance(e, Mapping)}
        messages = "; ".join(str(e.get("message", e)) for e in items[:3] if isinstance(e, Mapping))[:300]
        if "NOT_FOUND" in types:
            raise UserNotFoundError("GitHub reports that this user does not exist")
        if "RATE_LIMITED" in types:
            raise RateLimitError("GitHub GraphQL rate limit reached. Try again later.")
        if types & {"FORBIDDEN", "INSUFFICIENT_SCOPES"}:
            raise AuthenticationError(f"The token is not allowed to read this data: {messages}")
        raise APIResponseError(f"GitHub returned an error: {messages or 'unknown error'}")

    # ------------------------------------------------------------- verification ---
    def _strict_for(self, default: bool) -> bool:
        return default if self.strict is None else self.strict

    @staticmethod
    def _check_login(returned: str, requested: str) -> None:
        if returned and returned.lower() != requested.lower():
            raise InconsistentDataError(
                f"GitHub returned data for the user {returned!r}, but {requested!r} was requested"
            )

    @staticmethod
    def _settle(problems: list[str], strict: bool) -> str:
        """Reject (strict) or warn about verification problems; returns the verification label."""
        if not problems:
            return "verified"
        if strict:
            more = f" (and {len(problems) - 3} more)" if len(problems) > 3 else ""
            raise InconsistentDataError(
                "The data from GitHub failed verification, so no animation was made: "
                + "; ".join(problems[:3])
                + more
                + ". To proceed anyway, clearly marked as unverified, set allow-unverified (CLI: --allow-unverified)."
            )
        for problem in problems:
            log.warning("%s", problem)
        return "unverified"

    # ------------------------------------------------------------- public API -----
    def fetch_contributions(
        self, username: str, start: dt.date, end: dt.date, include_private: bool = False
    ) -> ContributionSeries:
        """Daily counts from GitHub's contribution calendar (what the profile graph shows)."""
        login = validate_username(username)
        if start > end:
            raise ConfigError(f"Start date {start} is after end date {end}")
        strict = self._strict_for(False)
        days: list[ContributionDay] = []
        reported = 0
        commit_total: int | None = 0
        restricted: int | None = None
        canonical = login
        problems: list[str] = []
        notes: list[str] = []
        for first, last in windows(start, end):
            payload = self._post(CONTRIBUTIONS_QUERY, build_variables(login, first, last))
            window = parse_calendar_response(payload)
            self._check_login(window.login, login)
            canonical = window.login or canonical
            in_range = [d for d in window.days if first <= d.date <= last]
            outside = len(window.days) - len(in_range)
            days.extend(in_range)
            reported += window.total
            if window.restricted is not None:
                restricted = (restricted or 0) + window.restricted
            commit_total = None if (commit_total is None or window.commit_total is None) else commit_total + window.commit_total
            # GitHub's total must match the daily counts for the requested period. Some calendars come
            # padded to whole weeks; then the total may cover the padding, which is accepted only if
            # *every* returned day accounts for it (nothing missing, nothing extra).
            sum_in = sum(d.count for d in in_range)
            sum_all = sum(d.count for d in window.days)
            if window.total != sum_in:
                if outside and window.total == sum_all:
                    notes.append(
                        f"GitHub's calendar for {first} to {last} was padded with {outside} day(s) outside the "
                        "range; its total includes them, and they are not drawn"
                    )
                else:
                    problems.append(f"Daily counts sum to {sum_in} but GitHub reports {window.total} in total for this range")
        series = normalize_series(
            days,
            start=start,
            end=end,
            source="github",
            username=canonical,
            reported_total=reported,
            restricted=restricted if include_private else None,
        )
        if series.filled_days:
            problems.insert(0, f"GitHub returned no entry for {series.filled_days} day(s) in the range; they are shown as zero")
        verification = self._settle(problems, strict)
        if series.total != reported and verification == "verified":
            log.info("The calendar total (%d) includes days outside the ridden range", reported)
        return dataclasses.replace(
            series,
            activity="contributions",
            contributions_total=reported,
            commits_total=commit_total,
            verification=verification,
            notes=tuple(notes),
        )

    def fetch_commits(
        self,
        username: str,
        start: dt.date,
        end: dt.date,
        include_private: bool = False,
        *,
        max_repositories: int = DEFAULT_MAX_REPOSITORIES,
    ) -> ContributionSeries:
        """Daily *commit* counts, summed across repositories (issues, pull requests and reviews excluded).

        GitHub offers the per-day commit numbers only as ``commitContributionsByRepository``: one
        connection per repository, one node per day. A cursor cannot be aimed at one repository's
        connection, so instead of paging, the time window is *shrunk* whenever the answer is not
        provably complete (more repositories than ``max_repositories``, or a repository with more
        than one page of days) and the halves are fetched separately, down to a single day. A
        single day that is still incomplete is an error, and the number of requests is bounded.
        """
        login = validate_username(username)
        if start > end:
            raise ConfigError(f"Start date {start} is after end date {end}")
        if not MIN_REPOSITORIES <= max_repositories <= MAX_REPOSITORIES:
            raise ConfigError(f"max_repositories must be between {MIN_REPOSITORIES} and {MAX_REPOSITORIES}")
        strict = self._strict_for(True)
        budget = [self.max_requests]
        leaves: list[_CommitLeaf] = []
        for first, last in windows(start, end, self.commit_window_days):
            leaves.extend(self._commit_window(login, first, last, max_repositories, budget))

        daily: dict[dt.date, int] = {}
        problems: list[str] = []
        notes: list[str] = []
        api_commits = unattributed = 0
        calendar_total: int | None = 0
        restricted: int | None = None
        canonical = login
        for leaf in leaves:
            canonical = leaf.window.login or canonical
            for day, count in leaf.aggregate.daily.items():
                daily[day] = daily.get(day, 0) + count
            api_commits += leaf.window.total_commits
            unattributed += leaf.aggregate.unattributed
            problems.extend(leaf.aggregate.problems)
            notes.extend(leaf.aggregate.notes)
            if leaf.window.restricted is not None:
                restricted = (restricted or 0) + leaf.window.restricted
            calendar_total = (
                None if (calendar_total is None or leaf.window.calendar_total is None)
                else calendar_total + leaf.window.calendar_total
            )
        verification = self._settle(problems, strict)
        if verification == "verified" and unattributed:
            verification = "partial"
        used = self.max_requests - budget[0]
        self.last_commit_diagnostics = {
            "requests": used,
            "windows": len(leaves),
            "windows_split": used - len(leaves),
            "repositories_listed_most": max((len(leaf.window.entries) for leaf in leaves), default=0),
            "repositories_reported_most": max((leaf.window.repositories for leaf in leaves), default=0),
            **summarize_connections([leaf.window for leaf in leaves]),
        }
        log.info("Commit data: %s", self.last_commit_diagnostics)
        days = []
        cursor = start
        while cursor <= end:
            days.append(ContributionDay(cursor, daily.get(cursor, 0)))  # a day with no commits is a real zero
            cursor += dt.timedelta(days=1)
        if len(leaves) > 1:
            notes.append(f"Fetched in {len(leaves)} verified windows (each checked against GitHub's own totals)")
        return ContributionSeries(
            days=tuple(days),
            username=canonical,
            source="github",
            reported_total=api_commits,
            restricted=restricted if include_private else None,
            filled_days=0,
            activity="commits",
            contributions_total=calendar_total,
            commits_total=api_commits,
            unattributed=unattributed,
            repositories=leaves[0].window.repositories if len(leaves) == 1 else None,
            verification=verification,
            notes=tuple(notes),
        )

    def _commit_window(
        self, login: str, first: dt.date, last: dt.date, max_repositories: int, budget: list[int]
    ) -> list[_CommitLeaf]:
        if budget[0] <= 0:
            raise IncompleteDataError(
                f"More than {self.max_requests} requests would be needed to retrieve the commit history "
                "completely, so it was not drawn. Use a shorter date range."
            )
        budget[0] -= 1
        payload = self._post(COMMITS_QUERY, build_commit_variables(login, first, last, max_repositories))
        window = parse_commit_response(payload)
        self._check_login(window.login, login)
        aggregate = aggregate_commit_window(window, first, last, max_repositories)
        if aggregate.incomplete is None:
            return [_CommitLeaf(first, last, window, aggregate)]
        if first == last:
            raise IncompleteDataError(
                f"GitHub's commit data for the single day {first} cannot be retrieved completely "
                f"({aggregate.incomplete}). It was not drawn rather than drawn incompletely."
            )
        log.info("Commit data for %s to %s is not complete (%s); splitting the window", first, last, aggregate.incomplete)
        middle = first + dt.timedelta(days=(last - first).days // 2)
        return self._commit_window(login, first, middle, max_repositories, budget) + self._commit_window(
            login, middle + dt.timedelta(days=1), last, max_repositories, budget
        )


@dataclass(frozen=True)
class _CommitLeaf:
    """One window whose answer was provably complete."""

    first: dt.date
    last: dt.date
    window: CommitWindow
    aggregate: WindowAggregate


class _Retry(Exception):
    """Internal: a retryable failure, optionally with a server-requested delay."""

    def __init__(self, error: GitHubError, delay: float | None = None) -> None:
        super().__init__(str(error))
        self.error = error
        self.delay = delay


def _number(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None
