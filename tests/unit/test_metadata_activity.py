"""Documentation and metadata contracts for ``activity-mode`` (v1.1.0)."""

import unittest

import yaml

from tests.support import ROOT

ACTION = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class ActivityModeMetadataTests(unittest.TestCase):
    def test_action_inputs_are_wired_and_default_to_the_v1_behaviour(self):
        inputs = ACTION["inputs"]
        self.assertEqual(inputs["activity-mode"]["default"], "contributions")
        self.assertIs(inputs["activity-mode"]["required"], False)
        self.assertEqual((inputs["max-repositories"]["default"], inputs["allow-unverified"]["default"]), ("100", "false"))
        generate = next(s for s in ACTION["runs"]["steps"] if s.get("id") == "generate")
        self.assertEqual(generate["env"]["INPUT_ACTIVITY_MODE"], "${{ inputs.activity-mode }}")
        self.assertEqual(generate["env"]["INPUT_MAX_REPOSITORIES"], "${{ inputs.max-repositories }}")
        self.assertEqual(generate["env"]["INPUT_ALLOW_UNVERIFIED"], "${{ inputs.allow-unverified }}")
        # the v1.0.0 behaviour is intact: GitHub is still the default source and the built-in token the default
        self.assertEqual(inputs["source"]["default"], "github")
        self.assertEqual(inputs["token"]["default"], "${{ github.token }}")

    def test_distinct_outputs_for_contributions_commits_mode_user_range_and_path(self):
        outputs = set(ACTION["outputs"])
        for needed in ("total-contributions", "total-commits", "activity-mode", "username", "date-range", "path"):
            self.assertIn(needed, outputs)
        self.assertNotEqual(ACTION["outputs"]["total-commits"]["description"], ACTION["outputs"]["total-contributions"]["description"])

    def test_every_output_is_documented(self):
        text = read("docs/configuration.md")
        for name in ACTION["outputs"]:
            self.assertIn(f"`{name}`", text, f"output {name} is undocumented")

    def test_activity_mode_is_documented_in_every_guide(self):
        for rel in ("README.md", "docs/installation.md", "docs/configuration.md", "docs/troubleshooting.md", "CHANGELOG.md"):
            self.assertIn("activity-mode", read(rel), rel)
        self.assertIn("--activity-mode", read("README.md"))
        self.assertIn("--activity-mode", read("docs/configuration.md"))

    def test_example_workflows_demonstrate_both_modes(self):
        commits = yaml.safe_load(read("examples/workflows/commit-rider.yml"))
        contributions = yaml.safe_load(read("examples/workflows/commit-rider-contributions.yml"))
        for wf, mode in ((commits, "commits"), (contributions, "contributions")):
            steps = [s for job in wf["jobs"].values() for s in job["steps"]]
            self.assertTrue(steps[0]["uses"].startswith("actions/checkout@"))
            with_ = steps[1]["with"]
            self.assertEqual((with_["activity-mode"], with_["publish-branch"]), (mode, "output"))
            self.assertEqual(with_["username"], "${{ github.repository_owner }}")
            self.assertEqual(wf["permissions"], {"contents": "write"})
        self.assertNotIn("token", commits["jobs"]["generate"]["steps"][1]["with"])  # the built-in token is used

    def test_readme_explains_the_two_modes_and_never_equates_them(self):
        text = read("README.md")
        self.assertIn("| `activity-mode` | What creates the hills | Matches |", text)
        for needle in ("All eligible daily GitHub contributions", "Daily commit counts only", "GitHub decides which contributions qualify",
                       "not** all commits", "no fallback to demo data", "no token to create for public data"):
            self.assertIn(needle, text)
        self.assertNotIn("contributions are commits", text.lower())
        self.assertNotIn("every contribution is a commit", text.lower())

    def test_quick_start_leads_with_real_data_and_labels_the_demo_as_synthetic(self):
        text = read("README.md")
        quick = text[text.index("## Quick start"): text.index("## Installation")]
        self.assertLess(quick.index("--activity-mode"), quick.index("--source demo"))
        demo_part = quick[quick.index("Only want to look around"):]
        for word in ("synthetic", "not yours"):
            self.assertIn(word, demo_part)

    def test_authentication_docs_state_what_github_returns_and_the_private_limit(self):
        text = read("docs/installation.md")
        for needle in ("What GitHub returns, per mode", "unattributed-commits", "Not drawn and never guessed", "read:user",
                       "has *not* been verified", "Live data check"):
            self.assertIn(needle, text)
        security = read("SECURITY.md")
        for field in ("occurredAt", "commitCount", "isRestricted"):
            self.assertIn(field, security)

    def test_changelog_declares_the_version_and_backward_compatibility(self):
        text = read("CHANGELOG.md")
        self.assertIn("## [1.1.0]", text)
        self.assertIn("Backward compatible", text)
        self.assertIn("pinned the *exact* set of Action outputs", text)  # the one assertion change is disclosed


if __name__ == "__main__":
    unittest.main()
