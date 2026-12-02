# 🚴 Commit Rider

**Your GitHub contributions. Your terrain. Your ride.**

Commit Rider turns **your real GitHub activity** into an animated, side-scrolling bicycle ride and keeps it
up to date in your profile README. Every day shapes the trail: busy days build hills and ramps, quiet
stretches roll out into valleys. You choose what counts: your whole **contribution graph**, or **commits only**. A small cyclist rides the real terrain: wheels
turn with the distance covered, legs pedal, the body leans into climbs, and the bike jumps, lands and
sometimes pops a wheelie.

![Commit Rider demo: a cyclist riding over a night-time trail built from a year of contributions](examples/demo.gif)

<sub>The demo above is generated from <em>synthetic</em> sample data
(<code>examples/sample-contributions.json</code>), not from anyone's real activity. 1200×360, 144 frames,
8 s, loops seamlessly, about 5.9 MB.</sub>

## Contributions or commits? You choose

The setting is called `activity-mode`. It is independent of `source` (where the numbers come from: `github`,
`demo` or `json`) and decides *what GitHub activity creates the hills*:

| `activity-mode` | What creates the hills | Matches |
|---|---|---|
| `contributions` (default) | **All eligible daily GitHub contributions**: commits, opened issues, pull requests, reviews and other types GitHub counts | The green squares of your GitHub profile |
| `commits` | **Daily commit counts only**, summed across all your repositories. Issues, pull requests, reviews, discussions and repository creation are *not* counted | Your commit history, not the graph |

GitHub decides which contributions qualify for its contribution graph (for example, commits only count when
made to a repository's default branch and linked to your account), so the two modes can legitimately differ
a lot, and a day with only issues or reviews is a hill in one mode and a valley in the other. Both modes use
the *same* terrain generator, physics and renderer. Details and limits: [Data and verification](#data-and-verification).

## Quick start

All of these use **your real GitHub data**; demo mode is only for trying the tool offline.

**1. See your own ride on your machine** (Python 3.11+, a GitHub token; see [Authentication](#authentication)):

```bash
python -m pip install "git+https://github.com/Sumit6258/commit-rider.git"
export GITHUB_TOKEN=...            # never put a token on the command line

# the whole contribution graph (default)
commit-rider --username YOUR_NAME --activity-mode contributions --output dist/commit-rider.gif

# commits only
commit-rider --username YOUR_NAME --activity-mode commits --output dist/commit-rider-commits.gif
```

**2. Put it on your profile**, refreshed daily by GitHub Actions, with no token to create for public data.
Add [`examples/workflows/commit-rider.yml`](examples/workflows/commit-rider.yml) to your profile repository as
`.github/workflows/commit-rider.yml` and pick the mode in one line:

```yaml
- uses: actions/checkout@v6
- uses: Sumit6258/commit-rider@v1
  with:
    username: ${{ github.repository_owner }}
    activity-mode: commits        # or "contributions" (the default)
    publish-branch: output
```

Run it once from the *Actions* tab, then add this to your profile `README.md` (replace `USERNAME`):

```markdown
## 🚴 My GitHub Commit Rider

![Commit Rider](https://raw.githubusercontent.com/USERNAME/USERNAME/output/commit-rider.gif)
```

The complete walk-through for people who have never used a GitHub Action is in
[docs/installation.md](docs/installation.md).

**3. Only want to look around? Offline demo, clearly synthetic.** No account, no token, no network; the data
is generated, **not yours**:

```bash
commit-rider --source demo --output dist/demo.gif
```

## Installation

| You want to… | Do this |
|---|---|
| Keep an animation on your profile | Use the **GitHub Action** (recommended): [docs/installation.md](docs/installation.md) |
| Generate GIFs on your own machine | `pip install "git+https://github.com/Sumit6258/commit-rider.git"` (or `@v1.1.0` for a fixed version) |
| Work on Commit Rider itself | `git clone`, then `python -m pip install -e ".[dev]"` (see [CONTRIBUTING.md](CONTRIBUTING.md)) |

The only runtime dependency is [Pillow](https://python-pillow.org/); the HTTP client uses the Python standard
library.

The GitHub Action in a workflow:

```yaml
- uses: actions/checkout@v6
- uses: Sumit6258/commit-rider@v1
  with:
    username: ${{ github.repository_owner }}
    activity-mode: contributions   # or "commits"
    theme: midnight
    publish-branch: output         # commits commit-rider.gif to a branch named "output"
```

## Features

- **Your real data, verified.** Daily counts come from GitHub's official GraphQL API and are checked against
  GitHub's own totals; incomplete or inconsistent data is rejected with an explanation, never replaced by
  synthetic data ([Data and verification](#data-and-verification)).
- **A real terrain, not a backdrop.** Daily counts are mapped to height with a robust scale (p90
  reference, soft-capped peaks), smoothed with a monotone cubic curve, and limited to a rideable slope.
  One 5000-commit day does not flatten the rest of the year; a quiet account still gets visible hills.
- **A real small physics engine.** Wheels rest on the terrain (no penetration, ever), the bike pitches
  with the slope, wheel spin equals distance rolled, jumps are true parabolas launched from the lips of
  ramps, landings compress the rider and the fork, and the pedals level out in the air.
- **A character with joints.** Original vector rider and BMX-style bike; legs, arms and torso are driven
  by inverse kinematics so hands stay on the bars and feet on the pedals in every pose.
- **A seamless loop.** The track closes on itself through a gentle valley; the frame after the last is
  pixel-identical to the first. Wheels, cranks, camera, parallax and dust all loop.
- **Seven themes**, custom colours, five terrain modes, four ride modes, optional stunts (wheelies,
  backflips), optional statistics overlay.
- **Small, valid GIFs.** One global palette (no colour flicker), inter-frame transparency, automatic
  quality reduction to meet a size limit, and validation of the written file.
- **Safe by design.** Aggregate data only, tokens never logged, no third-party actions, bounded
  retries and resource limits ([SECURITY.md](SECURITY.md)).
- **Deterministic.** The same data and settings produce the same bytes.

### How to read the animation

| On screen | Means |
|---|---|
| A hill | A busy stretch of days; taller means more activity (contributions or commits, per `activity-mode`) |
| A valley or flat stretch | A quiet stretch (days with no activity of the chosen kind) |
| A ramp and a jump | A steep climb that ends abruptly: a burst of activity after a quiet spell |
| Colour of the trail | The day's activity level (GitHub-style, five levels; quartiles of your active days) |
| The first and last stretch of the loop | A calm "bridge" valley joining the end of the year back to its start |

> **What is counted.** In `contributions` mode the numbers are GitHub's *eligible contributions*: commits,
> opened issues, pull requests, reviews and other types GitHub puts on the contribution graph, by UTC calendar
> day. They are **not** all commits. In `commits` mode only commits are counted. "Commit Rider" is a name; it
> does not mean every unit in the default mode is a commit.

## Themes

| | |
|---|---|
| **midnight** (default) ![midnight](examples/themes/midnight.png) | **forest** ![forest](examples/themes/forest.png) |
| **sunset** ![sunset](examples/themes/sunset.png) | **neon** ![neon](examples/themes/neon.png) |
| **snow** ![snow](examples/themes/snow.png) | **minimal** ![minimal](examples/themes/minimal.png) |
| **monochrome** ![monochrome](examples/themes/monochrome.png) | Your own: `--theme-file`, or override colours with `bike-color`, `rider-color`, `terrain-color`, `background-color` |

Themes are plain data (`src/commit_rider/rendering/themes.py`); adding one never touches the animation code.

## Configuration

Everything has a good default. The most useful options (full reference: [docs/configuration.md](docs/configuration.md)):

| Option | Default | Meaning |
|---|---|---|
| `activity-mode` | `contributions` | `contributions` (GitHub's contribution graph) or `commits` (commit counts only); needs `source: github` |
| `theme` | `midnight` | midnight, forest, sunset, neon, snow, minimal, monochrome |
| `width` × `height` | 1200 × 360 | Pixels (320-2400 × 96-900) |
| `fps` / `duration` | 18 / 8 | Frames per second (5-30); seconds for one lap (2-30) |
| `days` | 365 | How many recent days to ride (7-1100) |
| `ride-mode` | `normal` | `normal`, `speed`, `stunt`, `relaxed` |
| `terrain-mode` | `natural` | `natural`, `rolling`, `ramps`, `mountain`, `arcade` |
| `show-stats` | `false` | Overlay total, range, best day, average, streak |
| `quality` | `standard` | `draft`, `standard`, `high` (supersampling) |
| `max-size-mb` | `8` | Soft limit in MiB; quality is reduced step by step to fit |

## Authentication

GitHub's GraphQL API needs an authenticated request even for public data. Tokens are read from the environment
(`COMMIT_RIDER_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`) or the Action's `token` input, are masked, and are never
logged or written anywhere.

| Mode | Token | What GitHub returns |
|---|---|---|
| **Public activity** (default in the Action) | The built-in `GITHUB_TOKEN`; nothing to create | Your **public** contributions and commits, with daily detail |
| **Plus private activity** | A *classic* personal access token with the `read:user` scope, stored as a secret | GitHub documents that private and internal contributions are only included with `read:user`. See the limit below |
| **Offline demo** | None | Synthetic data (not yours) |

**The limit for private data.** Commit Rider never requests repository names, URLs, commit messages or code.
Per-day numbers are used only where GitHub's response supplies them. Private commits that GitHub reports only as
an aggregate (the total and the "restricted" count, but no per-day records) are **not drawn and never guessed**;
they are disclosed ("+N private commits, not drawn", the `unattributed-commits` output, the run summary) and the
run is marked `partial` instead of `verified`. Details, per mode: [docs/installation.md](docs/installation.md#tokens-and-permissions).

## Data and verification

Every GitHub run is checked before anything is drawn, and **there is no fallback to demo data**: if GitHub
cannot be reached, rejects the token, or returns data that does not add up, the run fails with the reason.

| Mode | Source in the GraphQL API | Verified against |
|---|---|---|
| `contributions` | `contributionsCollection.contributionCalendar` (daily counts) | The calendar's `totalContributions` for the same range |
| `commits` | `commitContributionsByRepository`: daily `commitCount` and `occurredAt` per repository, **summed per UTC date** across repositories | `totalCommitContributions` and `totalRepositoriesWithContributedCommits` for the same range |

Commit mode asks for as many repositories as GitHub allows (`max-repositories`, up to 100) and never assumes the
default of 25 is enough. If a period has more repositories than that, or a repository has more days than fit in one
page, **the period is split in halves and fetched again, down to a single day**. A cursor cannot be aimed at one
repository's list, so Commit Rider shrinks the window instead of reusing cursors. If even one day cannot be
retrieved completely, or too many requests would be needed, the run fails rather than drawing incomplete data.

If the daily counts do not match GitHub's totals (beyond private activity GitHub reports only as an aggregate), the run
stops with an explanation. `allow-unverified: true` (CLI `--allow-unverified`) proceeds anyway, clearly labelled
`unverified`.

## Troubleshooting

The most common problems (token errors, rate limits, "the image does not update", the file being too large,
scheduled runs not starting) have step-by-step answers in [docs/troubleshooting.md](docs/troubleshooting.md).
Run locally with `-vv` for detailed logs; tokens are redacted from all output.

## Known limitations

- The Action's runner script assumes a Linux or macOS runner with `bash` (use `ubuntu-latest`).
- The bundled bike is a single, carefully drawn BMX-style bicycle; more styles are a welcome contribution.
- Private commits are only drawn if GitHub supplies per-day records for them; otherwise they are an aggregate
  that is reported, not drawn. Commits that GitHub does not attribute to you (for example a commit email that
  is not linked to your account, or a non-default branch) are not counted by GitHub either.
- A GIF of a full year is a few megabytes. That is fine for a README, but raise `max-size-mb` carefully or
  reduce `width`, `fps` or `duration` if you need it smaller.
- Very short ranges (a few weeks) work, but the scenery then repeats more obviously.

## Contributing

Contributions are welcome: themes, bikes, terrain modes, docs, bug reports. Start with
[CONTRIBUTING.md](CONTRIBUTING.md) and [docs/architecture.md](docs/architecture.md).

## License

[MIT](LICENSE). All artwork is original and generated by the code ([assets/README.md](assets/README.md)).
