"""The releases of the named release kinds of ``github-release``: their settings, notes, signatures and drafts."""

from __future__ import annotations

import unittest

from tests.release_fixtures import FixtureRelease, release_kind


class NamedReleaseTests(FixtureRelease):
    def test_each_kind_applies_its_title_files_runner_and_publication_flags(self) -> None:
        package_script = ('mkdir -p dist\n'
                          'printf "built from %s\\n" "$(cat VERSION)" > dist/tool.txt\n'
                          'echo overwritten > NOTES.md\n')
        self.use_kinds(
            release_kind("stable", "v*", title="Tool {version}", notes="NOTES.md", latest=True),
            release_kind("beta", "beta-*", title="Preview {tag}", prerelease=True, notes="NOTES.md",
                         files=["dist/tool.txt"], script="ci/build-release.sh", setups=["python-3.14", "dotnet-10"],
                         **{"runner-label": "windows-2025"}),
            release_kind("review", "review-*", title="Review {tag}", draft=True, notes="NOTES.md", files=[".tracked"]),
            release_kind("full", "full-*", notes="NOTES.md"),
            **{".tracked": "hidden asset\n", "ci/build-release.sh": package_script},
        )
        for tag in ("v1.4.0", "beta-1", "review-1", "full-1"):
            self.tag(tag, key=self.maintainer)
        self.commit({"LICENSE.md": "A later licence.\n", "VERSION": "2.0.0\n", "NOTES.md": "Notes from a later commit.\n"})
        _, stable = self.successful_release("v1.4.0")
        self.assertEqual(("Tool 1.4.0", False, False), (stable["name"], stable["draft"], stable["prerelease"]))
        self.assertEqual({"LICENSE.md": b"A licence.\n"}, self.github.assets[stable["id"]])
        self.assertEqual(stable["id"], self.github.latest)
        plan, beta = self.successful_release("beta-1")
        self.assertEqual("windows-2025", plan["runner"])
        self.assertEqual([{"tool": "python", "version": "3.14"}, {"tool": "dotnet", "version": "10.0.x"}], plan["setups"])
        self.assertEqual(("Preview beta-1", False, True), (beta["name"], beta["draft"], beta["prerelease"]))
        self.assertEqual({"tool.txt": b"built from 1.4.0\n"}, self.github.assets[beta["id"]])
        self.assertEqual("Notes from the tag.\n", beta["body"].split("\n\n<!--", 1)[0])
        self.assertEqual(stable["id"], self.github.latest)
        _, draft = self.successful_release("review-1")
        self.assertEqual(("Review review-1", True, False), (draft["name"], draft["draft"], draft["prerelease"]))
        self.assertEqual({".tracked": b"hidden asset\n"}, self.github.assets[draft["id"]])
        self.assertEqual("Notes from the tag.\n", draft["body"])
        _, full = self.successful_release("full-1")
        self.assertFalse(full["draft"] or full["prerelease"])
        self.assertEqual(stable["id"], self.github.latest)

    def test_generated_notes_use_the_nearest_published_release_of_the_base_kind(self) -> None:
        self.use_kinds(release_kind("stable", "stable-*"),
                       release_kind("beta", "beta-*", prerelease=True, **{"notes-base": "stable"}))
        self.tag("stable-1", key=self.maintainer)
        self.github.hold_release("stable-1")
        self.commit({"VERSION": "1.1\n"})
        self.tag("stable-2", key=self.maintainer)
        self.github.hold_release("stable-2", prerelease=True)
        self.commit({"VERSION": "1.2\n"})
        self.tag("stable-3", key=self.maintainer)
        self.github.hold_release("stable-3", draft=True)
        self.tag("beta-1", key=self.maintainer)
        self.github.hold_release("beta-1", prerelease=True)
        self.commit({"VERSION": "1.3\n"})
        self.tag("beta-2", key=self.maintainer)
        self.tag("stable-4", key=self.maintainer)
        for tag in ("beta-2", "stable-4"):
            self.successful_release(tag)
        self.assertEqual([("beta-2", "stable-1"), ("stable-4", "stable-1")],
                         [(request["tag_name"], request["previous_tag_name"]) for request in self.github.generate_requests()])

    def test_a_prerelease_notes_base_can_use_an_earlier_full_release_of_that_kind(self) -> None:
        self.use_kinds(release_kind("beta", "beta-*", notes="NOTES.md"))
        self.dated_tag("beta-1", 1)
        _, previous = self.successful_release("beta-1")
        self.assertFalse(previous["prerelease"])
        self.use_kinds(release_kind("beta", "beta-*", prerelease=True))
        self.dated_tag("beta-2", 2)
        self.successful_release("beta-2")
        self.assertEqual("beta-1", self.github.generate_requests()[0]["previous_tag_name"])
        self.assertIn(previous, self.github.published, "replacing published releases requires explicit opt-in")

    def test_named_releases_need_the_allowed_signature_and_the_passed_verdict(self) -> None:
        self.use_kinds(release_kind("beta", "beta-*", prerelease=True, notes="NOTES.md"))
        stranger, _ = self.key("stranger")
        self.tag("beta-1", key=stranger)
        self.tag("beta-2", key=self.maintainer)
        unsigned, _ = self.release_run("beta-1")
        untested, _ = self.release_run("beta-2", verdict="failure")
        self.assertIn("no valid signature", unsigned.summary)
        self.assertIn("concluded `failure`", untested.summary)
        self.assertEqual({}, self.github.releases)

    def test_a_named_draft_rechecks_the_tag_before_creation_and_after_upload(self) -> None:
        self.use_kinds(release_kind("review", "review-*", draft=True, notes="NOTES.md"))
        self.tag("review-1", key=self.maintainer)
        self.github.after_upload = lambda: self.github.hold_tag("review-1", self.repository_head(), annotated=False)
        _, completed = self.release_run("review-1")
        self.assertEqual(1, completed.status, completed.summary)
        self.assertIn("moved after", completed.summary)
        self.assertIn("The draft of the release was deleted", completed.summary)
        self.assertEqual({}, self.github.releases)
        updates = [(request.method, request.path) for request in self.github.requests if "/git/ref/tags/" in request.path
                   or request.method in ("POST", "PATCH", "DELETE")]
        self.assertEqual(["GET", "POST", "POST", "GET", "DELETE"], [method for method, _ in updates])


if __name__ == "__main__":
    unittest.main()
