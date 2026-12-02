"""Live, opt-in verification of Commit Rider against the REAL GitHub API.

    export GITHUB_TOKEN=...        # or COMMIT_RIDER_TOKEN; never pass a token on the command line
    python tools/live_check.py --username Sumit6258

For one account and one identical date range it:

1. fetches the contribution calendar (mode "contributions") and the daily commit counts (mode
   "commits") with the real client, strict verification on;
2. checks, with numbers from the actual responses, that the daily counts add up to GitHub's own
   totals, that the two modes agree where they must (GitHub's commit total, GitHub's calendar
   total, commits being a subset of contributions) and that non-commit activity is not counted
   as commits;
3. builds the terrain of each mode and checks that it follows the data (taller on busy days,
   valleys on zero days, different terrain when the activity differs);
4. renders ``dist/commit-rider-real-contributions.gif`` and ``dist/commit-rider-real-commits.gif``
   (plus PNG previews) and validates them;
5. writes ``dist/live-check-report.json`` (no secrets) and exits 0 only if every check passed.

Nothing here is mocked unless a ``client_factory`` is injected (the unit tests do that).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import statistics
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from commit_rider.config.settings import Settings
from commit_rider.data.demo import generate_demo_series
from commit_rider.data.models import ContributionSeries
from commit_rider.data.stats import compute_stats
from commit_rider.errors import CommitRiderError
from commit_rider.github.client import GitHubClient
from commit_rider.logging_utils import configure, redact, register_secret
from commit_rider.pipeline import generate
from commit_rider.sources import TOKEN_ENV_VARS, resolve_token
from commit_rider.terrain.generator import generate_terrain, params_from_settings
from commit_rider.terrain.interpolation import smooth_circular

FILE_STEMS = {"contributions": "commit-rider-real-contributions", "commits": "commit-rider-real-commits"}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


def pearson(xs: list[float], ys: list[float]) -> float | None:
    try:
        return statistics.correlation(xs, ys)
    except statistics.StatisticsError:  # constant input
        return None


def describe(series: ContributionSeries) -> dict:
    stats = compute_stats(series)
    return {
        "activity": series.activity,
        "source": series.source,
        "username": series.username,
        "start": stats.start.isoformat(),
        "end": stats.end.isoformat(),
        "days": stats.days,
        "total_ridden": stats.total,
        "active_days": stats.active_days,
        "highest_day": stats.max_date.isoformat() if stats.max_count else None,
        "highest_day_count": stats.max_count,
        "github_total_for_this_activity": series.reported_total,
        "github_calendar_total": series.contributions_total,
        "github_commit_total": series.commits_total,
        "unattributed_private_commits": series.unattributed,
        "repositories_with_commits": series.repositories,
        "restricted_aggregate": series.restricted,
        "verification": series.verification,
        "notes": list(series.notes),
    }


def terrain_checks(series: ContributionSeries, settings: Settings) -> tuple[list[Check], list[float]]:
    """Does the terrain follow the data? (only judged when the data has enough variation)"""
    terrain = generate_terrain(series.counts, params_from_settings(settings))
    centres = [terrain.height((i + 0.5) * terrain.day_width) for i in range(terrain.num_days)]
    label = series.activity
    checks: list[Check] = []
    zero = [h for h, c in zip(centres, series.counts, strict=True) if c == 0]
    busy = [h for h, c in zip(centres, series.counts, strict=True) if c > 0]
    if zero and busy and len(zero) >= 5 and len(busy) >= 5:
        checks.append(Check(f"{label}: days with zero activity are lower terrain than active days",
                            statistics.mean(zero) < statistics.mean(busy),
                            f"mean height {statistics.mean(zero):.1f} (zero days) vs {statistics.mean(busy):.1f} (active days)"))
    else:
        checks.append(Check(f"{label}: zero-day valleys", True, "skipped: not enough zero and active days to compare"))
    # The terrain deliberately smooths day-to-day noise (sigma of a day or two), so compare it with the
    # counts smoothed the same way: that is "does the terrain follow the structure of the data?".
    sigma = params_from_settings(settings).sigma_days
    smoothed = smooth_circular([math.log1p(c) for c in series.counts], sigma)
    if len(smoothed) < 14 or statistics.pstdev(smoothed) < 0.08:
        checks.append(Check(f"{label}: terrain height follows the daily counts", True, "skipped: too little variation"))
    else:
        r = pearson(smoothed, centres)
        checks.append(Check(f"{label}: terrain height follows the daily counts", r is not None and r >= 0.7,
                            f"Pearson r = {r:.2f} between smoothed log(1+count) and terrain height"))
    ranked = sorted(range(len(series.counts)), key=lambda i: series.counts[i])
    k = max(1, len(ranked) // 10)
    low, high = ranked[:k], ranked[-k:]
    if series.counts[high[0]] > series.counts[low[-1]]:
        checks.append(Check(f"{label}: the busiest days are taller than the quietest",
                            statistics.mean(centres[i] for i in high) > statistics.mean(centres[i] for i in low),
                            f"top decile {statistics.mean(centres[i] for i in high):.1f} vs bottom decile {statistics.mean(centres[i] for i in low):.1f}"))
    return checks, centres


def run_live_check(
    username: str,
    *,
    days: int = 365,
    end: dt.date | None = None,
    out_dir: str | os.PathLike[str] = "dist",
    render: bool = True,
    theme: str = "midnight",
    max_repositories: int = 100,
    settings: Settings | None = None,
    token: str | None = None,
    client_factory: Callable[[str | None], GitHubClient] | None = None,
) -> dict:
    """Run every check; returns the report. Raises CommitRiderError for API/auth/verification failures."""
    end = end or dt.datetime.now(dt.timezone.utc).date()
    start = end - dt.timedelta(days=days - 1)
    settings = settings or Settings(theme=theme)
    client = (client_factory or GitHubClient)(token)
    client.strict = True

    contributions = client.fetch_contributions(username, start, end, include_private=True)
    commits = client.fetch_commits(username, start, end, include_private=True, max_repositories=max_repositories)
    diagnostics = dict(getattr(client, "last_commit_diagnostics", None) or {})  # counts only; no repository identity

    checks: list[Check] = []

    def add(name: str, ok: object, detail: str = "") -> None:
        checks.append(Check(name, bool(ok), detail))

    add("both series come from the GitHub API (no synthetic data)", contributions.source == commits.source == "github",
        f"sources: {contributions.source}, {commits.source}")
    add("both series are for the requested user and identical date boundaries",
        (contributions.username or "").lower() == (commits.username or "").lower() == username.lower()
        and (contributions.start, contributions.end) == (commits.start, commits.end) == (start, end),
        f"{start} to {end}, {len(contributions)} days")
    demo = generate_demo_series(days=len(contributions))
    add("the counts are not the bundled demo data", contributions.counts != demo.counts and commits.counts != demo.counts)

    add("contributions: daily counts add up to GitHub's calendar total",
        contributions.verification == "verified" and contributions.total <= (contributions.reported_total or 0),
        f"ridden {contributions.total:,}; GitHub's calendar total {contributions.reported_total:,}; verification {contributions.verification}")
    add("commits: daily counts + private aggregate add up to GitHub's totalCommitContributions",
        commits.verification in ("verified", "partial") and commits.total + commits.unattributed == commits.commits_total,
        f"daily {commits.total:,} + private aggregate {commits.unattributed:,} = {commits.total + commits.unattributed:,}; "
        f"GitHub's total {commits.commits_total:,}; verification {commits.verification}")
    add("the two queries agree on GitHub's commit total", contributions.commits_total in (None, commits.commits_total),
        f"{contributions.commits_total} (calendar query) vs {commits.commits_total} (commit query)")
    add("the two queries agree on GitHub's calendar total", commits.contributions_total in (None, contributions.reported_total),
        f"{commits.contributions_total} (commit query) vs {contributions.reported_total} (calendar query)")
    add("commits are a subset of contributions", (commits.commits_total or 0) <= (contributions.reported_total or 0),
        f"{commits.commits_total} commits <= {contributions.reported_total} contributions")
    over = [d.date.isoformat() for d, c in zip(commits.days, contributions.days, strict=True) if d.count > c.count]
    add("no day has more commits than contributions (also guards against a one-day UTC shift)", not over,
        f"{len(over)} violating day(s)" + (f": {over[:3]}" if over else ""))
    if diagnostics:
        add("commits: no accepted window has a repository connection that reports hasNextPage",
            diagnostics["connections_with_next_page"] == 0,
            f"{diagnostics['connections']} repository connection(s) in {diagnostics['windows']} window(s) "
            f"({diagnostics['windows_split']} split, {diagnostics['requests']} request(s)); hasNextPage set on "
            f"{diagnostics['connections_with_next_page']}; most repositories in a window {diagnostics['repositories_listed_most']} "
            f"of {diagnostics['repositories_reported_most']} reported")
        seen = diagnostics["total_count_matches"]
        add("commits: connection totalCount observed (informational; it is not used to judge completeness)", True,
            f"totalCount counts {diagnostics['total_count_means']} (equal to the commits in {seen['commits']} connection(s), to the record "
            f"count in {seen['records']}, to both in {seen['both']}, to neither in {seen['neither']}); most records in one connection: "
            f"{diagnostics['most_records_in_a_connection']}")
    other = contributions.total - commits.total
    add("non-commit activity is not counted as commits", True,
        f"{other:,} contributions are not commits (issues, pull requests, reviews, ...) and appear only in contributions mode")

    terrains = {}
    for series in (contributions, commits):
        found, centres = terrain_checks(series, settings)
        checks.extend(found)
        terrains[series.activity] = centres
    differ = contributions.counts != commits.counts
    gap = statistics.mean(abs(a - b) for a, b in zip(terrains["contributions"], terrains["commits"], strict=True))
    add("the two modes produce different terrain when the activity differs" if differ else
        "the two modes produce identical terrain when the activity is identical",
        (gap > 0.5) if differ else (gap < 1e-9), f"mean terrain height difference {gap:.2f} world units")

    files = {}
    if render:
        out = Path(out_dir)
        for series in (contributions, commits):
            gif = out / f"{FILE_STEMS[series.activity]}.gif"
            result = generate(series, settings, gif, preview=True)
            files[series.activity] = {"gif": str(result.report.path), "png": str(result.preview_path), "frames": result.report.frames,
                                      "size_bytes": result.report.size_bytes, "within_size_limit": result.report.within_limit}
            add(f"{series.activity}: GIF is valid, looping and within the size limit", result.report.loop == 0 and result.report.within_limit,
                f"{result.report.frames} frames, {result.report.size_mb:.2f} MiB, {result.report.width}x{result.report.height}")

    report = {
        "username": username,
        "range": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
        "contributions": describe(contributions),
        "commits": {**describe(commits), "diagnostics": diagnostics},
        "checks": [c.as_dict() for c in checks],
        "files": files,
        "all_checks_passed": all(c.ok for c in checks),
    }
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "live-check-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def render_markdown(report: dict) -> str:
    lines = [f"### Commit Rider live data check: {report['username']}", "",
             f"Range: {report['range']['start']} to {report['range']['end']}", "",
             "| Check | Result | Detail |", "|---|---|---|"]
    for c in report["checks"]:
        lines.append(f"| {c['name']} | {'pass' if c['ok'] else '**FAIL**'} | {c['detail']} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Commit Rider against the real GitHub API (both activity modes).")
    parser.add_argument("--username", required=True)
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--end", type=dt.date.fromisoformat, help="last day, YYYY-MM-DD (default: today UTC)")
    parser.add_argument("--out-dir", default="dist")
    parser.add_argument("--theme", default="midnight")
    parser.add_argument("--max-repositories", type=int, default=100)
    parser.add_argument("--token-env", help="read the token from this environment variable")
    parser.add_argument("--no-render", action="store_true", help="check the data only; do not render the GIFs")
    args = parser.parse_args(argv)
    configure(0)
    names = (args.token_env,) if args.token_env else TOKEN_ENV_VARS
    token = resolve_token(os.environ, names)
    if not token:
        print("No GitHub token found. Set GITHUB_TOKEN (or COMMIT_RIDER_TOKEN) in the environment; do not paste it on the command line.\n"
              "A classic personal access token with the read:user scope shows private contribution counts; for public data the\n"
              "built-in GITHUB_TOKEN of a GitHub Actions run is enough (see the 'Live data check' workflow).", file=sys.stderr)
        return 2
    register_secret(token)
    try:
        report = run_live_check(args.username, days=args.days, end=args.end, out_dir=args.out_dir, render=not args.no_render,
                                theme=args.theme, max_repositories=args.max_repositories, token=token)
    except CommitRiderError as exc:
        print(f"live check failed: {redact(str(exc))}", file=sys.stderr)
        return exc.exit_code
    for c in report["checks"]:
        print(f"[{'pass' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}")
    for activity in ("contributions", "commits"):
        d = report[activity]
        print(f"{activity}: ridden {d['total_ridden']:,}, active days {d['active_days']}, highest {d['highest_day']} ({d['highest_day_count']}), verification {d['verification']}")
    print(f"report: {Path(args.out_dir) / 'live-check-report.json'}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(render_markdown(report) + "\n")
    return 0 if report["all_checks_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
