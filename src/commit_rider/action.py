"""Entry point used by the composite GitHub Action (``python -m commit_rider.action``).

The action passes its inputs as ``INPUT_*`` environment variables (never interpolated
into a shell command), so untrusted input values cannot inject commands.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import sys
import traceback
from collections.abc import Mapping, MutableMapping
from pathlib import Path

from commit_rider.config import defaults as d
from commit_rider.config.settings import Settings
from commit_rider.errors import CommitRiderError, ConfigError
from commit_rider.logging_utils import configure, redact, register_secret
from commit_rider.pipeline import generate
from commit_rider.publish import publish_files
from commit_rider.rendering.themes import load_theme_file
from commit_rider.sources import DataRequest, load_series

log = logging.getLogger("commit_rider")

SETTING_INPUTS = (
    "theme", "bike", "width", "height", "fps", "duration", "ride-mode", "terrain-mode", "speed",
    "height-sensitivity", "smoothing", "stunt-intensity", "particles", "show-stats", "quality",
    "max-size-mb", "seed", "scaling", "bike-color", "rider-color", "terrain-color", "background-color",
)
OTHER_INPUTS = (
    "username", "token", "source", "activity-mode", "max-repositories", "allow-unverified", "output",
    "preview", "days", "include-private", "theme-file", "publish-branch", "publish-dir",
    "publish-history", "commit-message",
)
ALL_INPUTS = SETTING_INPUTS + OTHER_INPUTS


def env_name(input_name: str) -> str:
    return "INPUT_" + input_name.upper().replace("-", "_")


def _escape(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _truthy(value: str, default: bool = False) -> bool:
    text = value.strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Expected true or false, got {value!r}")


def _write_outputs(env: Mapping[str, str], values: Mapping[str, str]) -> None:
    target = env.get("GITHUB_OUTPUT")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def _write_summary(env: Mapping[str, str], lines: list[str]) -> None:
    target = env.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def _data_label(source: str) -> str:
    return {"github": "GitHub GraphQL API", "demo": "demo (synthetic data, not real activity)", "json": "JSON file"}.get(
        source, source
    )


def describe(result, source: str, username: str | None) -> dict[str, str]:
    """Everything the Action reports, derived from the actual series (never hardcoded).

    The three totals are kept apart so contributions are never labelled as commits:
    ``total-activity`` is what the terrain was built from, ``total-contributions`` is the
    contribution-graph total and ``total-commits`` is the commit total, each empty when unknown.
    """
    series, stats = result.series, result.stats
    commits = series.activity == "commits"
    if commits:
        total_commits = stats.total
        total_contributions = series.contributions_total
    else:
        total_contributions = stats.total
        total_commits = series.commits_total
    return {
        "username": series.username or username or "",
        "data-source": source,
        "activity-mode": series.activity,
        "start-date": stats.start.isoformat(),
        "end-date": stats.end.isoformat(),
        "date-range": f"{stats.start.isoformat()} to {stats.end.isoformat()}",
        "total-activity": str(stats.total),
        "total-contributions": "" if total_contributions is None else str(total_contributions),
        "total-commits": "" if total_commits is None else str(total_commits),
        "active-days": str(stats.active_days),
        "highest-day": stats.max_date.isoformat() if stats.max_count > 0 else "",
        "highest-day-count": str(stats.max_count),
        "verification": series.verification,
        "unattributed-commits": str(series.unattributed) if commits else "",
    }


def summary_lines(result, source: str, username: str | None, info: dict[str, str]) -> list[str]:
    series, stats = result.series, result.stats
    commits = series.activity == "commits"
    lines = [
        "Commit Rider: Generation successful",
        "",
        f"Username: {info['username']}",
        f"Data source: {_data_label(source)}",
        f"Activity mode: {series.activity}" + (" (GitHub's contribution graph)" if not commits and source == "github" else ""),
        f"Date range: {info['date-range']}",
        f"Total {'commits' if commits else 'contributions'}: {stats.total:,}",
    ]
    if source == "github":
        other = (
            ("contributions", series.contributions_total) if commits else ("commits", series.commits_total)
        )
        if other[1] is not None:
            lines.append(f"GitHub's own total of {other[0]} for the same period: {other[1]:,}")
    lines.append(f"Active days: {stats.active_days}")
    if stats.max_count > 0:
        lines.append(f"Highest activity day: {stats.max_date.isoformat()} ({stats.max_count:,})")
    if source == "github":
        lines.append(f"Verification: {series.verification}")
    if series.unattributed:
        lines.append(
            f"Private activity: {series.unattributed:,} commit(s) are reported by GitHub only as an aggregate and are not drawn"
        )
    lines.extend(f"Note: {note}" for note in series.notes)
    lines += ["", f"GIF: {result.report.path}"]
    return lines


def run(env: Mapping[str, str] | MutableMapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    configure(verbosity=1 if env.get("RUNNER_DEBUG") == "1" or env.get("ACTIONS_STEP_DEBUG") == "true" else 0)
    value = {name: env.get(env_name(name), "").strip() for name in ALL_INPUTS}

    token = value["token"] or env.get("GITHUB_TOKEN", "").strip() or None
    if token:
        register_secret(token)
        print(f"::add-mask::{token}")

    if value["theme-file"]:
        load_theme_file(value["theme-file"])
    settings = Settings.from_mapping({name: value[name] for name in SETTING_INPUTS})

    source = value["source"] or "github"
    username = value["username"] or env.get("GITHUB_REPOSITORY_OWNER", "").strip() or None
    try:
        days = int(value["days"]) if value["days"] else None
    except ValueError:
        raise ConfigError(f"days must be a whole number, got {value['days']!r}") from None
    try:
        max_repositories = int(value["max-repositories"]) if value["max-repositories"] else d.DEFAULT_MAX_REPOSITORIES
    except ValueError:
        raise ConfigError(f"max-repositories must be a whole number, got {value['max-repositories']!r}") from None
    request = DataRequest(
        source=source, username=username, token=token, days=days,
        include_private=_truthy(value["include-private"]),
        activity_mode=value["activity-mode"] or d.DEFAULT_ACTIVITY_MODE,
        max_repositories=max_repositories,
        allow_unverified=_truthy(value["allow-unverified"]),
    )
    series = load_series(request, today=dt.datetime.now(dt.timezone.utc).date())

    output = Path(value["output"] or "dist/commit-rider.gif")
    want_preview = _truthy(value["preview"], default=True)
    result = generate(series, settings, output, preview=want_preview)

    info = describe(result, source, username)
    outputs = {
        "path": str(result.report.path),
        "preview-path": str(result.preview_path) if result.preview_path else "",
        "frames": str(result.report.frames),
        "size-bytes": str(result.report.size_bytes),
        "published": "false",
        **info,
    }
    lines = summary_lines(result, source, username, info)
    print("\n".join(lines))
    print(f"({result.report.size_mb:.2f} MiB, {result.report.frames} frames)")

    if value["publish-branch"]:
        files = [result.report.path] + ([result.preview_path] if result.preview_path else [])
        published = publish_files(
            files, branch=value["publish-branch"], repo_dir=Path.cwd(),
            message=value["commit-message"] or "Update Commit Rider animation",
            subdir=value["publish-dir"],
            history=value["publish-history"] or "squash",
        )
        outputs["published"] = "true" if published.changed else "false"
        print(
            f"Published to branch '{published.branch}'" + (f" ({published.commit[:7]})" if published.commit else "")
            if published.changed else f"Branch '{published.branch}' already contains this animation; nothing to commit"
        )

    _write_outputs(env, outputs)
    _write_summary(env, ["### " + lines[0], ""] + [f"- {line}" for line in lines[2:] if line])
    return 0


def main(env: Mapping[str, str] | None = None) -> int:
    try:
        return run(env)
    except CommitRiderError as exc:
        print(f"::error title=Commit Rider::{_escape(redact(str(exc)))}")
        return exc.exit_code
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("::error title=Commit Rider::Unexpected internal error; see the log for the traceback")
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
