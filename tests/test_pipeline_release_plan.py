"""The plan of the release part ``github-release``: which tag signatures it accepts, and what it gives the jobs that build
and publish."""

from __future__ import annotations

import unittest

from tests.pipeline_fixtures import git
from tests.release_fixtures import (CONFIGURATION, CONSUMER, PART, SIGNERS, SSH_KEYGEN, GitHubStandIn, Outcome, ReleaseFixture,
                                    configuration)


@unittest.skipUnless(SSH_KEYGEN, "a signed fixture tag needs ssh-keygen")
class SignatureTests(ReleaseFixture):
    """A matching tag publishes only with a valid signature of a key that the default branch allows, bound to the tag
    object and name, and with a passed ``ci / verdict`` on the tagged commit."""

    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)
        self.maintainer, self.maintainer_line = self.key("maintainer")
        self.commit({CONFIGURATION: configuration(), SIGNERS: self.maintainer_line, "dist/tool.zip": "the artefact\n"})
        self.publish_main()
        self.github.hold_verdict(self.repository_head())

    def plan_with_api(self, ref: str, *arguments: str, start: bool = False) -> Outcome:
        run = self.start_program if start else self.run_program
        return run("plan", "--ref", ref, "--repository", CONSUMER, "--api-url", self.github.url, *arguments)

    def failed(self, outcome, reason: str) -> None:
        self.assertEqual(1, outcome.status, outcome.stdout + outcome.stderr)
        self.assertNotIn("plan", outcome.outputs, "a failed plan gives the later jobs nothing to run on")
        self.assertIn("**Failed.** Nothing is published: ", outcome.summary)
        self.assertIn(reason, outcome.summary)
        self.assertIn(reason, outcome.stdout)

    def test_a_started_plan_for_a_matching_tag_with_a_valid_signature_and_verdict_publishes(self) -> None:
        commit = self.repository_head()
        self.tag("v1.0.0", key=self.maintainer)
        tag_object = git(self.repository, "rev-parse", "refs/tags/v1.0.0")
        outcome = self.plan_with_api("refs/tags/v1.0.0", start=True)
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        part = outcome.part
        self.assertEqual((True, "v1.0.0", tag_object, commit), (part["run"], part["tag"], part["tag-object"], part["commit"]))
        self.assertEqual("the tag `v1.0.0` matches `v*` and carries a valid signature of an allowed key", part["reason"])
        self.assertIn("The tag `v1.0.0` is released", outcome.summary)
        self.assertIn(commit, outcome.summary)

    def test_a_signed_tag_object_pushed_under_another_tag_name_fails_the_plan(self) -> None:
        self.tag("v1.0.0-rc1", key=self.maintainer)
        tag_object = git(self.repository, "rev-parse", "refs/tags/v1.0.0-rc1")
        git(self.repository, "update-ref", "refs/tags/v1.0.0", tag_object)
        self.failed(self.plan_with_api("refs/tags/v1.0.0"), f"the tag object `{tag_object}` names the tag `v1.0.0-rc1`, not `v1.0.0`.")

    def test_a_tagged_commit_without_a_passed_verdict_fails_the_plan(self) -> None:
        commit = self.repository_head()
        self.tag("v1.0.0", key=self.maintainer)
        for label, runs, reason in (
            ("missing", [], f"the commit `{commit}` has no completed `ci / verdict` check run."),
            ("in_progress", [{"id": 1, "name": "ci / verdict", "status": "in_progress", "conclusion": None, "app": {"id": 15368}}],
             f"the `ci / verdict` check run of commit `{commit}` has not completed (in_progress)."),
            ("failure", [{"id": 1, "name": "ci / verdict", "status": "completed", "conclusion": "failure", "app": {"id": 15368}}],
             f"the `ci / verdict` check run of commit `{commit}` concluded `failure`, not `success`."),
            ("other app", [{"id": 1, "name": "ci / verdict", "status": "completed", "conclusion": "success", "app": {"id": 99999}}],
             f"the commit `{commit}` has no completed `ci / verdict` check run."),
        ):
            with self.subTest(verdict=label):
                self.github.check_runs[commit] = runs
                self.failed(self.plan_with_api("refs/tags/v1.0.0"), reason)

    def test_a_matching_tag_without_a_signature_publishes_nothing_and_fails_with_the_reason(self) -> None:
        self.tag("v1.0.0", annotated=True)
        self.failed(self.plan_with_api("refs/tags/v1.0.0"), "the tag `v1.0.0` carries no valid signature of a key in `.github/allowed_signers` on the default branch `main`")

    def test_a_matching_lightweight_tag_publishes_nothing_and_fails_with_the_reason(self) -> None:
        self.tag("v1.0.0", annotated=False)
        self.failed(self.plan_with_api("refs/tags/v1.0.0"), "the tag `v1.0.0` is not an annotated tag, so it carries no signature")

    def test_a_matching_tag_signed_with_a_key_that_is_not_allowed_publishes_nothing_and_fails(self) -> None:
        stranger, _ = self.key("stranger")
        self.tag("v1.0.0", key=stranger)
        self.failed(self.plan_with_api("refs/tags/v1.0.0"), "the tag `v1.0.0` carries no valid signature of a key in `.github/allowed_signers` on the default branch `main`")

    def test_a_tagged_commit_that_allows_its_own_key_does_not_approve_its_tag(self) -> None:
        stranger, stranger_line = self.key("stranger")
        self.commit({SIGNERS: self.maintainer_line + stranger_line})  # on the tagged commit only: origin/main stays behind
        self.github.hold_verdict(self.repository_head())
        self.tag("v1.0.0", key=stranger)
        self.failed(self.plan_with_api("refs/tags/v1.0.0"), "the tag `v1.0.0` carries no valid signature")
        self.publish_main()
        self.assertEqual(0, self.plan_with_api("refs/tags/v1.0.0").status, "once the default branch allows the key, the tag is released")

    def test_a_default_branch_without_the_allowed_signers_file_fails_with_the_reason(self) -> None:
        self.commit({SIGNERS: None})
        self.publish_main()
        self.tag("v1.0.0", key=self.maintainer)
        self.failed(self.plan_with_api("refs/tags/v1.0.0"), "the default branch `main` holds no file `.github/allowed_signers`")

    def test_a_checkout_without_the_default_branch_fails_with_the_reason(self) -> None:
        self.tag("v1.0.0", key=self.maintainer)
        self.failed(self.plan_with_api("refs/tags/v1.0.0", "--default-branch", "trunk"), "the checkout holds no default branch `origin/trunk`")

    def test_a_tag_that_does_not_exist_in_the_checkout_fails_with_the_reason(self) -> None:
        self.failed(self.plan_with_api("refs/tags/v9.9.9"), "the checkout holds no tag `v9.9.9`")

    def test_a_signed_tag_that_matches_no_pattern_publishes_nothing_and_passes(self) -> None:
        self.tag("candidate", key=self.maintainer)
        outcome = self.plan_with_api("refs/tags/candidate")
        self.assertEqual((0, False), (outcome.status, outcome.part["run"]))


@unittest.skipUnless(SSH_KEYGEN, "a signed fixture tag needs ssh-keygen")
class BuildPlanTests(ReleaseFixture):
    """What the plan gives the job that collects the files and the job that publishes them."""

    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)

    def plan(self, ref: str, *arguments: str) -> Outcome:
        return self.run_program("plan", "--ref", ref, "--repository", CONSUMER, "--api-url", self.github.url, *arguments)

    def released(self, text: str) -> dict:
        maintainer, line = self.key(f"maintainer-{len(list(self.keys.iterdir()))}")
        commit = self.commit({CONFIGURATION: text, SIGNERS: line})
        self.publish_main()
        self.github.hold_verdict(commit)
        tag = f"v1.0.{len(list(self.keys.iterdir()))}"
        self.tag(tag, key=maintainer)
        outcome = self.plan(f"refs/tags/{tag}")
        self.assertEqual(0, outcome.status, outcome.summary)
        return outcome.part

    def test_without_a_script_the_tracked_files_are_published_as_they_are_from_the_default_runner(self) -> None:
        part = self.released(configuration(files="[dist/tool.zip, docs/manual.pdf]"))
        self.assertEqual(("", "ubuntu-26.04", [], "dist/tool.zip\ndocs/manual.pdf"), (part["script"], part["runner"], part["setups"], part["files"]))
        self.assertEqual({"tags": ["v*"], "allowed-signers": SIGNERS, "files": ["dist/tool.zip", "docs/manual.pdf"]}, part["config"])

    def test_a_script_runs_after_its_setups_in_the_listed_order_on_the_named_runner(self) -> None:
        part = self.released(configuration("    script: ci/build-release.sh\n    setups: [dotnet-10, python-3.14]\n    runner-label: windows-2025\n"))
        self.assertEqual(("ci/build-release.sh", "windows-2025"), (part["script"], part["runner"]))
        self.assertEqual([{"tool": "dotnet", "version": "10.0.x"}, {"tool": "python", "version": "3.14"}], part["setups"])

    def test_the_title_is_the_tag_unless_the_configuration_gives_one(self) -> None:
        self.assertRegex(self.released(configuration())["title"], r"^v1\.0\.\d+$")
        self.assertRegex(self.released(configuration('    title: "Tool {version} ({tag})"\n'))["title"], r"^Tool 1\.0\.\d+ \(v1\.0\.\d+\)$")

    def test_the_plan_names_the_file_of_the_release_notes_and_no_file_without_the_setting(self) -> None:
        self.assertEqual("", self.released(configuration())["notes"])
        self.commit({"docs/notes.md": "## Changes\n\nA fix.\n"})
        part = self.released(configuration("    notes: docs/notes.md\n"))
        self.assertEqual(("docs/notes.md", "docs/notes.md"), (part["notes"], part["config"]["notes"]))

    def test_the_summary_of_the_plan_names_the_release_notes(self) -> None:
        maintainer, line = self.key()
        commit = self.commit({CONFIGURATION: configuration("    notes: NOTES.md\n"), SIGNERS: line, "NOTES.md": "A fix.\n"})
        self.publish_main()
        self.github.hold_verdict(commit)
        self.tag("v1.0.0", key=maintainer)
        self.assertIn("The release notes are the file `NOTES.md` of the tagged commit.", self.plan("refs/tags/v1.0.0").summary)

    def test_release_notes_that_the_tagged_commit_does_not_hold_or_that_github_cannot_take_fail_the_plan(self) -> None:
        maintainer, line = self.key()
        self.commit({CONFIGURATION: configuration("    notes: docs/notes.md\n"), SIGNERS: line})
        self.publish_main()
        cases = {"v3.0.0": (lambda: None, "holds no file `docs/notes.md`; the release notes are a tracked file of that commit."),
                 "v3.0.1": (lambda: (self.repository / "docs").mkdir() or (self.repository / "docs" / "notes.md").write_bytes(b"caf\xe9\n"), "is not UTF-8 text."),
                 "v3.0.2": (lambda: (self.repository / "docs" / "notes.md").write_text("x" * 125001, encoding="utf-8"), "holds 125001 characters; a release takes at most 125000.")}
        for tag, (prepare, reason) in cases.items():
            with self.subTest(reason=reason):
                prepare()
                commit = self.commit({})
                self.github.hold_verdict(commit)
                self.tag(tag, key=maintainer)
                outcome = self.plan(f"refs/tags/{tag}")
                self.assertEqual(1, outcome.status, outcome.summary)
                self.assertNotIn("plan", outcome.outputs)
                self.assertIn(f"`{commit}`", outcome.summary)
                self.assertIn(reason, outcome.summary)
        (self.repository / "docs" / "notes.md").write_text("é" * 125000, encoding="utf-8")
        commit = self.commit({})
        self.github.hold_verdict(commit)
        self.tag("v3.0.3", key=maintainer)
        self.assertEqual(0, self.plan("refs/tags/v3.0.3").status, "the limit counts characters, not bytes")

    def test_release_notes_come_from_the_tagged_commit_and_not_from_a_later_one(self) -> None:
        maintainer, line = self.key()
        commit = self.commit({CONFIGURATION: configuration("    notes: NOTES.md\n"), SIGNERS: line})
        self.publish_main()
        self.github.hold_verdict(commit)
        self.tag("v4.0.0", key=maintainer)
        self.commit({"NOTES.md": "Written after the tag.\n"})
        outcome = self.plan("refs/tags/v4.0.0")
        self.assertEqual(1, outcome.status)
        self.assertIn("holds no file `NOTES.md`", outcome.summary)

    def test_the_plan_lists_the_earlier_matching_tags_that_the_released_commit_reaches_nearest_first(self) -> None:
        maintainer, line = self.key()
        self.commit({CONFIGURATION: configuration(tags='["v*", "release/*"]'), SIGNERS: line})
        self.publish_main()
        self.tag("v0.9.0", annotated=False)
        self.commit({"a.txt": "a\n"})
        self.tag("release/0.9.5")
        c100 = self.commit({"b.txt": "b\n"})
        self.github.hold_verdict(c100)
        self.tag("v1.0.0", key=maintainer)
        self.tag("candidate")  # matches no pattern
        git(self.repository, "checkout", "--quiet", "-b", "side")
        self.commit({"side.txt": "side\n"})
        self.tag("v1.5.0")  # not reachable from the released commit
        git(self.repository, "checkout", "--quiet", "main")
        c110 = self.commit({"c.txt": "c\n"})
        self.github.hold_verdict(c110)
        self.tag("nightly")
        self.tag("v1.1.0", key=maintainer)
        self.tag("v1.1.0-rc", annotated=False)  # on the released commit itself, so not earlier
        part = self.plan("refs/tags/v1.1.0").part
        self.assertEqual(["v1.0.0", "release/0.9.5", "v0.9.0"], part["earlier-tags"])
        self.assertEqual(["release/0.9.5", "v0.9.0"], self.plan("refs/tags/v1.0.0").part["earlier-tags"])
        git(self.repository, "tag", "-d", "v0.9.0", "release/0.9.5")
        self.assertEqual([], self.plan("refs/tags/v1.0.0").part["earlier-tags"], "a first release has no earlier tag")

    def test_a_setting_of_the_script_s_job_without_a_script_and_two_files_of_one_name_fail_the_plan(self) -> None:
        for text, reason in ((configuration("    setups: [python-3.14]\n"), f"parts.{PART}.setups: names setups for `script`, which the part does not state"),
                             (configuration("    runner-label: windows-2025\n"), f"parts.{PART}.runner-label: names the runner of `script`, which the part does not state"),
                             (configuration(files="[dist/tool.zip, other/tool.zip]"), f"parts.{PART}.files: `dist/tool.zip` and `other/tool.zip` share the file name `tool.zip`"),
                             (configuration("    runner-label: self-hosted\n    script: ci/build.sh\n"), f"parts.{PART}.runner-label: does not match the pattern"),
                             (configuration("    script: ../build.sh\n"), f"parts.{PART}.script: does not match the pattern"),
                             (configuration(files="[../tool.zip]"), f"parts.{PART}.files[0]: does not match the pattern"),
                             (configuration("    notes: /etc/notes.md\n"), f"parts.{PART}.notes: does not match the pattern"),
                             (configuration(tags="[]"), f"parts.{PART}.tags: needs at least 1 item")):
            with self.subTest(reason=reason):
                self.commit({CONFIGURATION: text})
                self.tag(f"v2.0.{len(reason)}{len(text)}", annotated=False)
                outcome = self.plan(f"refs/tags/v2.0.{len(reason)}{len(text)}")
                self.assertEqual(1, outcome.status)
                self.assertIn(reason, outcome.summary)


if __name__ == "__main__":
    unittest.main()
