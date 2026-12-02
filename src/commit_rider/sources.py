"""Turn a data request (GitHub, demo data or a JSON file) into a ContributionSeries."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from commit_rider.config import defaults as d
from commit_rider.data.demo import DEMO_END, generate_demo_series
from commit_rider.data.models import ContributionSeries
from commit_rider.data.normalization import normalize_series
from commit_rider.data.validation import parse_activity_mode, parse_contribution_json, validate_username
from commit_rider.errors import ConfigError, DataError
from commit_rider.github.client import GitHubClient

SOURCES = ("github", "demo", "json")
TOKEN_ENV_VARS = ("COMMIT_RIDER_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")


@dataclass(frozen=True)
class DataRequest:
    """What data to ride.

    ``source`` picks the data *provider* (github, demo, json). ``activity_mode`` picks *what
    GitHub activity is measured* when the provider is github: ``contributions`` (GitHub's
    contribution graph: commits, issues, pull requests, reviews...) or ``commits`` (daily commit
    counts only). They are independent settings.
    """

    source: str = "github"
    username: str | None = None
    token: str | None = None
    input_json: Path | None = None
    days: int | None = None
    start: dt.date | None = None
    end: dt.date | None = None
    include_private: bool = False
    activity_mode: str = d.DEFAULT_ACTIVITY_MODE
    max_repositories: int = d.DEFAULT_MAX_REPOSITORIES
    allow_unverified: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "activity_mode", parse_activity_mode(self.activity_mode))
        if isinstance(self.max_repositories, bool) or not isinstance(self.max_repositories, int) or not (
            d.MIN_REPOSITORIES <= self.max_repositories <= d.MAX_REPOSITORIES
        ):
            raise ConfigError(
                f"max-repositories must be a whole number from {d.MIN_REPOSITORIES} to {d.MAX_REPOSITORIES}, "
                f"got {self.max_repositories!r}"
            )


def resolve_token(env: Mapping[str, str], names: tuple[str, ...] = TOKEN_ENV_VARS) -> str | None:
    for name in names:
        value = env.get(name, "").strip()
        if value:
            return value
    return None


def today_utc() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def resolve_range(request: DataRequest, today: dt.date, default_end: dt.date | None = None) -> tuple[dt.date, dt.date]:
    end = request.end or default_end or today
    if request.start is not None:
        start = request.start
    else:
        days = request.days if request.days is not None else d.DEFAULT_DAYS
        if not d.MIN_DAYS <= days <= d.MAX_DAYS:
            raise ConfigError(f"days must be between {d.MIN_DAYS} and {d.MAX_DAYS}, got {days}")
        start = end - dt.timedelta(days=days - 1)
    if start > end:
        raise ConfigError(f"The start date {start} is after the end date {end}")
    length = (end - start).days + 1
    if not d.MIN_DAYS <= length <= d.MAX_DAYS:
        raise ConfigError(f"The date range covers {length} days; it must be {d.MIN_DAYS} to {d.MAX_DAYS}")
    return start, end


def load_series(
    request: DataRequest, *, today: dt.date | None = None, client: GitHubClient | None = None
) -> ContributionSeries:
    if request.source not in SOURCES:
        raise ConfigError(f"source must be one of {', '.join(SOURCES)}")
    today = today or today_utc()
    if request.source != "github" and request.activity_mode != d.DEFAULT_ACTIVITY_MODE:
        raise ConfigError(
            f"activity-mode '{request.activity_mode}' needs source 'github': demo and JSON counts are used exactly "
            "as given and have no commit/contribution distinction"
        )

    if request.source == "demo":
        start, end = resolve_range(request, today, default_end=DEMO_END)
        return generate_demo_series(days=(end - start).days + 1, end=end)

    if request.source == "json":
        if request.input_json is None:
            raise ConfigError("--input-json is required when the source is 'json'")
        try:
            text = Path(request.input_json).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise DataError(f"Cannot read {request.input_json}: {exc}") from None
        days = parse_contribution_json(text)
        if request.start or request.end:
            return normalize_series(days, start=request.start, end=request.end, source="json")
        series = normalize_series(days, source="json")
        if request.days is not None and request.days < len(series):
            if request.days < d.MIN_DAYS:
                raise ConfigError(f"days must be at least {d.MIN_DAYS}")
            series = normalize_series(list(series.days[-request.days :]), source="json")
        return series

    # GitHub
    if not request.username:
        raise ConfigError("A GitHub username is required (--username). Use --source demo for sample data.")
    username = validate_username(request.username)
    start, end = resolve_range(request, today)
    if client is None:
        # Strict unless the user explicitly allowed unverified totals. Set after construction (not as a
        # constructor argument) so that injected or patched client classes keep working. There is no
        # demo fallback anywhere on this path: a failure is an error, never synthetic data.
        client = GitHubClient(request.token)
        client.strict = not request.allow_unverified
    if request.activity_mode == "commits":
        return client.fetch_commits(
            username, start, end, include_private=request.include_private, max_repositories=request.max_repositories
        )
    return client.fetch_contributions(username, start, end, include_private=request.include_private)
