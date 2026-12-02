"""The live-check tool itself, exercised end to end against the fake GitHub server (no network)."""

import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from PIL import Image

from commit_rider.errors import InconsistentDataError
from tests.fake_github import TOKEN, FakeGitHub, Repo, january_2_2026
from tests.support import ROOT, small_settings

spec = importlib.util.spec_from_file_location("live_check", ROOT / "tools" / "live_check.py")
live_check = importlib.util.module_from_spec(spec)
sys.modules["live_check"] = live_check  # required so @dataclass can resolve its module namespace
spec.loader.exec_module(live_check)

END = dt.date(2026, 6, 30)
D0 = END - dt.timedelta(days=119)
TINY = small_settings(width=320, height=96, fps=6, duration=2.0)


def day(n):
    return D0 + dt.timedelta(days=n)


def realistic(**kw):
    """Busy stretches, quiet stretches, a holiday: the shape of a real year."""
    def busy(i):
        return (i // 12) % 3 != 2  # two busy blocks of twelve days, then a quiet one

    repos = [Repo({day(i): 2 + (i * 5) % 6 for i in range(120) if busy(i)}),
             Repo({day(i): 1 + i % 3 for i in range(3, 120, 7) if busy(i)}),
             Repo({day(40): 5, day(41): 4}, private=True)]
    other = {day(i): 1 + i % 4 for i in range(1, 120, 5)}
    return FakeGitHub(repos, other, **kw)


class LiveCheckToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def run_tool(self, fake, **kw):
        return live_check.run_live_check("octocat", days=120, end=END, out_dir=self.out, settings=TINY,
                                         client_factory=lambda token: fake.client(), token=TOKEN, **kw)

    def test_all_checks_pass_on_consistent_data_and_both_gifs_are_produced(self):
        report = self.run_tool(realistic())
        failed = [c for c in report["checks"] if not c["ok"]]
        self.assertEqual(failed, [])
        self.assertTrue(report["all_checks_passed"])
        for mode in ("contributions", "commits"):
            gif = self.out / f"commit-rider-real-{mode}.gif"
            self.assertTrue(gif.exists() and gif.with_suffix(".png").exists())
            with Image.open(gif) as im:
                self.assertEqual((im.size, im.info["loop"]), ((320, 96), 0))
        self.assertEqual(report["commits"]["verification"], "partial")  # the private repository is aggregate-only
        self.assertEqual(report["commits"]["unattributed_private_commits"], 9)
        self.assertEqual(report["contributions"]["verification"], "verified")
        self.assertGreater(report["contributions"]["total_ridden"], report["commits"]["total_ridden"])
        names = " ".join(c["name"] for c in report["checks"])
        for expected in ("no synthetic data", "identical date boundaries", "not counted as commits", "different terrain", "zero activity",
                         "terrain height follows", "GIF is valid"):
            self.assertIn(expected, names)

    def test_pagination_indicators_are_reported_for_the_january_2_account(self):
        for meaning, expected in (("commits", "commits"), ("nodes", "records")):
            with self.subTest(connection_total=meaning):
                fake = january_2_2026(connection_total=meaning)
                report = live_check.run_live_check("octocat", days=90, end=dt.date(2026, 3, 31), out_dir=self.out, settings=TINY, render=False,
                                                   client_factory=lambda token: fake.client(), token=TOKEN)
                self.assertEqual([c for c in report["checks"] if not c["ok"]], [])
                d = report["commits"]["diagnostics"]
                self.assertEqual((d["total_count_means"], d["connections_with_next_page"], d["windows_split"]), (expected, 0, 0))
                names = " ".join(c["name"] for c in report["checks"])
                for needle in ("hasNextPage", "totalCount observed", "one-day UTC shift"):
                    self.assertIn(needle, names)
                text = json.dumps(report)
                for identity in ("nameWithOwner", "github.com/", "isPrivate"):
                    self.assertNotIn(identity, text)

    def test_the_report_is_written_and_contains_no_secrets(self):
        self.run_tool(realistic())
        text = (self.out / "live-check-report.json").read_text()
        self.assertEqual(json.loads(text)["username"], "octocat")
        self.assertNotIn(TOKEN, text)
        for private_detail in ("nameWithOwner", "github.com/", "isPrivate"):
            self.assertNotIn(private_detail, text)

    def test_inconsistent_data_fails_loudly(self):
        with self.assertRaises(InconsistentDataError):
            self.run_tool(FakeGitHub([Repo({day(3): 2})], commit_total_delta=4), render=False)

    def test_identical_activity_gives_identical_terrain(self):
        report = self.run_tool(FakeGitHub([Repo({day(i): 1 + i % 5 for i in range(120) if (i // 10) % 2 == 0})]), render=False)
        names = [c["name"] for c in report["checks"]]
        self.assertIn("the two modes produce identical terrain when the activity is identical", names)
        self.assertTrue(report["all_checks_passed"])

    def test_main_reports_a_missing_token_without_printing_anything_secret(self):
        err = StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(err), redirect_stdout(StringIO()):
            code = live_check.main(["--username", "octocat", "--out-dir", str(self.out)])
        self.assertEqual(code, 2)
        self.assertIn("No GitHub token found", err.getvalue())
        self.assertIn("do not paste it on the command line", err.getvalue())

    def test_main_end_to_end_with_a_token_from_the_environment(self):
        fake = realistic()
        out = StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN}, clear=True), redirect_stdout(out), redirect_stderr(StringIO()), \
                mock.patch.object(live_check, "GitHubClient", lambda token, **kw: fake.client()):
            code = live_check.main(["--username", "octocat", "--days", "120", "--end", END.isoformat(), "--out-dir", str(self.out), "--no-render"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("[pass]", out.getvalue())
        self.assertNotIn("[FAIL]", out.getvalue())
        self.assertNotIn(TOKEN, out.getvalue())

    def test_markdown_summary(self):
        text = live_check.render_markdown(self.run_tool(realistic(), render=False))
        self.assertIn("| Check | Result | Detail |", text)
        self.assertIn("pass", text)


if __name__ == "__main__":
    unittest.main()
