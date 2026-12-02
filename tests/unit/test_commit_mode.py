"""Commit-only mode: parsing, UTC aggregation, completeness, verification and the client."""

import datetime as dt
import json
import unittest

from commit_rider.errors import (
    APIResponseError,
    AuthenticationError,
    ConfigError,
    IncompleteDataError,
    InconsistentDataError,
    RateLimitError,
    UserNotFoundError,
)
from commit_rider.github.client import GitHubClient, TransportResponse
from commit_rider.github.commits import aggregate_commit_window, utc_date
from commit_rider.github.graphql import COMMIT_NODES_PER_PAGE, COMMITS_QUERY
from commit_rider.github.parser import parse_commit_response, parse_timestamp
from tests.fake_github import TOKEN, FakeGitHub, Repo

D0 = dt.date(2026, 1, 1)


def day(n: int) -> dt.date:
    return D0 + dt.timedelta(days=n)


def payload(repos, total, repositories=None, *, restricted=0, has_restricted=None, calendar_total=None, login="octocat"):
    """A commit-query response. ``repos`` is a list of repositories; each is a list of
    ``(timestamp, commitCount[, isRestricted])`` plus optionally a dict of page info overrides."""
    entries = []
    for repo in repos:
        nodes, page = (repo, {}) if isinstance(repo, list) else repo
        raw = [
            {"occurredAt": n[0], "commitCount": n[1], "isRestricted": n[2] if len(n) > 2 else False} for n in nodes
        ]
        entries.append({"contributions": {
            "totalCount": page.get("totalCount", len(raw)), "nodes": raw,
            "pageInfo": {"hasNextPage": page.get("hasNextPage", False), "endCursor": "x"}}})
    collection = {
        "totalCommitContributions": total,
        "totalRepositoriesWithContributedCommits": len(entries) if repositories is None else repositories,
        "restrictedContributionsCount": restricted,
        "commitContributionsByRepository": entries,
    }
    if has_restricted is not None:
        collection["hasAnyRestrictedContributions"] = has_restricted
    if calendar_total is not None:
        collection["contributionCalendar"] = {"totalContributions": calendar_total}
    return {"data": {"user": {"login": login, "contributionsCollection": collection}}}


def aggregate(repos, total, repositories=None, start=dt.date(2026, 3, 1), end=dt.date(2026, 3, 31), max_repositories=100, **kw):
    return aggregate_commit_window(parse_commit_response(payload(repos, total, repositories, **kw)), start, end, max_repositories)


class QueryTests(unittest.TestCase):
    def test_commit_query_uses_the_documented_fields_and_nothing_about_repositories(self):
        for needed in ("totalCommitContributions", "totalRepositoriesWithContributedCommits", "commitContributionsByRepository",
                       "maxRepositories", "occurredAt", "commitCount", "isRestricted", "hasNextPage", "endCursor", "totalCount"):
            self.assertIn(needed, COMMITS_QUERY)
        for private_detail in ("nameWithOwner", "repository", "url", "resourcePath", "message", "isPrivate", "owner"):
            self.assertNotIn(private_detail, COMMITS_QUERY)
        self.assertIn(f"first: {COMMIT_NODES_PER_PAGE}", COMMITS_QUERY)
        self.assertNotIn("after:", COMMITS_QUERY)  # no cursor is ever reused across repositories


class ParserTests(unittest.TestCase):
    def test_parses_nodes_flags_and_totals(self):
        w = parse_commit_response(payload([[("2026-03-05T00:00:00Z", 4), ("2026-03-06T00:00:00Z", 1, True)]], 5, 1,
                                          restricted=2, has_restricted=True, calendar_total=9))
        self.assertEqual((w.login, w.total_commits, w.repositories, w.restricted, w.has_restricted, w.calendar_total),
                         ("octocat", 5, 1, 2, True, 9))
        nodes = w.entries[0].nodes
        self.assertEqual([(n.count, n.restricted) for n in nodes], [(4, False), (1, True)])
        self.assertEqual((w.entries[0].total_count, w.entries[0].has_next_page), (2, False))

    def test_timestamps_are_aware_and_naive_ones_are_read_as_utc(self):
        self.assertEqual(parse_timestamp("2026-03-05T00:00:00Z").utcoffset(), dt.timedelta(0))
        self.assertEqual(parse_timestamp("2026-03-05T19:00:00-05:00").utcoffset(), dt.timedelta(hours=-5))
        self.assertEqual(parse_timestamp("2026-03-05T10:00:00").utcoffset(), dt.timedelta(0))
        for bad in ("yesterday", "", None, 20260305, "2026-13-45T00:00:00Z"):
            with self.subTest(bad=bad), self.assertRaises(APIResponseError):
                parse_timestamp(bad)

    def test_malformed_responses_are_rejected(self):
        good = payload([[("2026-03-05T00:00:00Z", 1)]], 1)
        broken = []
        for mutate in (
            lambda p: p["data"]["user"]["contributionsCollection"].update(commitContributionsByRepository={}),
            lambda p: p["data"]["user"]["contributionsCollection"].update(totalCommitContributions=-1),
            lambda p: p["data"]["user"]["contributionsCollection"].update(totalCommitContributions="3"),
            lambda p: p["data"]["user"]["contributionsCollection"].pop("totalRepositoriesWithContributedCommits"),
            lambda p: p["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["nodes"][0].update(commitCount=-4),
            lambda p: p["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["nodes"][0].update(commitCount=1.5),
            lambda p: p["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["nodes"][0].update(occurredAt="soon"),
            lambda p: p["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["pageInfo"].update(hasNextPage="no"),
            lambda p: p["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"].pop("nodes"),
            lambda p: p.update(data=[]),
        ):
            doc = json.loads(json.dumps(good))
            mutate(doc)
            broken.append(doc)
        for doc in broken:
            with self.subTest(doc=str(doc)[:60]), self.assertRaises(APIResponseError):
                parse_commit_response(doc)
        with self.assertRaises(UserNotFoundError):
            parse_commit_response({"data": {"user": None}})


class AggregationTests(unittest.TestCase):
    def test_a_node_holds_many_commits_and_counts_are_summed_not_nodes_counted(self):
        agg = aggregate([[("2026-03-02T00:00:00Z", 7)]], 7)
        self.assertEqual(agg.daily, {dt.date(2026, 3, 2): 7})
        self.assertEqual((agg.nodes_total, agg.problems, agg.unattributed), (7, [], 0))

    def test_several_repositories_on_the_same_day_are_summed(self):
        agg = aggregate([
            [("2026-03-02T00:00:00Z", 3), ("2026-03-09T00:00:00Z", 1)],
            [("2026-03-02T00:00:00Z", 4)],
            [("2026-03-02T00:00:00Z", 2), ("2026-03-10T00:00:00Z", 5)],
        ], 15)
        self.assertEqual(agg.daily, {dt.date(2026, 3, 2): 9, dt.date(2026, 3, 9): 1, dt.date(2026, 3, 10): 5})
        self.assertEqual(agg.problems, [])

    def test_timestamps_convert_to_the_utc_calendar_date(self):
        self.assertEqual(utc_date(parse_timestamp("2026-03-05T23:30:00-05:00")), dt.date(2026, 3, 6))
        self.assertEqual(utc_date(parse_timestamp("2026-03-06T02:00:00+09:00")), dt.date(2026, 3, 5))
        agg = aggregate([[("2026-03-05T23:30:00-05:00", 2), ("2026-03-06T02:00:00+09:00", 3)]], 5)
        self.assertEqual(agg.daily, {dt.date(2026, 3, 6): 2, dt.date(2026, 3, 5): 3})

    def test_empty_history_is_valid_and_verified(self):
        agg = aggregate([], 0, 0)
        self.assertEqual((agg.daily, agg.nodes_total, agg.problems, agg.notes, agg.incomplete), ({}, 0, [], [], None))

    def test_truncated_answers_are_incomplete_not_guessed(self):
        # more repositories exist than were returned
        three = [[("2026-03-02T00:00:00Z", 1)]] * 3
        self.assertIn("at most 3", aggregate(three, 5, 5, max_repositories=3).incomplete)
        # exactly at the limit and nothing more reported: complete
        self.assertIsNone(aggregate(three, 3, 3, max_repositories=3).incomplete)
        # a repository with more days than one page
        self.assertIn("one response page", aggregate([([("2026-03-02T00:00:00Z", 1)], {"hasNextPage": True})], 9).incomplete)
        self.assertIn("one response page", aggregate([([("2026-03-02T00:00:00Z", 1)], {"totalCount": 40})], 9).incomplete)

    def test_private_activity_reported_only_as_an_aggregate_is_disclosed_not_drawn(self):
        for evidence in ({"has_restricted": True}, {"restricted": 4}):
            with self.subTest(evidence=evidence):
                agg = aggregate([[("2026-03-02T00:00:00Z", 3)]], 8, 2, **evidence)
                self.assertEqual((agg.unattributed, agg.problems), (5, []))
                self.assertEqual(agg.daily, {dt.date(2026, 3, 2): 3})  # the private 5 are NOT invented into any day
                self.assertTrue(any("aggregate" in note for note in agg.notes))
        flagged = aggregate([[("2026-03-02T00:00:00Z", 3, True)]], 8, 1)
        self.assertEqual((flagged.unattributed, flagged.restricted_commits), (5, 3))

    def test_restricted_nodes_that_carry_counts_are_used_as_supplied(self):
        agg = aggregate([[("2026-03-02T00:00:00Z", 3, True), ("2026-03-03T00:00:00Z", 2, True)]], 5, 1)
        self.assertEqual(agg.daily, {dt.date(2026, 3, 2): 3, dt.date(2026, 3, 3): 2})
        self.assertEqual((agg.unattributed, agg.restricted_commits, agg.problems), (0, 5, []))

    def test_unexplained_differences_are_problems(self):
        fewer = aggregate([[("2026-03-02T00:00:00Z", 3)]], 8)  # GitHub says 8, we have 3, nothing explains it
        self.assertEqual(len(fewer.problems), 1)
        self.assertIn("no private-activity explanation", fewer.problems[0])
        more = aggregate([[("2026-03-02T00:00:00Z", 9)]], 8)
        self.assertIn("more than", more.problems[0])

    def test_repository_coverage_is_compared(self):
        missing = aggregate([[("2026-03-02T00:00:00Z", 3)]], 3, 4)  # 4 repos reported, 1 returned, no explanation
        self.assertTrue(any("repositories" in p for p in missing.problems))
        explained = aggregate([[("2026-03-02T00:00:00Z", 3)]], 3, 4, has_restricted=True)
        self.assertEqual(explained.problems, [])
        extra = aggregate([[("2026-03-02T00:00:00Z", 1)]] * 3, 3, 2)
        self.assertTrue(any("only 2" in p for p in extra.problems))

    def test_dates_outside_the_window_and_duplicate_records_are_problems(self):
        outside = aggregate([[("2026-02-27T00:00:00Z", 2), ("2026-03-02T00:00:00Z", 1)]], 3)
        self.assertTrue(any("outside" in p for p in outside.problems))
        self.assertEqual(outside.daily, {dt.date(2026, 3, 2): 1})
        dup = aggregate([[("2026-03-02T00:00:00Z", 1), ("2026-03-02T00:00:00Z", 1)]], 2)
        self.assertTrue(any("repeat a day" in p for p in dup.problems))
        # the same day in *different* repositories is normal, not a duplicate
        self.assertEqual(aggregate([[("2026-03-02T00:00:00Z", 1)], [("2026-03-02T00:00:00Z", 1)]], 2).problems, [])


class CommitClientTests(unittest.TestCase):
    def fetch(self, fake, start=day(0), end=day(59), **client_kwargs):
        return fake.client(**client_kwargs).fetch_commits("octocat", start, end)

    def test_multiple_repositories_aggregate_per_day_and_match_github(self):
        fake = FakeGitHub([Repo({day(0): 3, day(1): 2, day(5): 1}), Repo({day(1): 4, day(5): 6, day(40): 2}), Repo({day(40): 1})])
        series = self.fetch(fake)
        expected = fake.truth_commits(day(0), day(59))
        self.assertEqual({d.date: d.count for d in series.days}, expected)
        self.assertEqual((expected[day(1)], expected[day(5)], expected[day(40)]), (6, 7, 3))
        self.assertEqual((series.total, series.commits_total, series.reported_total, series.activity), (19, 19, 19, "commits"))
        self.assertEqual((series.verification, series.unattributed, series.repositories, series.source), ("verified", 0, 3, "github"))
        self.assertEqual(len(series), 60)  # exactly one record per date
        self.assertEqual([d.date for d in series.days], sorted({d.date for d in series.days}))
        self.assertEqual(len(fake.calls), 1)

    def test_one_repository_with_many_days(self):
        fake = FakeGitHub([Repo({day(i): 1 + i % 3 for i in range(0, 365)})])
        series = fake.client().fetch_commits("octocat", day(0), day(364))
        self.assertEqual(series.counts, [1 + i % 3 for i in range(365)])
        self.assertEqual(len(fake.calls), 5)  # 90-day windows: one request each, no splitting needed
        self.assertEqual(series.verification, "verified")

    def test_forty_commits_on_one_day_are_forty_not_one(self):
        series = self.fetch(FakeGitHub([Repo({day(3): 40})]))
        self.assertEqual(series.days[3].count, 40)
        self.assertEqual(series.total, 40)

    def test_issues_pull_requests_and_reviews_are_not_counted_as_commits(self):
        fake = FakeGitHub([Repo({day(3): 2, day(4): 1})], other={day(2): 5, day(3): 8, day(10): 4})
        commits = fake.client().fetch_commits("octocat", day(0), day(29))
        contributions = fake.client().fetch_contributions("octocat", day(0), day(29))
        self.assertEqual((commits.total, contributions.total), (3, 20))  # 3 commits + 17 other contributions
        self.assertEqual(commits.counts[2], 0)  # a day with only issues/PRs/reviews is a valley in commit mode
        self.assertEqual(contributions.counts[2], 5)
        self.assertEqual(commits.contributions_total, 20)  # GitHub's calendar total, for context
        self.assertEqual(contributions.commits_total, 3)  # GitHub's commit total, for context
        self.assertNotEqual(commits.counts, contributions.counts)

    def test_pagination_by_shrinking_the_window_never_reuses_a_cursor(self):
        fake = FakeGitHub([Repo({day(i): 1 for i in range(150)})])  # 150 daily nodes, one page holds 100
        series = fake.client(commit_window_days=365).fetch_commits("octocat", day(0), day(199))
        self.assertEqual(series.counts, [1] * 150 + [0] * 50)
        self.assertEqual(len(fake.calls), 3)  # whole range, then two halves
        self.assertTrue(all("after" not in call["query"] for call in fake.calls))
        self.assertTrue(all("cursor" not in json.dumps(call["variables"]) for call in fake.calls))
        self.assertEqual(series.verification, "verified")
        self.assertTrue(any("windows" in note for note in series.notes))

    def test_repository_limit_is_handled_by_splitting_until_complete(self):
        repos = [Repo({day(i): 1}) for i in range(7)]  # seven repositories, one commit each on days 0..6
        fake = FakeGitHub(repos)
        series = fake.client().fetch_commits("octocat", day(0), day(9), max_repositories=3)
        self.assertEqual(series.counts, [1] * 7 + [0] * 3)
        self.assertEqual(series.total, 7)
        self.assertEqual(len(fake.calls), 5)
        self.assertTrue(all(call["variables"]["maxRepositories"] == 3 for call in fake.calls))
        self.assertEqual(series.verification, "verified")

    def test_default_limit_is_100_and_more_than_25_repositories_are_all_counted(self):
        repos = [Repo({day(i % 28): 1}) for i in range(60)]  # 60 repositories: the old default of 25 would drop 35
        fake = FakeGitHub(repos)
        series = fake.client().fetch_commits("octocat", day(0), day(27))
        self.assertEqual(series.total, 60)
        self.assertEqual(fake.calls[0]["variables"]["maxRepositories"], 100)
        self.assertEqual(series.repositories, 60)

    def test_a_single_day_that_cannot_be_retrieved_completely_is_an_error(self):
        fake = FakeGitHub([Repo({day(2): 1}) for _ in range(5)])  # five repositories commit on the same day
        with self.assertRaises(IncompleteDataError) as ctx:
            fake.client().fetch_commits("octocat", day(0), day(3), max_repositories=3)
        self.assertIn("2026-01-03", str(ctx.exception))
        self.assertIn("rather than drawn incompletely", str(ctx.exception))

    def test_the_number_of_requests_is_bounded(self):
        fake = FakeGitHub([Repo({day(i): 1}) for i in range(10)])
        with self.assertRaises(IncompleteDataError) as ctx:
            fake.client(max_requests=2).fetch_commits("octocat", day(0), day(9), max_repositories=2)
        self.assertIn("More than 2 requests", str(ctx.exception))

    def test_private_commits_available_only_as_an_aggregate(self):
        fake = FakeGitHub([Repo({day(1): 2}), Repo({day(2): 5}, private=True)])
        series = fake.client().fetch_commits("octocat", day(0), day(9), include_private=True)
        self.assertEqual(series.counts[:4], [0, 2, 0, 0])  # the private 5 are not invented into a day
        self.assertEqual((series.commits_total, series.unattributed, series.verification), (7, 5, "partial"))
        self.assertEqual(series.restricted, 5)  # aggregate, only because include_private was asked
        self.assertTrue(any("aggregate" in note for note in series.notes))
        self.assertIsNone(fake.client().fetch_commits("octocat", day(0), day(9)).restricted)

    def test_nothing_about_private_repositories_is_ever_requested(self):
        fake = FakeGitHub([Repo({day(1): 2}, private=True)])
        fake.client().fetch_commits("octocat", day(0), day(9))
        for call in fake.calls:
            for forbidden in ("nameWithOwner", "isPrivate", "url", "resourcePath", "message"):
                self.assertNotIn(forbidden, call["query"])

    def test_restricted_nodes_that_come_with_counts_are_drawn_and_verified(self):
        fake = FakeGitHub([Repo({day(1): 2, day(3): 4}, private=True)], private_visible=True, restricted_nodes=True)
        series = fake.client().fetch_commits("octocat", day(0), day(9))
        self.assertEqual(series.counts[:5], [0, 2, 0, 4, 0])
        self.assertEqual((series.verification, series.unattributed), ("verified", 0))

    def test_totals_that_do_not_add_up_are_rejected_with_an_explanation(self):
        for delta in (4, -3):
            with self.subTest(delta=delta):
                fake = FakeGitHub([Repo({day(1): 2, day(2): 5})], commit_total_delta=delta)
                with self.assertRaises(InconsistentDataError) as ctx:
                    fake.client().fetch_commits("octocat", day(0), day(9))
                text = str(ctx.exception)
                self.assertIn("failed verification", text)
                self.assertIn("allow-unverified", text)
                self.assertIn("no animation was made", text)

    def test_unverified_data_is_allowed_only_explicitly_and_is_labelled(self):
        fake = FakeGitHub([Repo({day(1): 2, day(2): 5})], commit_total_delta=4)
        with self.assertLogs("commit_rider", level="WARNING") as logs:
            series = fake.client(strict=False).fetch_commits("octocat", day(0), day(9))
        self.assertEqual((series.verification, series.total), ("unverified", 7))
        self.assertTrue(any("no private-activity explanation" in line for line in logs.output))

    def test_the_returned_login_must_match_the_requested_one(self):
        fake = FakeGitHub([Repo({day(1): 2})], returned_login="someone-else")
        with self.assertRaises(InconsistentDataError) as ctx:
            fake.client().fetch_commits("octocat", day(0), day(9))
        self.assertIn("someone-else", str(ctx.exception))
        self.assertEqual(FakeGitHub([Repo({day(1): 2})], returned_login="OctoCat").client().fetch_commits("octocat", day(0), day(9)).username, "OctoCat")

    def test_empty_commit_history_is_a_valid_flat_series(self):
        fake = FakeGitHub([])
        series = self.fetch(fake)
        self.assertEqual((series.total, series.counts, series.verification, series.repositories), (0, [0] * 60, "verified", 0))

    def test_utc_conversion_and_date_boundaries(self):
        repos = [Repo({day(0): 2, day(5): 3, day(2): 1})]
        for offset in (0, -5, 9, 14):
            with self.subTest(offset=offset):
                series = FakeGitHub(repos, tz_offset_hours=offset).client().fetch_commits("octocat", day(0), day(5))
                self.assertEqual(series.counts, [2, 0, 1, 0, 0, 3])  # first and last day included, whatever the representation
                self.assertEqual(series.verification, "verified")

    def test_duplicate_records_are_rejected(self):
        fake = FakeGitHub([Repo({day(1): 2, day(2): 5})], duplicate_nodes=True)
        with self.assertRaises(InconsistentDataError) as ctx:
            fake.client().fetch_commits("octocat", day(0), day(9))
        self.assertIn("repeat a day", str(ctx.exception))

    def test_leap_year(self):
        fake = FakeGitHub([Repo({dt.date(2028, 2, 29): 6, dt.date(2028, 12, 31): 1})])
        series = fake.client().fetch_commits("octocat", dt.date(2028, 1, 1), dt.date(2028, 12, 31))
        self.assertEqual((len(series), series.total), (366, 7))
        self.assertEqual(series.days[59].date, dt.date(2028, 2, 29))
        self.assertEqual(series.days[59].count, 6)
        self.assertEqual(len(fake.calls), 5)  # 90-day windows

    def test_validation_of_arguments(self):
        client = FakeGitHub([]).client()
        for bad in (0, 101, -1):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                client.fetch_commits("octocat", day(0), day(9), max_repositories=bad)
        for ok in (1, 100):
            client.fetch_commits("octocat", day(0), day(9), max_repositories=ok)
        with self.assertRaises(ConfigError):
            client.fetch_commits("bad name!", day(0), day(9))
        with self.assertRaises(ConfigError):
            client.fetch_commits("octocat", day(9), day(0))

    def test_unknown_user_authentication_and_rate_limits_are_errors_never_a_silent_fallback(self):
        with self.assertRaises(UserNotFoundError):
            FakeGitHub([], login="someone").client().fetch_commits("octocat", day(0), day(9))
        for status, headers, exception in ((401, {}, AuthenticationError), (403, {"x-ratelimit-remaining": "0"}, RateLimitError)):
            with self.subTest(status=status):
                client = GitHubClient(TOKEN, transport=lambda u, h, b, t: TransportResponse(status, headers, b"{}"), sleep=lambda s: None)
                with self.assertRaises(exception):
                    client.fetch_commits("octocat", day(0), day(9))

    def test_the_token_is_only_ever_in_the_authorization_header(self):
        fake = FakeGitHub([Repo({day(1): 2})])
        fake.client().fetch_commits("octocat", day(0), day(9))
        for call in fake.calls:
            self.assertEqual(call["headers"]["Authorization"], f"Bearer {TOKEN}")
            self.assertNotIn(TOKEN, call["query"] + json.dumps(call["variables"]))


if __name__ == "__main__":
    unittest.main()
