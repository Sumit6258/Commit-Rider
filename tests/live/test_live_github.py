"""OPTIONAL live test against the real GitHub API. Skipped unless explicitly enabled.

    COMMIT_RIDER_LIVE=1 GITHUB_TOKEN=... python -m pytest tests/live -v

Optional: COMMIT_RIDER_LIVE_USER (default Sumit6258), COMMIT_RIDER_LIVE_DAYS (default 365),
COMMIT_RIDER_LIVE_RENDER=1 to also render the two GIFs into a temporary directory.
Ordinary CI never runs this: it needs credentials and the network.
"""

import importlib.util
import os
import sys
import tempfile
import unittest

from commit_rider.sources import resolve_token
from tests.support import ROOT

ENABLED = os.environ.get("COMMIT_RIDER_LIVE") == "1" and bool(resolve_token(os.environ))


@unittest.skipUnless(ENABLED, "set COMMIT_RIDER_LIVE=1 and a GitHub token (GITHUB_TOKEN or COMMIT_RIDER_TOKEN) to run live tests")
class LiveGitHubTests(unittest.TestCase):
    def test_real_account_both_activity_modes(self):
        spec = importlib.util.spec_from_file_location("live_check", ROOT / "tools" / "live_check.py")
        tool = importlib.util.module_from_spec(spec)
        sys.modules["live_check"] = tool
        spec.loader.exec_module(tool)
        with tempfile.TemporaryDirectory() as out:
            report = tool.run_live_check(
                os.environ.get("COMMIT_RIDER_LIVE_USER", "Sumit6258"),
                days=int(os.environ.get("COMMIT_RIDER_LIVE_DAYS", "365")),
                out_dir=out,
                render=os.environ.get("COMMIT_RIDER_LIVE_RENDER") == "1",
                token=resolve_token(os.environ),
            )
        failed = [c for c in report["checks"] if not c["ok"]]
        self.assertEqual(failed, [], "\n".join(f"{c['name']}: {c['detail']}" for c in failed))


if __name__ == "__main__":
    unittest.main()
