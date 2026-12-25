"""The staging and publication of a release that a maintainer built and signed locally, from its draft to the release."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import unittest
from unittest import mock

from tests.pipeline_fixtures import git
from tests.release_fixtures import (CONFIGURATION, CONSUMER, SIGNERS, SSH_KEYGEN, GitHubStandIn, Outcome, ReleaseFixture,
                                    kinds_configuration, release)


@unittest.skipUnless(SSH_KEYGEN, "a signed fixture tag needs ssh-keygen")
class LocalPublicationFixture(ReleaseFixture):
    replace_previous = False

    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)
        self.maintainer, allowed = self.key()
        self.tag_name = "local/v1"
        kind = {"name": "local", "tags": ["local/*"], "notes": "NOTES.md", "title": "Mod {tag}", "latest": not self.replace_previous,
                "replace-previous": self.replace_previous,
                "local-build": {"files": ["mod.txt"], "claims": ["loads"]}}
        self.commit({CONFIGURATION: kinds_configuration(kind), SIGNERS: allowed, "NOTES.md": "# First release\n"})
        self.publish_main()
        self.commit_sha = self.repository_head()
        self.github.protected_branch = self.commit_sha
        self.github.contents[self.commit_sha, "NOTES.md"] = b"# First release\n"
        if self.replace_previous:
            for index, tag in enumerate(("local/old", "local/previous"), start=1):
                with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": f"2000-01-0{index}T00:00:00Z"}):
                    self.tag(tag, key=self.maintainer)
                old_tag_object = git(self.repository, "rev-parse", f"refs/tags/{tag}")
                self.github.hold_tag(tag, self.commit_sha, tag_object=old_tag_object)
                held = self.github.hold_release(tag)
                held["author"] = {"login": "github-actions[bot]", "type": "Bot"}
                held["body"] = "Notes\n\n" + release.release_marker("local", held["id"],
                                                                    {"tag": tag, "tag-object": old_tag_object, "commit": self.commit_sha})
        self.tag(self.tag_name, key=self.maintainer)
        tag_object = git(self.repository, "rev-parse", "refs/tags/" + self.tag_name)
        self.github.hold_tag(self.tag_name, self.commit_sha, tag_object=tag_object)
        self.github.hold_verdict(self.commit_sha, run_id=987)
        self.github.check_runs[self.commit_sha][0].update(
            head_sha=self.commit_sha, details_url=f"https://github.com/{CONSUMER}/actions/runs/123/job/456")
        self.github.immutable_releases = True
        self.draft = self.github.hold_release(self.tag_name, draft=True, prerelease=True)
        player = b"fixture player file\n"
        player_digest = hashlib.sha256(player).hexdigest()
        evidence = {"_type": "https://in-toto.io/Statement/v1", "predicateType": "https://in-toto.io/attestation/scai/v0.3",
                    "subject": [{"name": "mod.txt", "digest": {"sha256": player_digest}}],
                    "predicate": {"attributes": [{"attribute": "loads", "conditions": {
                        "result": "pass", "game": "Fixture 1", "loader": "Fixture Loader 1", "dependencies": {}}}]}}
        statement, statement_sig = self.signed_json("compatibility.intoto.json", evidence, "shared-workflows/compatibility")
        record = {"repository": CONSUMER, "kind": "local", "tag-object": tag_object, "commit": self.commit_sha,
                  "redistribution": True, "player-files": {"mod.txt": player_digest},
                  "evidence": {"compatibility.intoto.json": hashlib.sha256(statement).hexdigest(),
                               "compatibility.intoto.json.sig": hashlib.sha256(statement_sig).hexdigest()}}
        record_bytes, record_sig = self.signed_json("release-record.json", record, "shared-workflows/release-record")
        self.submitted = {"mod.txt": player, "compatibility.intoto.json": statement, "compatibility.intoto.json.sig": statement_sig,
                          "release-record.json": record_bytes, "release-record.json.sig": record_sig}
        for name, data in self.submitted.items():
            self.github.hold_asset(self.draft["id"], name, data)
        self.plan_path = self.directory / "release-plan.json"
        self.receipt_path = self.directory / "receipt.json"
        planned = self.plan("refs/heads/main", "--event-name", "workflow_dispatch", "--dispatch-tag", self.tag_name, *self.api_options())
        self.assertEqual(0, planned.status, planned.stdout + planned.stderr + planned.summary)
        self.assertFalse(planned.part["run"])
        self.assertTrue(planned.part["local-build"])
        self.plan_path.write_text(planned.outputs["plan"], encoding="utf-8")

    def signed_json(self, name: str, document: dict, namespace: str) -> tuple[bytes, bytes]:
        path = self.directory / name
        data = json.dumps(document).encode("utf-8")
        path.write_bytes(data)
        subprocess.run([SSH_KEYGEN, "-Y", "sign", "-f", str(self.maintainer), "-n", namespace, str(path)],
                       check=True, capture_output=True)
        return data, path.with_suffix(".json.sig").read_bytes()

    def api_options(self) -> list[str]:
        return ["--repository", CONSUMER, "--api-url", self.github.url]

    def stage(self, name: str = "staged") -> Outcome:
        output = self.directory / "stage-output"
        output.unlink(missing_ok=True)
        result = self.run_program("stage", "--root", str(self.repository), "--plan", str(self.plan_path),
                                  "--files", str(self.directory / name), "--github-output", str(output), *self.api_options())
        if output.is_file():
            self.receipt_path.write_text(output.read_text(encoding="utf-8").removeprefix("receipt=").strip(), encoding="utf-8")
        return result

    def publish_draft(self) -> Outcome:
        with mock.patch.dict(os.environ, {"RELEASE_ADMIN_TOKEN": "fixture-admin"}):
            return self.run_program("publish", "--root", str(self.repository), "--plan", str(self.plan_path),
                                    "--files", str(self.directory / "unused"), "--receipt", str(self.receipt_path), *self.api_options())

    def assert_staged(self, name: str = "staged") -> None:
        result = self.stage(name)
        self.assertEqual(0, result.status, result.stdout + result.stderr + result.summary)


class LocalPublicationTests(LocalPublicationFixture):
    def test_publishes_existing_draft_exactly_once_and_records_the_verdict_and_policy(self) -> None:
        self.assert_staged()
        verifier_files = self.directory / "staged"
        checked = self.run_program("verify-staged", "--receipt", str(self.receipt_path), "--files", str(verifier_files))
        self.assertEqual(0, checked.status, checked.stdout + checked.stderr)
        self.assertEqual(self.submitted, {path.name: path.read_bytes() for path in verifier_files.iterdir()})
        result = self.publish_draft()
        self.assertEqual(0, result.status, result.stdout + result.stderr + result.summary)
        self.assertEqual([self.draft], self.github.published)
        self.assertTrue(self.draft["immutable"])
        self.assertFalse(self.draft["prerelease"])
        self.assertEqual(self.draft["id"], self.github.latest)
        self.assertEqual("Mod local/v1", self.draft["name"])
        self.assertIn("# First release", self.draft["body"])
        self.assertIn("maintainer's signed compatibility claims", self.draft["body"])
        assets = self.github.assets[self.draft["id"]]
        self.assertEqual(self.submitted, {name: data for name, data in assets.items() if name != "verification.json"})
        record = json.loads(assets["verification.json"])
        self.assertEqual((123, 456, 987, "ci / verdict"), tuple(record["ci"][key] for key in ("run-id", "job-id", "check-id", "check")))
        self.assertEqual(self.commit_sha, record["signer-policy"]["revision"])
        self.assertEqual({name: hashlib.sha256(data).hexdigest() for name, data in self.submitted.items()}, record["files"])
        self.assertEqual({"Bearer fixture-admin"}, {request.headers["authorization"] for request in self.github.requests
                                                   if request.path.endswith("/immutable-releases")})
        self.assert_staged("retry-staged")
        retried = self.publish_draft()
        self.assertEqual(0, retried.status, retried.stdout + retried.stderr + retried.summary)
        self.assertIn("already holds this immutable release", retried.summary)
        self.assertEqual(1, sum(request.method == "PATCH" for request in self.github.requests))

    def test_verifier_only_receives_the_exact_assets_attested_by_stage(self) -> None:
        self.assert_staged()
        files = self.directory / "staged"
        player = files / "mod.txt"
        arguments = ["--receipt", str(self.receipt_path), "--files", str(files)]
        requests = self.github.requests.copy()
        player.write_bytes(b"changed")
        changed = self.run_program("verify-staged", *arguments)
        self.assertEqual(1, changed.status)
        self.assertIn("mod.txt", changed.stdout)
        self.assertIn("digest", changed.stdout)
        player.unlink()
        (files / "extra.txt").write_bytes(b"extra")
        reshaped = self.run_program("verify-staged", *arguments)
        self.assertEqual(1, reshaped.status)
        self.assertIn("Missing: mod.txt. Extra: extra.txt.", reshaped.stdout)
        self.assertEqual(requests, self.github.requests)

    def test_no_or_multiple_drafts_stop_before_mutation(self) -> None:
        duplicate = self.github.hold_release(self.tag_name, draft=True)
        ambiguous = self.stage()
        self.assertEqual(1, ambiguous.status)
        self.assertIn("Found 2", ambiguous.summary)
        del self.github.releases[self.draft["id"]], self.github.releases[duplicate["id"]]
        absent = self.stage()
        self.assertEqual(1, absent.status)
        self.assertIn("Found 0", absent.summary)
        self.assertFalse(any(request.method != "GET" for request in self.github.requests))

    def test_current_policy_revocation_between_staging_and_publish_keeps_the_draft(self) -> None:
        self.assert_staged()
        _, other_signer = self.key("other")
        self.commit({SIGNERS: other_signer})
        self.publish_main()
        self.github.protected_branch = self.repository_head()
        result = self.publish_draft()
        self.assertEqual(1, result.status)
        self.assertIn("no valid signature", result.summary)
        self.assertTrue(self.draft["draft"])

    def test_immutability_must_be_confirmed_and_a_failed_patch_can_resume(self) -> None:
        self.assert_staged()
        self.github.immutable_releases = False
        disabled = self.publish_draft()
        self.assertEqual(1, disabled.status)
        self.assertIn("did not confirm that immutable releases are enabled", disabled.summary)
        self.assertTrue(self.draft["draft"])
        self.assertNotIn("verification.json", self.github.assets[self.draft["id"]])
        self.github.immutable_releases = True
        refused_patch = ("PATCH", f"/repos/{CONSUMER}/releases/{self.draft['id']}$")
        self.github.refuse[refused_patch] = 503
        result = self.publish_draft()
        self.assertEqual(1, result.status)
        self.assertIn("still a draft", result.summary)
        self.assertTrue(self.draft["draft"])
        del self.github.refuse[refused_patch]
        self.github.lose_patch_response = True
        self.assert_staged("retry-staged")
        recovered = self.publish_draft()
        self.assertEqual(0, recovered.status, recovered.stdout + recovered.stderr + recovered.summary)
        self.assertEqual([self.draft], self.github.published)
        self.assertEqual(1, sum(request.method == "POST" and request.query.get("name") == ["verification.json"]
                                for request in self.github.requests))

    def test_extra_asset_inserted_after_hosted_upload_stops_publication(self) -> None:
        self.assert_staged()
        self.github.after_upload = lambda: self.github.hold_asset(self.draft["id"], "extra.txt", b"extra")
        result = self.publish_draft()
        self.assertEqual(1, result.status)
        self.assertIn("Extra: extra.txt", result.summary)
        self.assertTrue(self.draft["draft"])
        self.assertFalse(any(request.method == "PATCH" for request in self.github.requests))

    def test_after_publication_reads_immutable_assets_and_reports_discrepancy(self) -> None:
        self.assert_staged()
        self.github.after_patch = lambda release_id: self.github.hold_asset(release_id, "mod.txt", b"changed")
        result = self.publish_draft()
        self.assertEqual(1, result.status)
        self.assertIn(f"release `{self.tag_name}` ({self.draft['id']})", result.summary)
        self.assertIn("mod.txt (expected sha256:", result.summary)
        self.assertFalse(any(request.method == "DELETE" for request in self.github.requests))


class LocalReplacementTests(LocalPublicationFixture):
    replace_previous = True

    def test_completed_dispatch_resumes_only_the_recorded_replacement(self) -> None:
        self.assert_staged()
        previous = next(item for item in self.github.published if item["tag_name"] == "local/previous")
        refused = ("DELETE", f"/repos/{CONSUMER}/releases/{previous['id']}$")
        self.github.refuse[refused] = 503
        first = self.publish_draft()
        self.assertEqual(1, first.status)
        self.assertIn("removing the previous release", first.summary)
        self.assertIn(previous, self.github.published)
        self.assertIn(self.draft, self.github.published)
        del self.github.refuse[refused]
        for attempt in ("retry-1", "retry-2"):
            self.assert_staged(attempt)
            retried = self.publish_draft()
            self.assertEqual(0, retried.status, retried.stdout + retried.stderr + retried.summary)
            self.assertEqual(["local/old", self.tag_name], [item["tag_name"] for item in self.github.published])
        self.assertEqual(1, sum(request.method == "PATCH" for request in self.github.requests))


if __name__ == "__main__":
    unittest.main()
