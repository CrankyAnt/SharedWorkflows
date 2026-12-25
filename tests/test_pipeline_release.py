"""The release part ``github-release`` on fixture consumers with fixture tags and signatures: which tags it publishes
for, why it publishes nothing, how it collects the files and what it publishes."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import unittest

from tests import temporary_support
from tests.ci_policy_support import read_workflow
from tests.release_fixtures import (CHANGES, CONFIGURATION, CONSUMER, FULL_CHANGELOG, OWNER, PART, RELEASE_WORKFLOW, TOKEN, FixtureRelease, GitHubStandIn, Outcome, ReleaseFixture,
                                    configuration, kinds_configuration, release, release_kind)
from tests.workflow_commands import script_invocations


class NothingToPublishTests(ReleaseFixture):
    """A run that is no release: it publishes nothing and passes."""

    def nothing(self, outcome, reason: str) -> None:
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        self.assertEqual((False, reason), (outcome.part["run"], outcome.part["reason"]))
        self.assertEqual({"run", "reason"}, set(outcome.part), "a run that publishes nothing gives the jobs nothing to build or publish")
        self.assertIn("Nothing is published", outcome.summary)
        self.assertIn(reason, outcome.summary)

    def test_a_started_plan_for_a_tag_without_release_configuration_publishes_nothing_and_passes(self) -> None:
        self.commit({CONFIGURATION: "version: 1\n"})
        self.tag("v1.0.0", annotated=False)
        outcome = self.start_program("plan", "--ref", "refs/tags/v1.0.0")
        self.nothing(outcome, f"`{CONFIGURATION}` does not switch the part `{PART}` on")

    def test_a_repository_without_a_configuration_file_publishes_nothing_and_passes(self) -> None:
        self.commit({"README.md": "A consumer.\n"})
        self.tag("v1.0.0", annotated=False)
        self.nothing(self.plan("refs/tags/v1.0.0"), f"`{CONFIGURATION}` does not exist")

    def test_a_run_that_is_not_for_a_tag_publishes_nothing_and_passes(self) -> None:
        self.commit({CONFIGURATION: configuration()})
        for ref in ("refs/heads/main", "refs/pull/3/merge", ""):
            with self.subTest(ref=ref):
                self.nothing(self.plan(ref), "the run is not for a tag")

    def test_a_tag_that_does_not_match_a_configured_pattern_publishes_nothing_and_passes(self) -> None:
        self.commit({CONFIGURATION: configuration(tags='["v*", "release/*"]')})
        for tag in ("1.0.0", "candidate", "nightly/v1", "release/2026/1"):
            with self.subTest(tag=tag):
                self.tag(tag, annotated=False)
                self.nothing(self.plan(f"refs/tags/{tag}"), f"the tag `{tag}` matches none of the configured patterns `v*` and `release/*`")

    def test_a_configuration_file_that_does_not_match_its_schema_fails_with_every_mismatch(self) -> None:
        self.commit({CONFIGURATION: f"version: 1\nparts:\n  {PART}:\n    tags: v*\n    secret: TOKEN\n"})
        self.tag("v1.0.0", annotated=False)
        outcome = self.plan("refs/tags/v1.0.0")
        self.assertEqual(1, outcome.status)
        self.assertNotIn("plan", outcome.outputs)
        for line in (f"parts.{PART}.tags: expected a list, found a string", f"parts.{PART}.allowed-signers: is required", f"parts.{PART}.files: is required",
                     f"parts.{PART}.secret: is not a setting of the part {PART}"):
            self.assertIn(line, outcome.summary)


class PreflightTests(ReleaseFixture):
    """Before cloning, ``preflight`` decides from the ref and the configuration file on GitHub whether a release part
    matches."""

    SHA = "a" * 40

    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)

    def preflight(self, ref: str, *arguments: str, start: bool = False) -> Outcome:
        run = self.start_program if start else self.run_program
        return run("preflight", "--schemas", str(self.schemas), "--ref", ref, "--sha", self.SHA,
                   "--repository", CONSUMER, "--api-url", self.github.url, "--github-output", str(self.directory / "preflight-output"), *arguments)

    def test_a_local_build_tag_push_skips_and_manual_dispatch_reads_the_signed_tags_configuration(self) -> None:
        config = kinds_configuration({"name": "local", "tags": ["local/*"],
                                      "local-build": {"files": ["mod.zip"], "archives": {"mod.zip": ["mod.txt"]}, "claims": ["loads"]}})
        self.github.contents[(self.SHA, CONFIGURATION)] = config.encode("utf-8")
        self.github.hold_tag("local/v1", self.SHA)
        pushed = self.preflight("refs/tags/local/v1")
        self.assertEqual(0, pushed.status, pushed.stdout + pushed.stderr)
        self.assertEqual("false", self.outputs_of()["match"])
        self.assertIn("manual dispatch", pushed.summary)
        dispatched = self.preflight("refs/heads/main", "--event-name", "workflow_dispatch", "--dispatch-tag", "local/v1", start=True)
        self.assertEqual(0, dispatched.status, dispatched.stdout + dispatched.stderr)
        self.assertEqual("true", self.outputs_of()["match"])
        self.assertEqual(self.SHA, self.outputs_of()["checkout"])
        invalid = self.preflight("refs/heads/other", "--event-name", "workflow_dispatch", "--dispatch-tag", "local/v1")
        self.assertEqual(1, invalid.status, invalid.stdout + invalid.stderr)
        self.assertIn("default branch", invalid.summary)

    def outputs_of(self) -> dict[str, str]:
        path = self.directory / "preflight-output"
        return {line.split("=", 1)[0]: line.split("=", 1)[1] for line in path.read_text(encoding="utf-8").splitlines() if "=" in line} if path.exists() else {}

    def test_a_non_tag_ref_skips_cloning_without_any_api_request(self) -> None:
        outcome = self.preflight("refs/heads/main", start=True)
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        outputs = self.outputs_of()
        self.assertEqual("false", outputs["match"])
        self.assertEqual({"run": False, "reason": "the run is not for a tag"}, json.loads(outputs["plan"])["parts"][PART])
        self.assertEqual([], self.github.requests)

    def test_a_missing_configuration_or_non_matching_tag_skips_cloning_and_passes(self) -> None:
        cases = (
            ("missing config", None, "refs/tags/v1.0.0", f"`{CONFIGURATION}` does not exist"),
            ("part off", b"version: 1\n", "refs/tags/v1.0.0", f"`{CONFIGURATION}` does not switch the part `{PART}` on"),
            ("non-matching tag", configuration(tags='["v*"]').encode("utf-8"), "refs/tags/candidate", "the tag `candidate` matches none of the configured patterns `v*`"),
        )
        for label, content, ref, reason in cases:
            with self.subTest(case=label):
                self.github.contents.clear()
                if content is not None:
                    self.github.contents[(self.SHA, CONFIGURATION)] = content
                outcome = self.preflight(ref)
                self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
                outputs = self.outputs_of()
                self.assertEqual("false", outputs["match"])
                self.assertEqual({"run": False, "reason": reason}, json.loads(outputs["plan"])["parts"][PART])

    def test_a_matching_tag_requests_a_clone(self) -> None:
        self.github.contents[(self.SHA, CONFIGURATION)] = configuration().encode("utf-8")
        outcome = self.preflight("refs/tags/v1.0.0", start=True)
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        outputs = self.outputs_of()
        self.assertEqual("true", outputs["match"])
        self.assertNotIn("plan", outputs)

    def test_an_invalid_configuration_fails_preflight_before_cloning(self) -> None:
        self.github.contents[(self.SHA, CONFIGURATION)] = f"version: 1\nparts:\n  {PART}:\n    tags: v*\n".encode("utf-8")
        outcome = self.preflight("refs/tags/v1.0.0")
        self.assertEqual(1, outcome.status)
        self.assertIn(f"parts.{PART}.tags: expected a list, found a string", outcome.summary)

    def test_named_kinds_skip_unmatched_tags_and_report_every_overlapping_kind(self) -> None:
        config = kinds_configuration(release_kind("stable", "v*"), release_kind("beta", "v*-beta*"),
                                     release_kind("nightly", "nightly-*"))
        self.github.contents[(self.SHA, CONFIGURATION)] = config.encode("utf-8")
        skipped = self.preflight("refs/tags/local-test")
        self.assertEqual(0, skipped.status, skipped.summary)
        self.assertEqual("false", self.outputs_of()["match"])
        self.assertIn("matches none", skipped.summary)
        self.assertEqual(0, self.preflight("refs/tags/nightly-14").status)
        self.assertEqual("true", self.outputs_of()["match"])
        failed = self.preflight("refs/tags/v2-beta1")
        self.assertEqual(1, failed.status, failed.summary)
        self.assertIn("more than one", failed.summary)
        self.assertIn("`stable` and `beta`", failed.summary)
        self.assertNotIn("`nightly`", failed.summary)

    def test_the_schema_rejects_invalid_release_kind_configurations(self) -> None:
        stable = release_kind("stable", "v*")
        cases = (
            (kinds_configuration(), "at least 1 item"),
            (kinds_configuration(stable, release_kind("stable", "stable-*")), "stable"),
            (kinds_configuration(stable, tags=["v*"]), "tags"),
            (kinds_configuration(stable, notes="NOTES.md"), "notes"),
            (kinds_configuration(release_kind("beta", "beta-*", **{"notes-base": "missing"})), "missing"),
            (kinds_configuration(release_kind("beta", "beta-*", prerelease=True, latest=True)), "latest"),
            (kinds_configuration(release_kind("preview", "preview-*", draft=True, latest=True)), "latest"),
            (kinds_configuration(release_kind("preview", "preview-*", draft=True, **{"replace-previous": True})), "replace-previous"),
            (kinds_configuration(release_kind("stable", "v*", latest=True, **{"replace-previous": True})), "replace-previous"),
        )
        for content, reason in cases:
            with self.subTest(reason=reason, content=content):
                self.github.contents[(self.SHA, CONFIGURATION)] = content.encode("utf-8")
                failed = self.preflight("refs/tags/v2")
                self.assertEqual(1, failed.status, failed.summary)
                self.assertIn(reason, failed.summary)
        self.assertEqual({}, self.github.releases)


class PublishTests(ReleaseFixture):
    """The publishing command on a plan and a folder of collected files, against the stand-in for the GitHub API."""

    COMMIT = "1" * 40

    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)
        self.files = self.directory / "release-files"
        self.files.mkdir()
        (self.files / "tool.zip").write_bytes(b"PK\x03\x04 the archive")
        (self.files / "manual.pdf").write_bytes(b"%PDF the manual")
        self.tag_object = self.github.hold_tag("v1.2.0", self.COMMIT)
        self.github.hold_verdict(self.COMMIT)

    def publish(self, part: dict | None = None, start: bool = False) -> Outcome:
        document = {"parts": {PART: {"run": True, "reason": "x", "tag": "v1.2.0", "tag-object": self.tag_object, "commit": self.COMMIT,
                                     "title": "Tool 1.2.0", "files": "dist/tool.zip\ndocs/manual.pdf", **(part or {})}}}
        path = self.directory / "plan.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        run = self.start_program if start else self.run_program
        return run("publish", "--plan", str(path), "--files", str(self.files), "--repository", CONSUMER, "--api-url", self.github.url)

    def test_a_named_kind_without_a_previous_release_requires_tracked_notes(self) -> None:
        outcome = self.publish({"kind": "stable", "notes-base": "stable", "prerelease": False})
        self.assertEqual(1, outcome.status)
        self.assertIn("`stable`", outcome.summary)
        self.assertIn("`notes`", outcome.summary)
        self.assertIn("tracked", outcome.summary)
        self.assertEqual({}, self.github.releases)
        self.assertEqual([], self.github.generate_requests())

    def test_a_started_publish_creates_the_release_of_the_tag_with_the_configured_files(self) -> None:
        outcome = self.publish(start=True)
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        self.assertEqual(1, len(self.github.published))
        published = self.github.published[0]
        self.assertEqual(("v1.2.0", "Tool 1.2.0", False), (published["tag_name"], published["name"], published["draft"]))
        self.assertEqual(f"## What's Changed\n* feat: add the export in {CHANGES}/pull/1\n\n{FULL_CHANGELOG}", published["body"])
        self.assertEqual({"tool.zip": b"PK\x03\x04 the archive", "manual.pdf": b"%PDF the manual"}, self.github.assets[published["id"]])
        self.assertIn(published["html_url"], outcome.summary)
        for name in ("tool.zip", "manual.pdf"):
            self.assertIn(f"`{name}`", outcome.summary)

    def test_the_release_stays_a_draft_until_every_file_is_uploaded(self) -> None:
        self.assertEqual(0, self.publish().status)
        steps = [(request.method, request.path.rsplit("/", 2)[-1] if "assets" in request.path else "", request.document.get("draft") if request.method != "GET" and "assets" not in request.path else None)
                 for request in self.github.requests]
        self.assertEqual([("GET", "", None), ("POST", "", None), ("GET", "", None), ("GET", "", None), ("GET", "", None), ("GET", "", None),
                          ("POST", "", True), ("POST", "assets", None), ("POST", "assets", None), ("GET", "", None), ("GET", "", None), ("PATCH", "", False)], steps)

    def test_every_request_carries_the_token_of_the_run_and_each_file_goes_up_as_bytes_under_its_file_name(self) -> None:
        self.assertEqual(0, self.publish().status)
        for request in self.github.requests:
            self.assertEqual(f"Bearer {TOKEN}", request.headers["authorization"], request.path)
        uploads = [request for request in self.github.requests if "assets" in request.path]
        self.assertEqual([["tool.zip"], ["manual.pdf"]], [request.query["name"] for request in uploads])
        self.assertEqual({"application/octet-stream"}, {request.headers["content-type"] for request in uploads})

    def test_a_missing_file_publishes_nothing_and_fails_before_any_request(self) -> None:
        (self.files / "manual.pdf").unlink()
        outcome = self.publish()
        self.assertEqual(1, outcome.status)
        self.assertEqual([], self.github.requests)
        self.assertIn("**Failed.** Nothing is published: the file `docs/manual.pdf` is not among the collected files", outcome.summary)

    def test_a_tag_that_already_has_a_release_publishes_nothing_and_fails(self) -> None:
        self.assertEqual(0, self.publish().status)
        outcome = self.publish()
        self.assertEqual(1, outcome.status)
        self.assertEqual(1, len(self.github.releases))
        self.assertIn("a release of the tag `v1.2.0` exists", outcome.summary)

    def test_an_upload_that_github_refuses_leaves_a_draft_and_fails_with_the_reason(self) -> None:
        self.github.refuse[("POST", "/upload/")] = 422
        outcome = self.publish()
        self.assertEqual(1, outcome.status)
        self.assertEqual([], self.github.published)
        self.assertEqual([True], [item["draft"] for item in self.github.releases.values()])
        self.assertIn("uploading `tool.zip` failed: HTTP 422", outcome.summary)
        self.assertIn("draft", outcome.summary)

    def test_without_release_notes_the_body_is_the_filtered_list_that_github_generates_for_the_tag_at_the_verified_commit(self) -> None:
        self.github.generated = self.changes(f"* feat: add the export by @{OWNER} in {CHANGES}/pull/1", f"* docs: describe the export by @{OWNER} in {CHANGES}/pull/2")
        for part in ({}, {"notes": ""}):
            with self.subTest(part=part):
                self.github.releases.clear()
                self.github.requests.clear()
                self.assertEqual(0, self.publish(part).status)
                self.assertEqual(self.changes(f"* feat: add the export in {CHANGES}/pull/1"), self.github.published[0]["body"])
                self.assertEqual([{"tag_name": "v1.2.0", "target_commitish": self.COMMIT}], self.github.generate_requests())
                self.assertEqual([], [request.path for request in self.github.requests if "/contents/" in request.path])
                order = [(request.method, request.path.removeprefix(f"/repos/{CONSUMER}")) for request in self.github.requests[:7]]
                self.assertEqual([("GET", "/releases/tags/v1.2.0"), ("POST", "/releases/generate-notes"), ("GET", ""),
                                  ("GET", f"/commits/{self.COMMIT}/check-runs"), ("GET", "/git/ref/tags/v1.2.0")], order[:5],
                                 "the verdict and tag are read last before the release is created")
                self.assertEqual(("POST", "/releases"), order[6])

    # --- the previous release

    def test_the_request_names_the_nearest_earlier_tag_with_a_published_release_as_the_previous_tag(self) -> None:
        for number in range(150):  # more releases than one page holds
            self.github.hold_release(f"tool-{number}")
        self.github.hold_release("v1.0.0")
        self.github.hold_release("v1.1.0")
        for number in range(120):
            self.github.hold_release(f"later-{number}")
        self.github.hold_release("v1.1.1", draft=True)
        outcome = self.publish({"earlier-tags": ["v1.1.2", "v1.1.1", "v1.1.0", "v1.0.0"]})
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual([{"tag_name": "v1.2.0", "target_commitish": self.COMMIT, "previous_tag_name": "v1.1.0"}], self.github.generate_requests())
        self.assertIn("The list of changes starts after the release of the tag `v1.1.0`.", outcome.summary)
        pages = [request.query for request in self.github.requests if request.method == "GET" and request.path == f"/repos/{CONSUMER}/releases"]
        self.assertEqual([{"per_page": ["100"], "page": [str(page)]} for page in (1, 2, 3)], pages)

    def test_without_an_earlier_tag_that_has_a_published_release_the_request_names_no_previous_tag_and_the_run_publishes(self) -> None:
        self.github.hold_release("v1.1.0", draft=True)
        self.github.hold_release("v0.1.0")  # a release of a tag that the released commit does not reach
        for earlier in ([], ["v1.1.0", "v1.0.0"]):
            with self.subTest(earlier=earlier):
                self.github.requests.clear()
                outcome = self.publish({"earlier-tags": earlier})
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertEqual([{"tag_name": "v1.2.0", "target_commitish": self.COMMIT}], self.github.generate_requests())
                self.assertIn("The list of changes names no previous release.", outcome.summary)
                looked_up = [request for request in self.github.requests if request.path == f"/repos/{CONSUMER}/releases" and request.method == "GET"]
                self.assertEqual(1 if earlier else 0, len(looked_up), "only an earlier tag is looked up among the releases")
                self.github.releases = {number: item for number, item in self.github.releases.items() if item["tag_name"] != "v1.2.0"}

    # --- the filter

    def changes(self, *lines: str, contributors: tuple[str, ...] = (), full: str = FULL_CHANGELOG) -> str:
        """A body in the shape that GitHub generates."""
        blocks = ["## What's Changed\n" + "\n".join(lines)] if lines else []
        blocks += ["## New Contributors\n" + "\n".join(contributors)] if contributors else []
        return "\n\n".join([*blocks, full])

    def body(self, generated: str) -> str:
        """The body of the release that the run publishes when GitHub generates this body."""
        self.github.releases.clear()
        self.github.generated = generated
        outcome = self.publish()
        self.assertEqual(0, outcome.status, outcome.summary)
        return self.github.published[0]["body"]

    def test_a_line_whose_title_has_a_shown_type_stays_with_or_without_a_scope(self) -> None:
        titles = ["feat: add the export", "fix(cli): handle an empty file", "perf: start faster", "revert: undo the export", "Feat(api): add a field", "FIX: a crash"]
        generated = self.changes(*[f"* {title} by @{OWNER} in {CHANGES}/pull/{number}" for number, title in enumerate(titles)])
        self.assertEqual(self.changes(*[f"* {title} in {CHANGES}/pull/{number}" for number, title in enumerate(titles)]), self.body(generated))

    def test_a_line_whose_title_has_a_hidden_type_without_a_breaking_mark_goes(self) -> None:
        hidden = ["docs: describe it", "style: format it", "refactor: move it", "test: cover it", "build: pin it", "ci: speed it up", "chore: tidy it",
                  "chore(deps): bump it", "DOCS(guide): fix a word", "Ci: retry", "docs:no space after the colon"]
        generated = self.changes(f"* feat: keep me by @{OWNER} in {CHANGES}/pull/100", *[f"* {title} by @{OWNER} in {CHANGES}/pull/{number}" for number, title in enumerate(hidden)])
        self.assertEqual(self.changes(f"* feat: keep me in {CHANGES}/pull/100"), self.body(generated))

    def test_a_line_whose_title_of_a_hidden_type_marks_a_breaking_change_stays(self) -> None:
        titles = ["refactor!: drop the old flag", "chore(api)!: remove the endpoint", "ci!: require a newer runner"]
        generated = self.changes(*[f"* {title} by @{OWNER} in {CHANGES}/pull/{number}" for number, title in enumerate(titles)])
        self.assertEqual(self.changes(*[f"* {title} in {CHANGES}/pull/{number}" for number, title in enumerate(titles)]), self.body(generated))

    def test_a_line_whose_title_starts_with_no_conventional_commits_type_stays(self) -> None:
        titles = ["Add a command", "deps: bump the parser", 'Revert "feat: add the export"', "Update README.md", "documentation: a word that is no type"]
        generated = self.changes(*[f"* {title} by @{OWNER} in {CHANGES}/pull/{number}" for number, title in enumerate(titles)])
        self.assertEqual(self.changes(*[f"* {title} in {CHANGES}/pull/{number}" for number, title in enumerate(titles)]), self.body(generated))

    def test_a_line_whose_every_author_is_a_bot_goes_whatever_its_title(self) -> None:
        generated = self.changes(f"* feat: keep me by @{OWNER} in {CHANGES}/pull/1",
                                 f"* Bump the parser from 1 to 2 by @dependabot[bot] in {CHANGES}/pull/2",
                                 f"* feat!: a generated feature by @github-actions[bot] and @dependabot[bot] in {CHANGES}/pull/3",
                                 f"* fix: a bot and the owner by @renovate[bot] and @{OWNER} in {CHANGES}/pull/4")
        self.assertEqual(self.changes(f"* feat: keep me in {CHANGES}/pull/1", f"* fix: a bot and the owner in {CHANGES}/pull/4"), self.body(generated))

    def test_a_line_of_the_owner_or_copilot_alone_names_no_author(self) -> None:
        generated = self.changes(f"* feat: by the owner by @{OWNER} in {CHANGES}/pull/1", f"* fix: by Copilot by @Copilot in {CHANGES}/pull/2",
                                 f"* fix: together by @{OWNER} with @Copilot in {CHANGES}/pull/3", f"* fix: the owner in another case by @Example-Owner in {CHANGES}/pull/4")
        self.assertEqual(self.changes(f"* feat: by the owner in {CHANGES}/pull/1", f"* fix: by Copilot in {CHANGES}/pull/2", f"* fix: together in {CHANGES}/pull/3",
                                      f"* fix: the owner in another case in {CHANGES}/pull/4"), self.body(generated))

    def test_a_line_with_an_external_contributor_names_that_contributor_alone(self) -> None:
        generated = self.changes(f"* feat: alone by @outsider in {CHANGES}/pull/1", f"* fix: shared by @outsider and @{OWNER} in {CHANGES}/pull/2",
                                 f"* fix: with help by @{OWNER} with @Copilot and @outsider in {CHANGES}/pull/3",
                                 f"* perf: many by @outsider, @dependabot[bot], @another and @{OWNER} in {CHANGES}/pull/4")
        self.assertEqual(self.changes(f"* feat: alone by @outsider in {CHANGES}/pull/1", f"* fix: shared by @outsider in {CHANGES}/pull/2",
                                      f"* fix: with help by @outsider in {CHANGES}/pull/3", f"* perf: many by @outsider and @another in {CHANGES}/pull/4"), self.body(generated))

    def test_in_a_repository_of_an_organisation_every_person_is_an_external_contributor(self) -> None:
        self.github.owner = "example-organisation"
        generated = self.changes(f"* feat: by a member by @{OWNER} in {CHANGES}/pull/1", f"* fix: by Copilot by @Copilot in {CHANGES}/pull/2",
                                 contributors=(f"* @{OWNER} made their first contribution in {CHANGES}/pull/1",))
        self.assertEqual(self.changes(f"* feat: by a member by @{OWNER} in {CHANGES}/pull/1", f"* fix: by Copilot in {CHANGES}/pull/2",
                                      contributors=(f"* @{OWNER} made their first contribution in {CHANGES}/pull/1",)), self.body(generated))

    def test_a_title_that_holds_an_author_and_an_address_itself_stays_whole(self) -> None:
        generated = self.changes(f"* feat: credit by @someone in {CHANGES}/pull/9 by @outsider in {CHANGES}/pull/1",
                                 f"* feat: credit by @{OWNER} in {CHANGES}/pull/9 by @dependabot[bot] in {CHANGES}/pull/2",
                                 f"* docs: x by @outsider in {CHANGES}/pull/9 and feat: y by @{OWNER} in {CHANGES}/pull/3")
        self.assertEqual(self.changes(f"* feat: credit by @someone in {CHANGES}/pull/9 by @outsider in {CHANGES}/pull/1"), self.body(generated))

    def test_new_contributors_keep_only_external_contributors_and_the_heading_goes_without_one(self) -> None:
        lines = (f"* feat: one by @outsider in {CHANGES}/pull/1", f"* feat: two by @{OWNER} in {CHANGES}/pull/2")
        newcomers = (f"* @{OWNER} made their first contribution in {CHANGES}/pull/2", f"* @dependabot[bot] made their first contribution in {CHANGES}/pull/3",
                     f"* @Copilot made their first contribution in {CHANGES}/pull/4")
        kept = (f"* feat: one by @outsider in {CHANGES}/pull/1", f"* feat: two in {CHANGES}/pull/2")
        self.assertEqual(self.changes(*kept), self.body(self.changes(*lines, contributors=newcomers)))
        external = f"* @outsider made their first contribution in {CHANGES}/pull/1"
        self.assertEqual(self.changes(*kept, contributors=(external,)), self.body(self.changes(*lines, contributors=(newcomers[0], external, *newcomers[1:]))))

    def test_under_category_headings_each_line_is_filtered_and_an_empty_category_goes(self) -> None:
        generated = "\n".join(["## What's Changed", "### Features", f"* feat: add the export by @{OWNER} in {CHANGES}/pull/1",
                               f"* docs: describe the export by @{OWNER} in {CHANGES}/pull/2", "### Maintenance", f"* chore: tidy by @{OWNER} in {CHANGES}/pull/3",
                               f"* Bump the parser by @dependabot[bot] in {CHANGES}/pull/4", "### Other Changes", f"* Add a command by @outsider in {CHANGES}/pull/5",
                               "", "", FULL_CHANGELOG])
        self.assertEqual("\n".join(["## What's Changed", "### Features", f"* feat: add the export in {CHANGES}/pull/1", "### Other Changes",
                                    f"* Add a command by @outsider in {CHANGES}/pull/5", "", FULL_CHANGELOG]), self.body(generated))

    def test_a_line_without_the_shape_of_a_change_line_stays_as_it_is(self) -> None:
        generated = self.changes(f"* feat: add the export by @{OWNER} in {CHANGES}/pull/1", "* A line that names no author", "Some text of a category.")
        self.assertEqual(self.changes(f"* feat: add the export in {CHANGES}/pull/1", "* A line that names no author", "Some text of a category."), self.body(generated))

    def test_without_a_change_line_that_stays_the_body_says_that_no_user_facing_change_is_listed(self) -> None:
        empty = f"No user-facing changes are listed for this release.\n\n{FULL_CHANGELOG}"
        hidden = self.changes(f"* docs: describe it by @{OWNER} in {CHANGES}/pull/1", f"* Bump the parser by @dependabot[bot] in {CHANGES}/pull/2",
                              contributors=(f"* @dependabot[bot] made their first contribution in {CHANGES}/pull/2",))
        first = f"**Full Changelog**: {CHANGES}/commits/v1.2.0"
        for name, generated, expected in (("every line hidden", hidden, empty), ("no change line", FULL_CHANGELOG, empty),
                                          ("no change line and no previous tag", first, f"No user-facing changes are listed for this release.\n\n{first}")):
            with self.subTest(answer=name):
                self.assertEqual(expected, self.body(generated))

    def test_the_line_full_changelog_is_the_last_line_in_both_of_its_forms(self) -> None:
        for full in (FULL_CHANGELOG, f"**Full Changelog**: {CHANGES}/commits/v1.2.0"):
            with self.subTest(full=full):
                body = self.body(self.changes(f"* feat: add the export by @outsider in {CHANGES}/pull/1",
                                              contributors=(f"* @outsider made their first contribution in {CHANGES}/pull/1",), full=full))
                self.assertEqual(full, body.splitlines()[-1])
                self.assertEqual(1, body.count("**Full Changelog**"))

    def test_a_body_beyond_the_limit_loses_change_lines_from_the_end_and_says_that_the_list_is_shortened(self) -> None:
        lines = [f"* feat: change {number:04} with a long description of what it does for the people who use the tool by @outsider in {CHANGES}/pull/{number}"
                 for number in range(1, 1501)]
        body = self.body(self.changes(*lines))
        self.assertLessEqual(len(body), 125000)
        self.assertGreater(len(body), 124000, "only as many lines go as the limit needs")
        listed = [line for line in body.splitlines() if line.startswith("* ")]
        self.assertEqual(lines[:len(listed)], listed, "the first change lines stay, in their order")
        self.assertLess(len(listed), len(lines))
        self.assertTrue(body.startswith(f"## What's Changed\n{lines[0]}\n"))
        self.assertTrue(body.endswith(f"{listed[-1]}\n\nThe list is shortened to its first {len(listed)} of 1500 changes to fit the length that GitHub accepts for a release."
                                      f"\n\n{FULL_CHANGELOG}"))
        self.assertEqual(self.changes(*lines[:3]), self.body(self.changes(*lines[:3])), "a body within the limit is not shortened")

    def test_a_request_for_the_list_or_the_previous_release_that_fails_fails_the_run_before_the_release_is_created(self) -> None:
        cases = {"the notes refused": ({("POST", f"/repos/{CONSUMER}/releases/generate-notes"): 403}, None, "generating the release notes of the tag `v1.2.0` failed: HTTP 403."),
                 "the notes absent": ({("POST", f"/repos/{CONSUMER}/releases/generate-notes"): 404}, None, "generating the release notes of the tag `v1.2.0` failed: HTTP 404."),
                 "an answer without a body": ({}, "", "generating the release notes of the tag `v1.2.0` failed: GitHub's answer holds no body."),
                 "the releases refused": ({("GET", f"/repos/{CONSUMER}/releases$"): 500}, None, "reading the releases of the repository failed: HTTP 500."),
                 "the repository refused": ({("GET", f"/repos/{CONSUMER}$"): 500}, None, "reading the owner of the repository failed: HTTP 500.")}
        for name, (refuse, generated, reason) in cases.items():
            with self.subTest(case=name):
                self.github.refuse = refuse
                self.github.generated = None if generated == "" else self.changes(f"* feat: add the export by @{OWNER} in {CHANGES}/pull/1")
                self.github.requests.clear()
                outcome = self.publish({"earlier-tags": ["v1.1.0"]})
                self.assertEqual(1, outcome.status, outcome.summary)
                self.assertEqual({}, self.github.releases, "no release is created, not even a draft")
                self.assertEqual([], [request for request in self.github.requests if request.path.startswith(f"/repos/{CONSUMER}/git/")], "the tag is not read")
                self.assertIn(f"**Failed.** Nothing is published: {reason}", outcome.summary)

    def test_a_plan_whose_earlier_tags_are_not_a_list_of_tags_is_refused(self) -> None:
        for earlier in ("v1.1.0", [1], [""]):
            with self.subTest(earlier=earlier):
                self.assertEqual(2, self.publish({"earlier-tags": earlier}).status)
        self.assertEqual([], self.github.requests)

    def test_the_named_file_at_the_verified_commit_becomes_the_release_notes(self) -> None:
        notes = "## Changes\n\n- A fix, with an é.\n" + "A long line of the notes. " * 40 + "\n"
        self.github.contents[(self.COMMIT, "docs/release notes.md")] = notes.encode("utf-8")
        self.github.contents[("2" * 40, "docs/release notes.md")] = b"The notes of another commit.\n"
        outcome = self.publish({"notes": "docs/release notes.md"})
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual(notes, self.github.published[0]["body"], "the body is the file's content and nothing else")
        self.assertEqual([], self.github.generate_requests(), "no list is generated")
        read = [request for request in self.github.requests if "/contents/" in request.path]
        self.assertEqual([(f"/repos/{CONSUMER}/contents/docs/release%20notes.md", {"ref": [self.COMMIT]})], [(request.path, request.query) for request in read])
        order = [request.path.removeprefix(f"/repos/{CONSUMER}/").split("/")[0] for request in self.github.requests[:6]]
        self.assertEqual(["releases", "contents", "commits", "git", "git", "releases"], order, "the verdict and tag are read last before the release is created")

    def test_release_notes_that_cannot_be_read_publish_nothing_and_fail(self) -> None:
        what = f"reading the release notes `NOTES.md` at commit `{self.COMMIT}` failed"
        cases = {"absent": (None, f"{what}: the commit holds no such file."),
                 "a folder": ([{"type": "file", "name": "inside.md"}], f"{what}: GitHub's answer holds no content of a file."),
                 "too large for an answer with content": ({"type": "file", "encoding": "none", "content": ""}, f"{what}: GitHub's answer holds no content of a file."),
                 "not UTF-8": (b"caf\xe9\n", f"the file `NOTES.md` of the release notes at commit `{self.COMMIT}` is not UTF-8 text."),
                 "too long": (b"x" * 125001, "holds 125001 characters; a release takes at most 125000.")}
        for name, (held, reason) in cases.items():
            with self.subTest(notes=name):
                self.github.contents = {} if held is None else {(self.COMMIT, "NOTES.md"): held}
                outcome = self.publish({"notes": "NOTES.md"})
                self.assertEqual(1, outcome.status)
                self.assertEqual({}, self.github.releases, "no release is created, not even a draft")
                self.assertIn(f"**Failed.** Nothing is published: {reason}" if name in ("absent", "a folder") else reason, outcome.summary)
        self.github.contents = {}
        self.github.refuse = {("GET", f"/repos/{CONSUMER}/contents/"): 403}
        outcome = self.publish({"notes": "NOTES.md"})
        self.assertEqual((1, {}), (outcome.status, self.github.releases))
        self.assertIn(f"{what}: HTTP 403.", outcome.summary)

    def test_the_tag_is_read_again_right_before_the_release_is_created(self) -> None:
        self.assertEqual(0, self.publish().status)
        requests = [(request.method, request.path.removeprefix(f"/repos/{CONSUMER}/")) for request in self.github.requests]
        tag_object = self.github.tags["v1.2.0"]["sha"]
        created = requests.index(("POST", "releases"))
        self.assertEqual([("GET", "git/ref/tags/v1.2.0"), ("GET", f"git/tags/{tag_object}"), ("POST", "releases")], requests[created - 2:created + 1])
        self.assertEqual(("GET", "releases/tags/v1.2.0"), requests[0])

    def test_a_tag_that_moved_after_its_signature_was_verified_publishes_nothing_and_fails(self) -> None:
        moved = "2" * 40
        for name, annotated in (("an annotated tag", True), ("a lightweight tag", False)):
            with self.subTest(tag=name):
                self.github.hold_tag("v1.2.0", moved, annotated)
                outcome = self.publish()
                self.assertEqual(1, outcome.status)
                self.assertEqual({}, self.github.releases, "no release is created, not even a draft")
                self.assertEqual([], [request for request in self.github.requests if request.method != "GET" and not request.path.endswith("/generate-notes")])
                self.assertIn("**Failed.** Nothing is published: the tag `v1.2.0` moved after its signature was verified:", outcome.summary)
                self.assertIn(f"not the verified tag object `{self.tag_object}`.", outcome.summary)

    def test_a_tag_replaced_with_another_object_on_the_same_commit_or_wrong_name_publishes_nothing(self) -> None:
        other_object = self.github.hold_tag("v1.2.0", self.COMMIT)
        self.assertNotEqual(self.tag_object, other_object)
        outcome = self.publish()
        self.assertEqual((1, {}), (outcome.status, self.github.releases))
        self.assertIn(f"not the verified tag object `{self.tag_object}`.", outcome.summary)
        self.github.hold_tag("v1.2.0", self.COMMIT, tag_object=self.tag_object, header_tag="v1.2.0-rc1")
        outcome = self.publish()
        self.assertEqual((1, {}), (outcome.status, self.github.releases))
        self.assertIn(f"the tag object `{self.tag_object}` names the tag `v1.2.0-rc1`, not `v1.2.0`.", outcome.summary)

    def test_publish_requires_a_passed_verdict_on_the_tagged_commit(self) -> None:
        self.github.check_runs[self.COMMIT] = [{"id": 1, "name": "ci / verdict", "status": "completed", "conclusion": "failure", "app": {"id": 15368}}]
        outcome = self.publish()
        self.assertEqual((1, {}), (outcome.status, self.github.releases))
        self.assertIn("concluded `failure`, not `success`", outcome.summary)

    def test_the_tag_is_read_once_more_right_before_the_request_that_publishes(self) -> None:
        self.assertEqual(0, self.publish().status)
        requests = [(request.method, request.path.removeprefix(f"/repos/{CONSUMER}/")) for request in self.github.requests]
        tag_object = self.github.tags["v1.2.0"]["sha"]
        self.assertEqual([("GET", "git/ref/tags/v1.2.0"), ("GET", f"git/tags/{tag_object}"), ("PATCH", "releases/1")], requests[-3:])

    def test_a_tag_that_moves_after_the_draft_is_created_publishes_nothing_and_deletes_the_draft(self) -> None:
        moved = "2" * 40
        cases = {"moved": (lambda: self.github.hold_tag("v1.2.0", moved), "the tag `v1.2.0` moved after its signature was verified:"),
                 "removed": (lambda: self.github.tags.pop("v1.2.0", None), "the tag `v1.2.0` no longer exists")}
        for name, (change, reason) in cases.items():
            with self.subTest(tag=name):
                self.github.hold_tag("v1.2.0", self.COMMIT, tag_object=self.tag_object)
                self.github.requests.clear()
                self.github.after_upload = change
                outcome = self.publish()
                self.assertEqual(1, outcome.status)
                self.assertEqual(({}, {}), (self.github.releases, self.github.assets), "the draft is gone, with the files it held")
                writes = [(request.method, "assets" if "assets" in request.path else "release") for request in self.github.requests
                          if request.method != "GET" and not request.path.endswith("/generate-notes")]
                self.assertEqual([("POST", "release"), ("POST", "assets"), ("POST", "assets"), ("DELETE", "release")], writes, "no request publishes the draft")
                self.assertIn(f"**Failed.** Nothing is published: {reason}", outcome.summary)
                self.assertIn("The draft of the release was deleted.", outcome.summary)

    def test_a_draft_that_cannot_be_deleted_stays_unpublished_and_the_summary_says_so(self) -> None:
        self.github.after_upload = lambda: self.github.hold_tag("v1.2.0", "2" * 40)
        self.github.refuse[("DELETE", f"/repos/{CONSUMER}/releases/")] = 403
        outcome = self.publish()
        self.assertEqual(1, outcome.status)
        self.assertEqual(([], [True]), (self.github.published, [item["draft"] for item in self.github.releases.values()]))
        self.assertIn("The draft of the release could not be deleted (HTTP 403); it is not published, so remove it before this run publishes again.", outcome.summary)

    def test_a_tag_that_was_removed_after_its_signature_was_verified_publishes_nothing_and_fails(self) -> None:
        del self.github.tags["v1.2.0"]
        outcome = self.publish()
        self.assertEqual(1, outcome.status)
        self.assertEqual({}, self.github.releases)
        self.assertIn(f"the tag `v1.2.0` no longer exists; it named the commit `{self.COMMIT}` whose signature was verified.", outcome.summary)

    def test_a_tag_that_cannot_be_read_publishes_nothing_and_fails(self) -> None:
        for name, refuse, reason in (("the ref", ("GET", f"/repos/{CONSUMER}/git/ref/"), "reading the tag `v1.2.0` failed: HTTP 500."),
                                     ("the tag object", ("GET", f"/repos/{CONSUMER}/git/tags/"), "reading the tag `v1.2.0` failed: HTTP 500.")):
            with self.subTest(unreadable=name):
                self.github.refuse = {refuse: 500}
                outcome = self.publish()
                self.assertEqual(1, outcome.status)
                self.assertEqual({}, self.github.releases)
                self.assertIn(reason, outcome.summary)
        self.github.refuse = {}
        self.github.tags["v1.2.0"] = {"type": "tree", "sha": "3" * 40}
        outcome = self.publish()
        self.assertEqual((1, {}), (outcome.status, self.github.releases))
        self.assertIn("reading the tag `v1.2.0` failed: GitHub's answer names no commit.", outcome.summary)

    def test_a_tag_with_a_slash_is_read_under_its_own_name(self) -> None:
        tag_object = self.github.hold_tag("release/1.2.0", self.COMMIT)
        self.assertEqual(0, self.publish({"tag": "release/1.2.0", "tag-object": tag_object}).status)
        self.assertIn(("GET", f"/repos/{CONSUMER}/git/ref/tags/release/1.2.0"), [(request.method, request.path) for request in self.github.requests])

    def test_a_plan_that_does_not_publish_is_refused(self) -> None:
        outcome = self.publish({"run": False})
        self.assertEqual(2, outcome.status)
        self.assertEqual([], self.github.requests)


class InvocationTests(unittest.TestCase):
    """The release workflow's invocations of the release program, parsed with the program's own parser."""

    def test_the_workflow_starts_preflight_the_plan_and_then_the_publishing_with_options_that_the_program_accepts(self) -> None:
        invocations = script_invocations(RELEASE_WORKFLOW, "release.py")
        self.assertEqual(["preflight", "plan", "publish", "publish"], [tokens[0] for tokens in invocations])
        parsed = [release.parser().parse_args(tokens) for tokens in invocations]
        preflighting, planning, publishing, local_publication = parsed
        self.assertEqual(str(release.plan.SCHEMAS), preflighting.schemas)
        for name in ("ref", "sha", "github_output", "summary"):
            self.assertEqual("x", getattr(preflighting, name), name)
        self.assertEqual((".", str(release.plan.SCHEMAS)), (planning.root, planning.schemas), "the workflow reads the schema of its own revision")
        for name in ("ref", "default_branch", "github_output", "summary"):
            self.assertEqual("x", getattr(planning, name), name)
        self.assertEqual(("x/release-plan.json", "x/release-files", "x"), (publishing.plan, publishing.files, publishing.summary))
        self.assertEqual(("x/release-plan.json", "x/release-receipt.json", "."), (local_publication.plan, local_publication.receipt, local_publication.root))

    def test_the_release_staging_workflow_records_a_receipt(self) -> None:
        invocations = script_invocations(RELEASE_WORKFLOW.with_name("release-stage.yml"), "release.py")
        self.assertEqual(["stage"], [tokens[0] for tokens in invocations])
        staging = release.parser().parse_args(invocations[0])
        self.assertEqual(("x/release-plan.json", ".", "x"), (staging.plan, staging.root, staging.github_output))

    def test_the_release_verifier_checks_the_staged_files_against_the_receipt(self) -> None:
        invocations = script_invocations(RELEASE_WORKFLOW.with_name("release-verifier.yml"), "release.py")
        self.assertEqual(["verify-staged"], [tokens[0] for tokens in invocations])
        checking = release.parser().parse_args(invocations[0])
        self.assertEqual(("x/release-receipt.json", "x/release-files"), (checking.receipt, checking.files))


@unittest.skipUnless(os.name != "nt" and all(shutil.which(tool) for tool in ("bash", "openssl", "tar", "sha256sum")),
                     "the release handoff requires the Linux runner's shell and archive tools")
class EncryptedHandoffTests(unittest.TestCase):
    def test_the_workflow_verifies_encrypted_assets_before_extracting_and_stops_with_debug_logging(self) -> None:
        root = temporary_support.make_directory(self.addCleanup, prefix="release-handoff")
        stage, verifier = root / "stage", root / "verifier"
        files = stage / "release-files"
        files.mkdir(parents=True)
        content = b"An unpublished fixture asset must not appear in the handoff artifact."
        (files / "mod.zip").write_bytes(content)
        outputs = stage / "outputs"
        stage_jobs = read_workflow(RELEASE_WORKFLOW.with_name("release-stage.yml"))[1]["jobs"]
        seal = next(step["run"] for step in stage_jobs["stage"]["steps"] if step.get("id") == "seal")
        verify_jobs = read_workflow(RELEASE_WORKFLOW.with_name("release-verifier.yml"))[1]["jobs"]
        open_archive = next(step["run"] for step in verify_jobs["verify"]["steps"] if "RELEASE_TRANSPORT_KEY" in step.get("env", {}))
        environment = {**os.environ, "RUNNER_TEMP": str(stage), "GITHUB_OUTPUT": str(outputs), "RUNNER_DEBUG": "1", "RUNNER_DIAGNOSTICS": ""}
        sealed_path = stage / "release-files.tar.enc"
        debug = subprocess.run(["bash", "-eo", "pipefail", "-c", seal], env=environment, capture_output=True)
        self.assertEqual(1, debug.returncode)
        self.assertFalse(outputs.exists())
        self.assertFalse(sealed_path.exists())

        environment["RUNNER_DEBUG"] = ""
        sealed = subprocess.run(["bash", "-eo", "pipefail", "-c", seal], env=environment, capture_output=True)
        self.assertEqual(0, sealed.returncode, sealed.stderr.decode())
        receipt = dict(line.split("=", 1) for line in outputs.read_text(encoding="utf-8").splitlines())
        ciphertext = sealed_path.read_bytes()
        self.assertFalse(content in ciphertext, "the staged bytes must be encrypted before the artifact is uploaded")
        self.assertEqual(hashlib.sha256(ciphertext).hexdigest(), receipt["archive-sha256"])
        downloaded = verifier / "encrypted-release-files" / sealed_path.name
        downloaded.parent.mkdir(parents=True)
        downloaded.write_bytes(ciphertext + b"corrupted")
        environment.update(RUNNER_TEMP=str(verifier), ARCHIVE_SHA256=receipt["archive-sha256"],
                           RELEASE_TRANSPORT_KEY=receipt["transport-key"])
        rejected = subprocess.run(["bash", "-eo", "pipefail", "-c", open_archive], env=environment, capture_output=True)
        self.assertEqual(1, rejected.returncode)
        self.assertIn(b"differs from the staged archive", rejected.stdout)
        self.assertFalse((verifier / "release-files").exists())

        downloaded.write_bytes(ciphertext)
        opened = subprocess.run(["bash", "-eo", "pipefail", "-c", open_archive], env=environment, capture_output=True)
        self.assertEqual(0, opened.returncode, opened.stderr.decode())
        self.assertEqual(content, (verifier / "release-files" / "mod.zip").read_bytes())


@unittest.skipUnless(shutil.which("bash"), "the job's commands run in Bash")
class CollectCommandTests(ReleaseFixture):
    """The commands of the job that collects the files, run as the job runs them, on a fixture consumer."""

    def run_step(self, name: str, **environment: str) -> subprocess.CompletedProcess:
        step = next(step for step in read_workflow(RELEASE_WORKFLOW)[1]["jobs"]["github-release-files"]["steps"] if step.get("name") == name)
        self.assertEqual(sorted(environment), sorted(step["env"]))
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], cwd=self.repository, capture_output=True, text=True, encoding="utf-8",
                              env={**os.environ, **environment})

    def collect(self, files: str) -> subprocess.CompletedProcess:
        self.collected = self.directory / "release-files"
        return self.run_step("Collect the files of the release", FILES=files, COLLECTED=self.collected.as_posix())

    def test_each_named_file_is_collected_under_its_file_name(self) -> None:
        self.commit({"dist/tool.zip": "the archive\n", "docs/user guide.pdf": "the guide\n", "README.md": "not released\n"})
        completed = self.collect("dist/tool.zip\ndocs/user guide.pdf")
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual(["tool.zip", "user guide.pdf"], sorted(path.name for path in self.collected.iterdir()))
        self.assertEqual("the archive\n", (self.collected / "tool.zip").read_text(encoding="utf-8"))

    def test_a_named_file_that_does_not_exist_fails_the_command_and_is_named(self) -> None:
        self.commit({"dist/tool.zip": "the archive\n"})
        completed = self.collect("dist/tool.zip\ndist/absent.zip")
        self.assertEqual(1, completed.returncode)
        self.assertIn("::error::The file dist/absent.zip of the release does not exist.", completed.stdout)

    def test_a_file_whose_name_starts_with_a_dash_is_collected_as_a_file(self) -> None:
        self.commit({"-rf": "a file\n"})
        self.assertEqual(0, self.collect("-rf").returncode)
        self.assertEqual(["-rf"], [path.name for path in self.collected.iterdir()])

    def test_a_script_that_fails_ends_its_command_with_its_exit_status(self) -> None:
        self.commit({"ci/build.sh": "echo building\nexit 4\n"})
        completed = self.run_step("Run the script of the repository that writes the files", SCRIPT="ci/build.sh")
        self.assertEqual((4, "building\n"), (completed.returncode, completed.stdout))


class FixtureReleaseTests(FixtureRelease):

    def test_a_matching_tag_with_a_valid_signature_publishes_the_built_and_the_tracked_file(self) -> None:
        self.tag("v1.4.0", key=self.maintainer)
        planned, published = self.release_run("v1.4.0")
        self.assertEqual((0, 0), (planned.status, published.status), published.stdout + published.stderr)
        self.assertEqual([("v1.4.0", "Tool 1.4.0")], [(item["tag_name"], item["name"]) for item in self.github.published])
        self.assertEqual({"tool.txt": b"built from 1.4.0\n", "LICENSE.md": b"A licence.\n"}, self.github.assets[self.github.published[0]["id"]])

    def test_the_files_come_from_the_commit_of_the_tag_and_not_from_a_later_one(self) -> None:
        self.tag("v1.4.0", key=self.maintainer)
        self.commit({"VERSION": "2.0.0\n"})
        _, published = self.release_run("v1.4.0")
        self.assertEqual(0, published.status, published.stdout + published.stderr)
        self.assertEqual(b"built from 1.4.0\n", self.github.assets[self.github.published[0]["id"]]["tool.txt"])

    def test_the_release_notes_are_the_tracked_file_of_the_tagged_commit_whatever_the_script_writes(self) -> None:
        self.commit({"NOTES.md": "## 1.4.0\n\nThe tracked notes.\n", "ci/build-release.sh": "mkdir -p dist\necho built > dist/tool.txt\necho 'Notes of the script.' > NOTES.md\n",
                     CONFIGURATION: configuration("    script: ci/build-release.sh\n    notes: NOTES.md\n", files="[dist/tool.txt]")})
        self.tag("v1.4.0", key=self.maintainer)
        self.commit({"NOTES.md": "Notes of a later commit.\n"})
        planned, published = self.release_run("v1.4.0")
        self.assertEqual((0, 0), (planned.status, published.status), published.stdout + published.stderr)
        self.assertEqual("## 1.4.0\n\nThe tracked notes.\n", self.github.published[0]["body"])

    def test_the_list_of_changes_starts_after_the_nearest_earlier_tag_with_a_published_release(self) -> None:
        self.tag("v1.2.0", key=self.maintainer)
        self.commit({"VERSION": "1.3.0\n"})
        self.tag("v1.3.0", key=self.maintainer)
        self.commit({"VERSION": "1.3.5\n"})
        self.tag("candidate", key=self.maintainer)  # matches no pattern of tags
        self.github.hold_release("candidate")
        self.commit({"VERSION": "1.4.0\n"})
        self.tag("v1.4.0", key=self.maintainer)
        self.github.hold_release("v1.2.0")
        self.github.hold_release("v1.3.0", draft=True)
        planned, published = self.release_run("v1.4.0")
        self.assertEqual((0, 0), (planned.status, published.status), published.stdout + published.stderr)
        self.assertEqual([{"tag_name": "v1.4.0", "target_commitish": planned.part["commit"], "previous_tag_name": "v1.2.0"}], self.github.generate_requests())
        self.github.releases.clear()
        self.github.hold_release("v1.2.0")
        self.github.hold_release("v1.3.0")
        self.github.requests.clear()
        planned, published = self.release_run("v1.4.0")
        self.assertEqual(0, published.status, published.stdout + published.stderr)
        self.assertEqual("v1.3.0", self.github.generate_requests()[0]["previous_tag_name"])

    def test_a_tag_that_is_moved_to_a_later_commit_while_the_run_collects_its_files_is_not_released(self) -> None:
        self.tag("v1.4.0", key=self.maintainer)
        verified = self.repository_head()
        hold_tag = self.github.hold_tag
        later = self.commit({"VERSION": "6.6.6\n"})
        # The run finds the tag on GitHub where a push moved it after the plan verified its signature.
        self.github.hold_tag = lambda tag, _commit, **kwargs: hold_tag(tag, later)
        planned, published = self.release_run("v1.4.0")
        self.assertEqual((0, 1), (planned.status, published.status), published.stdout + published.stderr)
        self.assertEqual(verified, planned.part["commit"])
        self.assertEqual({}, self.github.releases)
        self.assertIn("the tag `v1.4.0` moved after its signature was verified:", published.summary)

    def test_a_tag_that_matches_no_pattern_and_a_matching_tag_without_a_valid_signature_reach_github_with_no_request(self) -> None:
        stranger, _ = self.key("stranger")
        self.tag("candidate", key=self.maintainer)
        self.tag("v1.5.0", annotated=True)
        self.tag("v1.6.0", key=stranger)
        for tag, status in (("candidate", 0), ("v1.5.0", 1), ("v1.6.0", 1)):
            with self.subTest(tag=tag):
                planned, published = self.release_run(tag)
                self.assertEqual((status, None), (planned.status, published))
        self.assertEqual([], self.github.requests)


if __name__ == "__main__":
    unittest.main()
