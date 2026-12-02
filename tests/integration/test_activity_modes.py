"""activity-mode end to end: selection, validation, no fallbacks, CLI, Action, rendering."""

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from commit_rider.config.settings import Settings
from commit_rider.data.demo import generate_demo_series
from commit_rider.data.models import ContributionDay, ContributionSeries
from commit_rider.data.stats import compute_stats
from commit_rider.errors import ConfigError, GitHubError
from commit_rider.rendering.renderer import Renderer
from commit_rider.sources import DataRequest, load_series
from commit_rider.terrain.generator import generate_terrain, params_from_settings
from tests.fake_github import TOKEN, FakeGitHub, Repo, january_2_2026
from tests.integration.test_action_and_publish import run_action
from tests.integration.test_cli import run_cli
from tests.support import ROOT, small_settings

D0 = dt.date(2026, 1, 1)
SPAN = ["--from", "2026-01-01", "--to", "2026-03-31"]  # 90 days
TINY = ["--width", "320", "--height", "96", "--fps", "6", "--duration", "2"]


def day(n):
    return D0 + dt.timedelta(days=n)


def dataset(private=False):
    repos = [Repo({day(i): 1 + (i * 7) % 5 for i in range(0, 90, 3)}), Repo({day(i): 2 for i in range(1, 90, 11)})]
    if private:
        repos.append(Repo({day(10): 6, day(11): 3}, private=True))
    other = {day(i): 1 + i % 4 for i in range(2, 90, 5)}
    return FakeGitHub(repos, other)


def patched(fake):
    return mock.patch("commit_rider.sources.GitHubClient", lambda token: fake.client())


class SpyClient:
    def __init__(self):
        self.calls = []

    def _series(self, activity):
        return ContributionSeries(days=tuple(ContributionDay(day(i), i % 3) for i in range(30)), activity=activity)

    def fetch_contributions(self, username, start, end, include_private=False):
        self.calls.append(("contributions", username, include_private))
        return self._series("contributions")

    def fetch_commits(self, username, start, end, include_private=False, *, max_repositories=100):
        self.calls.append(("commits", username, include_private, max_repositories))
        return self._series("commits")


class ModeSelectionTests(unittest.TestCase):
    def test_the_activity_mode_selects_the_query_and_source_is_a_separate_setting(self):
        spy = SpyClient()
        load_series(DataRequest(source="github", username="octocat", include_private=True), client=spy)
        load_series(DataRequest(source="github", username="octocat", activity_mode="commits", max_repositories=50, include_private=True), client=spy)
        self.assertEqual(spy.calls, [("contributions", "octocat", True), ("commits", "octocat", True, 50)])

    def test_the_default_is_contributions_for_backward_compatibility(self):
        self.assertEqual(DataRequest().activity_mode, "contributions")
        spy = SpyClient()
        load_series(DataRequest(username="octocat"), client=spy)
        self.assertEqual(spy.calls[0][0], "contributions")

    def test_validation_is_case_insensitive_and_never_falls_back(self):
        for text in ("COMMITS", " Commits ", "commits"):
            self.assertEqual(DataRequest(activity_mode=text).activity_mode, "commits")
        for bad in ("commit", "all", "", "contribution", "prs", None, 3):
            with self.subTest(bad=bad), self.assertRaises(ConfigError) as ctx:
                DataRequest(activity_mode=bad)
            self.assertIn("contributions, commits", str(ctx.exception))
        for bad in (0, 101, -5, True, "7"):
            with self.subTest(max_repositories=bad), self.assertRaises(ConfigError):
                DataRequest(max_repositories=bad)

    def test_demo_and_json_are_unchanged_and_refuse_commit_mode(self):
        demo = load_series(DataRequest(source="demo"))
        sample = load_series(DataRequest(source="json", input_json=ROOT / "examples" / "sample-contributions.json"))
        for series in (demo, sample):
            self.assertEqual((series.activity, series.verification, series.commits_total, series.unattributed), ("contributions", "not-applicable", None, 0))
        self.assertEqual(demo.counts, sample.counts)
        for source in ("demo", "json"):
            with self.subTest(source=source), self.assertRaises(ConfigError) as ctx:
                load_series(DataRequest(source=source, activity_mode="commits", input_json=ROOT / "examples" / "sample-contributions.json"))
            self.assertIn("needs source 'github'", str(ctx.exception))


class NoSilentFallbackTests(unittest.TestCase):
    def test_a_failing_github_request_never_produces_demo_data(self):
        class Failing:
            def __init__(self, token):
                pass

            def fetch_contributions(self, *a, **k):
                raise GitHubError("GitHub is down")

            def fetch_commits(self, *a, **k):
                raise GitHubError("GitHub is down")

        with tempfile.TemporaryDirectory() as tmp, mock.patch("commit_rider.sources.GitHubClient", Failing), \
                mock.patch("commit_rider.sources.generate_demo_series", side_effect=AssertionError("demo data must never be used")):
            for mode in ("contributions", "commits"):
                with self.subTest(mode=mode):
                    out = Path(tmp) / f"{mode}.gif"
                    code, _, err = run_cli("--username", "octocat", "--activity-mode", mode, "--output", str(out), "-q", env={"GITHUB_TOKEN": TOKEN})
                    self.assertEqual(code, 4)
                    self.assertIn("GitHub is down", err)
                    self.assertFalse(out.exists())  # nothing was drawn

    def test_commit_mode_never_degrades_to_the_calendar_when_commit_data_is_inconsistent(self):
        fake = FakeGitHub([Repo({day(1): 2})], commit_total_delta=5)
        with patched(fake):
            with self.assertRaises(Exception) as ctx:
                load_series(DataRequest(username="octocat", token=TOKEN, activity_mode="commits", start=day(0), end=day(29)))
        self.assertIn("failed verification", str(ctx.exception))
        self.assertEqual({c["kind"] for c in fake.calls}, {"commits"})  # the calendar was never queried as a substitute


class CrossModeTests(unittest.TestCase):
    def fetch_both(self, fake, **kw):
        with patched(fake):
            base = dict(username="octocat", token=TOKEN, start=day(0), end=day(89), **kw)
            return (load_series(DataRequest(activity_mode="contributions", **base)),
                    load_series(DataRequest(activity_mode="commits", **base)))

    def test_same_user_same_range_gives_different_totals_and_terrain(self):
        fake = dataset()
        contributions, commits = self.fetch_both(fake)
        self.assertEqual((contributions.start, contributions.end, len(contributions)), (commits.start, commits.end, len(commits)))
        truth_c = fake.truth_commits(day(0), day(89))
        self.assertEqual({d.date: d.count for d in commits.days}, truth_c)
        self.assertEqual({d.date: d.count for d in contributions.days}, fake.truth_contributions(day(0), day(89)))
        self.assertGreater(contributions.total, commits.total)
        self.assertEqual(contributions.total - commits.total, sum(fake.other.get(d, 0) for d in truth_c))  # exactly the non-commit activity
        self.assertEqual((contributions.activity, commits.activity), ("contributions", "commits"))
        # each mode also knows the other's official total, kept apart
        self.assertEqual((commits.contributions_total, contributions.commits_total), (contributions.total, commits.total))
        settings = Settings()
        t_contrib = generate_terrain(contributions.counts, params_from_settings(settings))
        t_commit = generate_terrain(commits.counts, params_from_settings(settings))
        self.assertNotEqual(t_contrib.heights, t_commit.heights)
        # a day with only issues/PRs/reviews is a valley in commit mode but a hill in contribution mode
        only_other = next(d for d in range(90) if fake.other.get(day(d), 0) and not truth_c[day(d)])
        self.assertEqual((commits.counts[only_other], contributions.counts[only_other] > 0), (0, True))

    def test_no_accidental_mixing_of_commit_and_contribution_counts(self):
        fake = FakeGitHub([Repo({day(5): 3})], other={day(5): 10, day(6): 4})
        contributions, commits = self.fetch_both(fake)
        self.assertEqual((contributions.counts[5], contributions.counts[6]), (13, 4))
        self.assertEqual((commits.counts[5], commits.counts[6]), (3, 0))
        self.assertEqual(sorted({c["kind"] for c in fake.calls}), ["calendar", "commits"])

    def test_the_terrain_engine_does_not_know_where_the_counts_came_from(self):
        fake = FakeGitHub([Repo({day(i): 1 + i % 5 for i in range(0, 90, 2)})])  # commits only: both modes see equal counts
        contributions, commits = self.fetch_both(fake)
        self.assertEqual(contributions.counts, commits.counts)
        s = small_settings(width=320, height=96, fps=6, duration=2.0)
        frames = [Renderer(series, s).render_frame(3).tobytes() for series in (contributions, commits)]
        self.assertEqual(frames[0], frames[1])  # same numbers -> same terrain -> same pixels
        sample = ContributionSeries(days=commits.days, source="json")
        self.assertEqual(Renderer(sample, s).render_frame(3).tobytes(), frames[0])

    def test_private_activity_limits_are_visible_in_the_series(self):
        fake = dataset(private=True)
        contributions, commits = self.fetch_both(fake)
        self.assertEqual((commits.verification, commits.unattributed), ("partial", 9))
        self.assertEqual(contributions.verification, "verified")  # the calendar includes private activity as counts
        self.assertEqual(commits.commits_total, sum(fake.truth_commits(day(0), day(89)).values()) + 9)


class CliModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def run_mode(self, mode, fake, *extra, env=None):
        with patched(fake):
            return run_cli("--username", "octocat", "--activity-mode", mode, *SPAN, *TINY, "--output", str(self.dir / f"{mode}.gif"),
                           *extra, env={"GITHUB_TOKEN": TOKEN, **(env or {})})

    def test_both_modes_end_to_end_with_honest_labels(self):
        fake = dataset(private=True)
        code, out, err = self.run_mode("commits", fake)
        self.assertEqual(code, 0, err)
        for needle in ("commits (daily commit counts only)", "GitHub's own totals", "contributions", "verified: partial",
                       "private : 9 commit(s)", "from the GitHub GraphQL API"):
            self.assertIn(needle, out)
        code, out, err = self.run_mode("contributions", fake)
        self.assertEqual(code, 0, err)
        self.assertIn("contributions (GitHub's contribution graph: commits, issues, pull requests, reviews", out)
        self.assertNotIn("commits (daily commit counts only)", out)
        self.assertIn("verified: verified", out)
        for mode in ("commits", "contributions"):
            self.assertTrue((self.dir / f"{mode}.gif").exists())
            self.assertTrue((self.dir / f"{mode}.png").exists())
        self.assertNotEqual((self.dir / "commits.gif").read_bytes(), (self.dir / "contributions.gif").read_bytes())

    def test_option_validation_and_plumbing(self):
        fake = dataset()
        for argv, message in (
            (["--activity-mode", "nonsense"], "activity-mode must be one of"),
            (["--activity-mode", "commits", "--source", "demo"], "needs source 'github'"),
            (["--max-repositories", "0"], "max-repositories"),
            (["--max-repositories", "101"], "max-repositories"),
        ):
            with self.subTest(argv=argv), patched(fake):
                code, _, err = run_cli("--username", "octocat", *argv, "-q", env={"GITHUB_TOKEN": TOKEN})
                self.assertEqual(code, 2, err)
                self.assertIn(message, err)
        code, _, err = run_cli("--username", "octocat", "--max-repositories", "many", env={"GITHUB_TOKEN": TOKEN})
        self.assertEqual(code, 2)  # argparse rejects a non-number
        seen = {}

        def spy(request, **kw):
            seen["request"] = request
            return generate_demo_series(days=30)

        with mock.patch("commit_rider.cli.load_series", spy):
            code, _, err = run_cli("--username", "octocat", "--activity-mode", "COMMITS", "--max-repositories", "40", "--allow-unverified",
                                   "--output", str(self.dir / "p.gif"), *TINY, "-q", env={"GITHUB_TOKEN": TOKEN})
        self.assertEqual(code, 0, err)
        r = seen["request"]
        self.assertEqual((r.activity_mode, r.max_repositories, r.allow_unverified, r.source), ("commits", 40, True, "github"))

    def test_config_file_can_carry_the_mode_and_flags_override_it(self):
        config = self.dir / "cfg.json"
        config.write_text(json.dumps({"activity-mode": "commits", "max-repositories": 30, "theme": "snow"}))
        seen = []
        with mock.patch("commit_rider.cli.load_series", lambda request, **kw: seen.append(request) or generate_demo_series(days=30)):
            run_cli("--username", "octocat", "--config", str(config), "--output", str(self.dir / "a.gif"), *TINY, "-q", env={"GITHUB_TOKEN": TOKEN})
            run_cli("--username", "octocat", "--config", str(config), "--activity-mode", "contributions", "--output", str(self.dir / "b.gif"),
                    *TINY, "-q", env={"GITHUB_TOKEN": TOKEN})
        self.assertEqual([(r.activity_mode, r.max_repositories) for r in seen], [("commits", 30), ("contributions", 30)])

    def test_rejected_data_exits_4_with_the_reason_and_draws_nothing(self):
        fake = FakeGitHub([Repo({day(1): 2})], commit_total_delta=3)
        code, _, err = self.run_mode("commits", fake, "-q")
        self.assertEqual(code, 4)
        self.assertIn("failed verification", err)
        self.assertFalse((self.dir / "commits.gif").exists())
        code, out, err = self.run_mode("commits", FakeGitHub([Repo({day(1): 2})], commit_total_delta=3), "--allow-unverified")
        self.assertEqual(code, 0, err)
        self.assertIn("NOT verified", out)


class ActionModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.env = {"INPUT_USERNAME": "octocat", "INPUT_TOKEN": TOKEN, "INPUT_WIDTH": "320", "INPUT_HEIGHT": "96", "INPUT_FPS": "6",
                    "INPUT_DURATION": "2", "INPUT_OUTPUT": str(self.dir / "ride.gif"), "GITHUB_OUTPUT": str(self.dir / "out"),
                    "GITHUB_STEP_SUMMARY": str(self.dir / "summary.md")}

    def run_mode(self, mode, fake, **extra):
        with patched(fake), mock.patch("commit_rider.action.dt", wraps=dt) as clock:
            clock.datetime = mock.Mock(wraps=dt.datetime)
            clock.datetime.now.return_value = dt.datetime(2026, 3, 31, 12, tzinfo=dt.timezone.utc)
            code, out = run_action({**self.env, "INPUT_ACTIVITY_MODE": mode, "INPUT_DAYS": "90", **extra})
        outputs = dict(line.split("=", 1) for line in (self.dir / "out").read_text().splitlines()) if (self.dir / "out").exists() else {}
        return code, out, outputs

    def test_commit_mode_outputs_and_summary_come_from_the_actual_data(self):
        fake = dataset(private=True)
        code, out, o = self.run_mode("commits", fake)
        self.assertEqual(code, 0, out)
        truth = fake.truth_commits(day(0), day(89))
        self.assertEqual((o["activity-mode"], o["username"], o["data-source"]), ("commits", "octocat", "github"))
        self.assertEqual((o["start-date"], o["end-date"], o["date-range"]), ("2026-01-01", "2026-03-31", "2026-01-01 to 2026-03-31"))
        self.assertEqual((o["total-commits"], o["total-activity"]), (str(sum(truth.values())),) * 2)
        self.assertEqual(o["total-contributions"], str(sum(fake.truth_contributions(day(0), day(89)).values())))
        self.assertNotEqual(o["total-commits"], o["total-contributions"])
        self.assertEqual(o["active-days"], str(sum(1 for n in truth.values() if n)))
        best = max(truth, key=lambda d: (truth[d], -d.toordinal()))
        self.assertEqual((o["highest-day"], o["highest-day-count"]), (best.isoformat(), str(truth[best])))
        self.assertEqual((o["verification"], o["unattributed-commits"]), ("partial", "9"))
        for line in ("Commit Rider: Generation successful", "Username: octocat", "Data source: GitHub GraphQL API", "Activity mode: commits",
                     "Date range: 2026-01-01 to 2026-03-31", f"Total commits: {sum(truth.values()):,}", "Active days:", "Highest activity day:",
                     "Verification: partial", "9 commit(s)", "GIF:"):
            self.assertIn(line, out)
        summary = (self.dir / "summary.md").read_text()
        self.assertIn("Total commits", summary)
        self.assertEqual(out.count(TOKEN), 1)  # only inside the ::add-mask:: command that tells the runner to hide it
        self.assertNotIn(TOKEN, summary)

    def test_contribution_mode_never_labels_contributions_as_commits(self):
        fake = dataset()
        code, out, o = self.run_mode("contributions", fake)
        self.assertEqual(code, 0, out)
        total = sum(fake.truth_contributions(day(0), day(89)).values())
        self.assertEqual((o["activity-mode"], o["total-contributions"], o["total-activity"]), ("contributions", str(total), str(total)))
        self.assertEqual(o["total-commits"], str(sum(fake.truth_commits(day(0), day(89)).values())))  # GitHub's commit total, for context
        self.assertIn(f"Total contributions: {total:,}", out)
        self.assertNotIn("Total commits:", out)
        self.assertIn("Activity mode: contributions (GitHub's contribution graph)", out)
        self.assertEqual(o["verification"], "verified")

    def test_demo_source_is_labelled_synthetic_and_has_no_commit_total(self):
        code, out = run_action({**self.env, "INPUT_SOURCE": "demo"})
        self.assertEqual(code, 0, out)
        o = dict(line.split("=", 1) for line in (self.dir / "out").read_text().splitlines())
        self.assertEqual((o["data-source"], o["activity-mode"], o["total-commits"], o["verification"]), ("demo", "contributions", "", "not-applicable"))
        self.assertIn("demo (synthetic data, not real activity)", out)

    def test_inputs_are_validated_and_errors_never_fall_back(self):
        code, out, _ = self.run_mode("commit", dataset())
        self.assertEqual(code, 2)
        self.assertIn("::error title=Commit Rider::activity-mode must be one of", out)
        self.assertEqual(run_action({**self.env, "INPUT_ACTIVITY_MODE": "commits", "INPUT_SOURCE": "demo"})[0], 2)
        self.assertEqual(run_action({**self.env, "INPUT_MAX_REPOSITORIES": "lots"})[0], 2)
        self.assertEqual(run_action({**self.env, "INPUT_MAX_REPOSITORIES": "500"})[0], 2)
        self.assertEqual(run_action({**self.env, "INPUT_ALLOW_UNVERIFIED": "maybe"})[0], 2)
        bad = FakeGitHub([Repo({day(1): 2})], commit_total_delta=3)
        code, out, _ = self.run_mode("commits", bad)
        self.assertEqual(code, 4)
        self.assertIn("::error", out)
        self.assertFalse((self.dir / "ride.gif").exists())
        self.assertEqual(out.count(TOKEN), 1)  # masked once, never repeated
        code, out, o = self.run_mode("commits", FakeGitHub([Repo({day(1): 2})], commit_total_delta=3), INPUT_ALLOW_UNVERIFIED="true")
        self.assertEqual((code, o.get("verification")), (0, "unverified"))


class January2RegressionTests(unittest.TestCase):
    """v1.1.0 failed on a real account: "GitHub's commit data for the single day 2026-01-02 cannot be retrieved completely".

    GitHub's connection totalCount counts commits, so a day with one record of 150 commits looked "truncated".
    The model account has 150 + 3 commits on January 2 plus a day of only issues/reviews, so the modes differ.
    """

    START, END = dt.date(2026, 1, 1), dt.date(2026, 3, 31)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def load(self, fake, mode):
        with patched(fake):
            return load_series(DataRequest(username="octocat", token=TOKEN, activity_mode=mode, start=self.START, end=self.END))

    def test_commit_mode_rides_the_whole_quarter_in_one_request(self):
        fake = january_2_2026()
        series = self.load(fake, "commits")
        truth = fake.truth_commits(self.START, self.END)
        self.assertEqual({d.date: d.count for d in series.days}, truth)
        self.assertEqual(series.counts[1], 153)  # January 2: 150 + 3
        self.assertEqual((series.verification, series.total, series.commits_total), ("verified", sum(truth.values()), sum(truth.values())))
        self.assertEqual((len(fake.calls_of("commits")), len(fake.calls_of("calendar"))), (1, 0))  # no splitting, no calendar substitute

    def test_contribution_mode_on_the_same_account(self):
        fake = january_2_2026()
        series = self.load(fake, "contributions")
        self.assertEqual(series.counts[1], 157)  # 153 commits + 4 issues/reviews
        self.assertEqual((series.verification, series.total, series.contributions_total), ("verified", series.total, series.total))
        self.assertEqual(series.commits_total, sum(fake.truth_commits(self.START, self.END).values()))
        self.assertEqual({c["kind"] for c in fake.calls}, {"calendar"})

    def test_the_cli_succeeds_in_both_modes(self):
        fake = january_2_2026()
        for mode in ("commits", "contributions"):
            with self.subTest(mode=mode), patched(fake):
                out = self.dir / f"{mode}.gif"
                code, text, err = run_cli("--username", "octocat", "--activity-mode", mode, *SPAN, *TINY, "--output", str(out),
                                          env={"GITHUB_TOKEN": TOKEN})
                self.assertEqual(code, 0, err)
                self.assertTrue(out.exists())
                self.assertIn("verified: verified", text)

    def test_the_action_succeeds_in_both_modes(self):
        fake = january_2_2026()
        truth = fake.truth_commits(self.START, self.END)
        for mode in ("commits", "contributions"):
            with self.subTest(mode=mode), patched(fake), mock.patch("commit_rider.action.dt", wraps=dt) as clock:
                clock.datetime = mock.Mock(wraps=dt.datetime)
                clock.datetime.now.return_value = dt.datetime(2026, 3, 31, 12, tzinfo=dt.timezone.utc)
                out_file = self.dir / f"{mode}.out"
                code, text = run_action({"INPUT_USERNAME": "octocat", "INPUT_TOKEN": TOKEN, "INPUT_ACTIVITY_MODE": mode, "INPUT_DAYS": "90",
                                         "INPUT_WIDTH": "320", "INPUT_HEIGHT": "96", "INPUT_FPS": "6", "INPUT_DURATION": "2",
                                         "INPUT_OUTPUT": str(self.dir / f"{mode}-ride.gif"), "GITHUB_OUTPUT": str(out_file)})
                self.assertEqual(code, 0, text)
                o = dict(line.split("=", 1) for line in out_file.read_text().splitlines())
                self.assertEqual((o["activity-mode"], o["verification"], o["highest-day"]), (mode, "verified", "2026-01-02"))
                self.assertEqual(o["total-commits"], str(sum(truth.values())))
                self.assertEqual(o["highest-day-count"], "153" if mode == "commits" else "157")

    def test_demo_and_json_sources_are_unaffected(self):
        demo = load_series(DataRequest(source="demo"))
        sample = load_series(DataRequest(source="json", input_json=ROOT / "examples" / "sample-contributions.json"))
        self.assertEqual((demo.counts, demo.verification), (sample.counts, "not-applicable"))


class OverlayLabelTests(unittest.TestCase):
    def test_statistics_say_commits_in_commit_mode(self):
        days = tuple(ContributionDay(D0 + dt.timedelta(days=i), (i * 5) % 7) for i in range(60))
        commits = ContributionSeries(days=days, activity="commits", unattributed=4, source="github")
        contributions = ContributionSeries(days=days, source="github")
        self.assertEqual((compute_stats(commits).activity, compute_stats(commits).unattributed), ("commits", 4))
        self.assertEqual(compute_stats(contributions).activity, "contributions")
        s = small_settings(width=640, height=192, fps=6, duration=2.0, show_stats=True)
        from PIL import ImageChops, ImageStat

        def panel(series):
            return Renderer(series, s).render_frame(2).crop((0, 0, 330, 120))

        def diff(x, y):
            return sum(ImageStat.Stat(ImageChops.difference(x, y)).mean) / 3

        self.assertEqual(diff(panel(contributions), panel(contributions)), 0.0)  # identical labels: identical pixels
        self.assertGreater(diff(panel(commits), panel(contributions)), 0.5)  # "commits" vs "contributions" (+ the private note)


if __name__ == "__main__":
    unittest.main()
