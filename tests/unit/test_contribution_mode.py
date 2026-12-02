"""Contribution mode (GitHub's contribution calendar): parsing and verification against the totals."""

import datetime as dt
import unittest

from commit_rider.errors import APIResponseError, AuthenticationError, InconsistentDataError
from commit_rider.github.client import GitHubClient, TransportResponse
from commit_rider.github.parser import parse_calendar_response
from tests.fake_github import TOKEN, FakeGitHub, Repo

D0 = dt.date(2026, 1, 1)


def day(n):
    return D0 + dt.timedelta(days=n)


def busy_fake(**kw):
    repos = [Repo({day(i): 1 + i % 4 for i in range(0, 120, 2)}), Repo({day(i): 3 for i in range(5, 120, 9)})]
    other = {day(i): 1 + i % 3 for i in range(1, 120, 7)}
    return FakeGitHub(repos, other, **kw)


class CalendarVerificationTests(unittest.TestCase):
    def test_multiple_weeks_match_the_calendar_total_exactly(self):
        fake = busy_fake()
        start, end = dt.date(2026, 1, 5), dt.date(2026, 2, 15)  # six whole weeks, Monday to Sunday
        series = fake.client().fetch_contributions("octocat", start, end)
        self.assertEqual({d.date: d.count for d in series.days}, fake.truth_contributions(start, end))
        self.assertEqual((len(series), len(fake.calls)), (42, 1))
        self.assertEqual((series.total, series.reported_total, series.contributions_total), (series.total,) * 3)
        self.assertEqual((series.verification, series.activity, series.filled_days), ("verified", "contributions", 0))

    def test_leap_year_february_29(self):
        fake = FakeGitHub([Repo({dt.date(2028, 2, 29): 4, dt.date(2028, 3, 1): 2})], other={dt.date(2028, 2, 28): 1})
        series = fake.client().fetch_contributions("octocat", dt.date(2028, 2, 20), dt.date(2028, 3, 5))
        self.assertEqual(len(series), 15)
        self.assertEqual({d.date: d.count for d in series.days}[dt.date(2028, 2, 29)], 4)
        self.assertEqual(series.total, 7)

    def test_a_year_longer_than_365_days_is_fetched_in_verified_chunks(self):
        fake = FakeGitHub([Repo({dt.date(2028, 2, 29): 4, dt.date(2028, 12, 31): 5})])
        series = fake.client().fetch_contributions("octocat", dt.date(2028, 1, 1), dt.date(2028, 12, 31))
        self.assertEqual((len(series), series.total, len(fake.calls), series.verification), (366, 9, 2, "verified"))

    def test_zero_contributions(self):
        series = FakeGitHub([]).client().fetch_contributions("octocat", day(0), day(29))
        self.assertEqual((series.total, series.counts, series.verification), (0, [0] * 30, "verified"))

    def test_the_commit_total_comes_along_for_context(self):
        fake = FakeGitHub([Repo({day(1): 2}), Repo({day(2): 5}, private=True)], other={day(3): 9})
        series = fake.client().fetch_contributions("octocat", day(0), day(9))
        self.assertEqual((series.commits_total, series.total), (7, 16))  # 7 commits incl. private; 9 others

    def test_missing_days_are_rejected_in_strict_mode_and_warned_otherwise(self):
        fake = busy_fake(drop_days={day(3)})
        client = fake.client(strict=True)
        with self.assertRaises(InconsistentDataError) as ctx:
            client.fetch_contributions("octocat", day(0), day(29))
        self.assertIn("no entry for 1 day", str(ctx.exception))
        with self.assertLogs("commit_rider", level="WARNING") as logs:
            series = busy_fake(drop_days={day(3)}).client().fetch_contributions("octocat", day(0), day(29))  # library default: warn
        self.assertEqual((series.filled_days, series.verification), (1, "unverified"))
        self.assertTrue(any("no entry" in line for line in logs.output))

    def test_a_total_that_does_not_match_the_days_is_rejected_in_strict_mode(self):
        fake = busy_fake(calendar_total_delta=7)
        with self.assertRaises(InconsistentDataError) as ctx:
            fake.client(strict=True).fetch_contributions("octocat", day(0), day(29))
        self.assertIn("GitHub reports", str(ctx.exception))
        self.assertIn("allow-unverified", str(ctx.exception))
        with self.assertLogs("commit_rider", level="WARNING"):
            series = busy_fake(calendar_total_delta=7).client(strict=False).fetch_contributions("octocat", day(0), day(29))
        self.assertEqual(series.verification, "unverified")

    def test_calendars_padded_to_whole_weeks_are_understood_either_way(self):
        start, end = dt.date(2026, 1, 7), dt.date(2026, 1, 20)  # Wednesday to Tuesday
        for covers in (False, True):
            with self.subTest(total_covers_padding=covers):
                fake = FakeGitHub([Repo({dt.date(2026, 1, 5): 4, dt.date(2026, 1, 10): 2, dt.date(2026, 1, 22): 6})],
                                  pad_weeks=True, total_covers_padding=covers)
                series = fake.client(strict=True).fetch_contributions("octocat", start, end)
                self.assertEqual((len(series), series.total, series.verification), (14, 2, "verified"))
                self.assertEqual(any("padded" in note for note in series.notes), covers)

    def test_strictness_defaults(self):
        mismatch = busy_fake(calendar_total_delta=3)
        with self.assertLogs("commit_rider", level="WARNING"):
            self.assertEqual(mismatch.client().fetch_contributions("octocat", day(0), day(9)).verification, "unverified")  # v1.0.0 behaviour
        client = busy_fake(calendar_total_delta=3).client()
        client.strict = True
        with self.assertRaises(InconsistentDataError):
            client.fetch_contributions("octocat", day(0), day(9))

    def test_wrong_user_and_failures_are_errors(self):
        with self.assertRaises(InconsistentDataError):
            FakeGitHub([], returned_login="someone-else").client().fetch_contributions("octocat", day(0), day(9))
        client = GitHubClient(TOKEN, transport=lambda u, h, b, t: TransportResponse(401, {}, b"{}"), sleep=lambda s: None)
        with self.assertRaises(AuthenticationError):
            client.fetch_contributions("octocat", day(0), day(9))
        with self.assertRaises(APIResponseError):
            parse_calendar_response({"data": {"user": {"contributionsCollection": {"contributionCalendar": {"weeks": "x"}}}}})


if __name__ == "__main__":
    unittest.main()
