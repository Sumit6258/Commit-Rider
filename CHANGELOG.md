# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/): the `v1` tag always points at the latest `1.x.y` release,
so `uses: Sumit6258/commit-rider@v1` receives fixes and features but never breaking changes.

## [1.1.0] - Unreleased

Real daily **commit** data, alongside the existing contribution graph. Backward compatible: the default
`activity-mode` is `contributions`, exactly the v1.0.0 behaviour.

### Added
- `activity-mode` (`contributions` | `commits`, case-insensitive) in the CLI, the Action, the config file and `DataRequest`.
  It is independent of `source`; `commits` needs `source: github` and never falls back to the calendar or to demo data.
- Commit-only mode: daily `commitCount` per repository via `commitContributionsByRepository`, converted to UTC dates and
  summed across repositories, with adaptive window splitting (no cursor reuse), `max-repositories`, a request budget,
  and verification against `totalCommitContributions` and `totalRepositoriesWithContributedCommits`.
- Series provenance: `activity`, GitHub's own contribution and commit totals, `unattributed` private commits,
  `verification` (`verified` / `partial` / `unverified` / `not-applicable`) and notes; shown in the CLI report, the
  statistics overlay and the Action summary.
- Action inputs `activity-mode`, `max-repositories`, `allow-unverified`; outputs `total-commits`, `total-activity`,
  `activity-mode`, `username`, `data-source`, `start-date`, `end-date`, `date-range`, `active-days`, `highest-day`,
  `highest-day-count`, `verification`, `unattributed-commits`. All v1.0.0 outputs are unchanged.
- `tools/live_check.py`, the manual **Live data check** workflow and an opt-in live test: verify both modes against the
  real GitHub API with your own token and render `commit-rider-real-contributions.gif` / `commit-rider-real-commits.gif`.
- `tests/fake_github.py`, an in-memory model of GitHub's GraphQL responses, and ~100 new tests.

### Changed
- The CLI and the Action now **verify** contribution-calendar data against GitHub's `totalContributions` (and for missing
  days) and stop with an explanation on a mismatch; v1.0.0 only logged a warning. `--allow-unverified` /
  `allow-unverified: true` restores the tolerant behaviour, labelled `unverified`. (`GitHubClient` used directly keeps the
  v1.0.0 warning-only default for calendar mode.)
- The contribution query additionally requests the scalar `totalCommitContributions` (context for the outputs).
- Two assertions that pinned the *exact* set of Action outputs now require the v1.0.0 outputs to remain and the new ones to
  exist.

### Fixed
- The ruff configuration selected `E501` (line length) with a 100-column limit that the code base never met; it now uses
  ruff's default rule set. Two developer scripts no longer patch `sys.path` (the package is installed with `pip install -e .`).

## [1.0.0] - Unreleased

First release. (Set the date when the tag is created; see `docs/releasing.md`.)

### Added
- Terrain generator: daily counts to a smooth, deterministic, loopable trail (robust p90 scaling with a
  soft cap, periodic PCHIP interpolation, exact slope limit, closing bridge so the loop has no seam).
- Animation engine: wheel-contact physics on the terrain's offset curve, parabolic jumps from detected
  lips, wheelies, optional backflips with ground-clearance checks, landing absorption, rider rig with
  inverse kinematics, camera that follows the terrain and big air, deterministic dust particles.
- Seven themes (midnight, forest, sunset, neon, snow, minimal, monochrome), custom colours, custom
  theme files, five terrain modes, four ride modes, three quality presets, optional statistics overlay.
- GIF exporter: one global palette, inter-frame transparency, automatic size fitting, validation after
  writing, PNG preview.
- GitHub GraphQL client: aggregate data only, bounded retries with exponential backoff, rate-limit and
  authentication handling, secrets redaction, no third-party HTTP dependency.
- Command line interface (`commit-rider`, `python -m commit_rider`) with documented exit codes.
- Reusable composite GitHub Action with optional publishing to an orphan branch (no third-party
  publishing action; unrelated files preserved; single-commit history by default so a daily GIF does not
  bloat the repository, `publish-history: keep` to append commits).
- Test suite, CI workflow, release workflow, Dependabot configuration, documentation.
