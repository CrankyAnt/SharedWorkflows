"""Which earlier releases of a named release kind a new one removes, and which stay when a step of it fails."""

from __future__ import annotations

import unittest

from tests.pipeline_fixtures import git
from tests.release_fixtures import CONFIGURATION, CONSUMER, FixtureRelease, kinds_configuration, release_kind


class NamedReleaseRetentionTests(FixtureRelease):
    def test_a_missing_tracked_file_or_a_failed_package_script_preserves_the_previous_release(self) -> None:
        self.use_kinds(release_kind("nightly", "nightly-*", notes="NOTES.md", **{"replace-previous": True}))
        self.dated_tag("nightly-1", 1)
        _, previous = self.successful_release("nightly-1")
        self.use_kinds(release_kind("nightly", "nightly-*", notes="NOTES.md", files=["untracked.zip"], **{"replace-previous": True}))
        self.dated_tag("nightly-2", 2)
        (self.repository / "untracked.zip").write_bytes(b"not at the signed commit")
        planned, result = self.release_run("nightly-2")
        self.assertEqual((1, None), (planned.status, result))
        self.assertIn("`untracked.zip` is not a tracked regular file", planned.summary)
        (self.repository / "untracked.zip").unlink()
        self.use_kinds(release_kind("nightly", "nightly-*", notes="NOTES.md", script="ci/build-release.sh",
                                    files=["dist/tool.txt"], **{"replace-previous": True}), **{"ci/build-release.sh": "exit 23\n"})
        self.dated_tag("nightly-3", 3)
        planned, result = self.release_run("nightly-3", build_exit=23)
        self.assertEqual((0, None), (planned.status, result))
        self.assertEqual([previous], self.github.published)
        self.assertEqual(b"A licence.\n", self.github.assets[previous["id"]]["LICENSE.md"])

    def test_replacement_removes_only_the_preceding_managed_release_and_preserves_both_tags(self) -> None:
        base = self.use_kinds(release_kind("nightly", "nightly-*", prerelease=True, notes="NOTES.md", **{"replace-previous": True}),
                              release_kind("beta", "beta-*", prerelease=True, notes="NOTES.md"))
        self.dated_tag("nightly-old", 1)
        self.dated_tag("nightly-1", 2)
        self.dated_tag("nightly-manual", 3)
        self.dated_tag("beta-1", 4)
        self.dated_tag("nightly-2", 5)
        _, previous = self.successful_release("nightly-1")
        manual = self.github.hold_release("nightly-manual", prerelease=True)
        manual["body"] = previous["body"]
        _, different_kind = self.successful_release("beta-1")
        _, successor = self.successful_release("nightly-2")
        self.assertEqual([manual, different_kind, successor], self.github.published)
        self.assertNotIn(previous["id"], self.github.assets)
        self.assertEqual(b"A licence.\n", self.github.assets[successor["id"]]["LICENSE.md"])
        writes = [(request.method, request.path) for request in self.github.requests if request.method in ("PATCH", "DELETE")]
        release_path = f"/repos/{CONSUMER}/releases"
        self.assertEqual([("PATCH", f"{release_path}/{successor['id']}"), ("DELETE", f"{release_path}/{previous['id']}")], writes[-2:])
        for tag in ("nightly-1", "nightly-2"):
            self.assertEqual(git(self.repository, "rev-parse", f"refs/tags/{tag}"), self.github.tags[tag]["sha"])

        self.github.requests.clear()
        _, retry = self.release_run("nightly-2")
        self.assertEqual(1, retry.status)
        self.assertIn("a release of the tag `nightly-2` exists", retry.summary)
        self.successful_release("nightly-old")
        # This later tag has a signed date newer than the successor but names a competing history.
        git(self.repository, "checkout", "--quiet", "--detach", f"{base}^")
        self.commit({CONFIGURATION: kinds_configuration(release_kind("nightly", "nightly-*", prerelease=True, notes="NOTES.md", **{"replace-previous": True})),
                     "NOTES.md": "Notes on a competing history.\n"})
        self.dated_tag("nightly-competing", 6)
        self.successful_release("nightly-competing")
        self.assertEqual([], [request.path for request in self.github.requests if request.method == "DELETE"])
        self.assertIn(successor, self.github.published)

    def test_upload_or_publish_failure_and_unconfirmed_assets_preserve_the_previous_release(self) -> None:
        self.use_kinds(release_kind("nightly", "nightly-*", notes="NOTES.md", **{"replace-previous": True}))
        self.dated_tag("nightly-1", 1)
        _, previous = self.successful_release("nightly-1")
        cases = (("upload", ("POST", "/upload/"), "uploading"),
                 ("publish", ("PATCH", f"/repos/{CONSUMER}/releases/"), "publishing"),
                 ("confirm", None, "did not confirm"))
        for day, (name, refused, message) in enumerate(cases, start=2):
            with self.subTest(failure=name):
                tag = f"nightly-{day}"
                self.dated_tag(tag, day)
                self.github.requests.clear()
                self.github.refuse = {refused: 503} if refused else {}
                self.github.unconfirmed_assets = name == "confirm"
                _, result = self.release_run(tag)
                self.assertEqual(1, result.status, result.summary)
                self.assertIn(message, result.summary)
                self.assertIn(previous, self.github.published)
                self.assertEqual(b"A licence.\n", self.github.assets[previous["id"]]["LICENSE.md"])
                self.assertEqual([], [request for request in self.github.requests if request.method == "DELETE"])

    def test_retention_added_after_publication_keeps_the_newest_two_and_preserves_other_releases(self) -> None:
        self.use_kinds(release_kind("preview", "preview-*", notes="NOTES.md"))
        for day in (1, 2, 3):
            self.dated_tag(f"preview-{day}", day)
            self.successful_release(f"preview-{day}")
        self.dated_tag("preview-manual", 4)
        self.github.hold_tag("preview-manual", self.repository_head(),
                             tag_object=git(self.repository, "rev-parse", "refs/tags/preview-manual"))
        manual = self.github.hold_release("preview-manual")
        self.use_kinds(release_kind("preview", "preview-*", notes="NOTES.md", **{"keep-releases": 2}))
        self.dated_tag("preview-4", 5)
        _, successor = self.successful_release("preview-4")
        self.assertEqual(["preview-3", "preview-manual", "preview-4"], [item["tag_name"] for item in self.github.published])
        self.assertIn(manual, self.github.published)
        self.assertIn(successor, self.github.published)
        self.assertEqual({"preview-1", "preview-2", "preview-3", "preview-manual", "preview-4"}, set(self.github.tags))

    def test_cleanup_failure_reports_the_two_releases_after_successful_publication(self) -> None:
        self.use_kinds(release_kind("nightly", "nightly-*", notes="NOTES.md", **{"replace-previous": True}))
        self.dated_tag("nightly-1", 1)
        _, previous = self.successful_release("nightly-1")
        self.commit({"LICENSE.md": "New package content.\n"})
        self.dated_tag("nightly-2", 2)
        self.github.refuse[("DELETE", f"/repos/{CONSUMER}/releases/{previous['id']}$")] = 503
        _, result = self.release_run("nightly-2")
        self.assertEqual(1, result.status, result.summary)
        successor = next(item for item in self.github.published if item["tag_name"] == "nightly-2")
        self.assertIn(f"`nightly-1` ({previous['id']})", result.summary)
        self.assertIn(f"`nightly-2` ({successor['id']})", result.summary)
        self.assertIn("HTTP 503", result.summary)
        self.assertIn(previous, self.github.published)
        self.assertEqual(b"New package content.\n", self.github.assets[successor["id"]]["LICENSE.md"])


if __name__ == "__main__":
    unittest.main()
