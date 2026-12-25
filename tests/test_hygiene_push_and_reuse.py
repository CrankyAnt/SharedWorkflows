"""The hygiene decision on a push through the push lookup and shared CI digests."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tests import temporary_support
from tests.hygiene_fixtures import fixture_repository, git
from tests.hygiene_process import hygiene

CHECKS = ("actionlint", "zizmor", "packages", "markdown", "reuse")
DIGESTS = {
    "hygiene:actionlint": "a" * 64,
    "hygiene:zizmor": "b" * 64,
    "hygiene:zizmor-policy": "c" * 64,
    "hygiene:packages": "d" * 64,
    "hygiene:markdown": "e" * 64,
    "hygiene:reuse": "f" * 64,
}


class HygieneFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = temporary_support.Directory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = fixture_repository(self.root / "repo", {"README.md": "start\n", "src/app.py": "print(1)\n"})
        self.base = git(self.repo, "rev-parse", "HEAD")

    def commit(self, files: dict[str, str]) -> str:
        for relative, content in files.items():
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "feat: change")
        return git(self.repo, "rev-parse", "HEAD")

    def decide(self, *arguments: str) -> tuple[dict[str, str], str, str]:
        output, summary = self.root / "output.txt", self.root / "summary.md"
        output.write_text("", encoding="utf-8")
        summary.write_text("", encoding="utf-8")
        result = hygiene("changes", self.repo, "--github-output", str(output), "--summary", str(summary), *arguments)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        decisions = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        return decisions, result.stdout, summary.read_text(encoding="utf-8")

    def lookup(self, **fields) -> str:
        path = self.root / "push-lookup.json"
        path.write_text(json.dumps({"reason": "fixture", **fields}), encoding="utf-8")
        return str(path)


class PushLookupTests(HygieneFixture):
    # A change of the workflows, of the Markdown files and of the package files, and the checks that each selects.
    WORKFLOW, MARKDOWN, PACKAGE = {".github/workflows/ci.yml": "x: 1\n"}, {"docs/notes.md": "n\n"}, {"web/package.json": "{}\n"}

    def landing(self, case: str, head: str, landing_base: str, last_passed: str | None, tested_base: str | None = None,
                passed: tuple[str, ...] = (), record_fallback: str | None = None, is_merge: bool = True) -> tuple[set[str], dict[str, int], dict[str, int]]:
        """The checks that a landing runs, those it takes over and its fallbacks. ``passed`` are the checks that the
        record of its pull request, whose run 4100 tested it, holds for the landed tree and digests."""
        shared, fallbacks = self.root / "shared-lookup.json", self.root / "fallbacks.json"
        shared.write_text(json.dumps({"digests": DIGESTS, "previous": DIGESTS, "passed_on_tree": {f"hygiene:{name}": 4100 for name in passed},
                                      "record_fallback": record_fallback}), encoding="utf-8")
        lookup = self.lookup(case=case, head=head, landing_base=landing_base, tested_base=tested_base or landing_base, pull_request=7,
                             tested_run=4100, tested_digests=DIGESTS, landed_is_merge=is_merge, last_passed=last_passed and {"commit": last_passed, "run": 5200})
        decisions, _, _ = self.decide("--lookup", lookup, "--shared-lookup", str(shared), "--fallbacks", str(fallbacks))
        self.assertEqual("true" if {"true"} & {decisions["actionlint"], decisions["zizmor"]} else "false", decisions["workflows"])
        return ({name for name in CHECKS if decisions[name] == "true"}, json.loads(decisions["taken-over"]),
                json.loads(fallbacks.read_text(encoding="utf-8")))

    def test_a_landing_on_a_passed_base_with_the_tested_tree_takes_over_every_check_that_its_change_selects(self) -> None:
        head = self.commit(self.WORKFLOW | self.MARKDOWN | self.PACKAGE)
        selected = ("actionlint", "markdown", "packages", "zizmor")
        self.assertEqual((set(), dict.fromkeys(selected, 4100), {}), self.landing("identical", head, self.base, self.base, passed=selected))
        self.assertEqual(({"markdown"}, dict.fromkeys(("actionlint", "packages", "zizmor"), 4100), {}),
                         self.landing("identical", head, self.base, self.base, passed=("actionlint", "packages", "zizmor")),
                         "the record names no pass of the link check, so the equal tree alone does not spare it")

    def test_after_a_red_run_a_landing_runs_the_check_that_failed_unless_its_pull_request_passed_it_on_the_landed_tree(self) -> None:
        broken = self.commit(self.MARKDOWN)
        between = self.commit({"src/app.py": "print(2)\n"})
        for label, landing_base in (("the landing after the red one", broken), ("a later landing", between)):
            git(self.repo, "checkout", "-q", "--detach", landing_base)
            head = self.commit({"web/package.json": "{}\n"})
            for passed, runs in ((("packages",), {"markdown"}), (("markdown", "packages"), set())):
                with self.subTest(lands=label, passed=passed):
                    self.assertEqual((runs, dict.fromkeys(passed, 4100), {}), self.landing("identical", head, landing_base, self.base, passed=passed))

    def test_a_check_that_an_unpassed_newer_base_can_affect_takes_over_no_pass_of_the_pull_request(self) -> None:
        newer = self.commit(self.MARKDOWN)
        head = self.commit(self.PACKAGE)
        both = ("markdown", "packages")
        self.assertEqual(({"markdown"}, {"packages": 4100}, {}), self.landing("identical", head, newer, self.base, self.base, both))
        self.assertEqual((set(), {"packages": 4100}, {}), self.landing("identical", head, newer, newer, self.base, both),
                         "the newer base passed the link check, and the landing changes nothing that it reads")

    def test_a_landing_without_a_last_passed_commit_runs_every_check_and_takes_over_nothing(self) -> None:
        head = self.commit(self.MARKDOWN)
        for case in ("identical", "own"):
            with self.subTest(case=case):
                self.assertEqual(({"actionlint", "zizmor", "packages", "markdown"}, {}, {}),
                                 self.landing(case, head, self.base, None, passed=("markdown", "packages")))

    def test_a_landing_whose_pull_request_was_tested_on_an_older_base_runs_what_that_change_and_the_newer_base_can_each_affect(self) -> None:
        older = self.commit(self.PACKAGE)
        newer = self.commit(self.WORKFLOW)
        head = self.commit({".github/workflows/other.yml": "y: 1\n"} | self.MARKDOWN)
        linters = {"actionlint", "zizmor"}
        for label, tested_base, last_passed, runs in (
                ("the newer base passed", older, newer, linters),
                ("the newer base has not passed", older, older, linters),
                ("neither did the tested base, whose own change can affect the package check", older, self.base, linters | {"packages"})):
            with self.subTest(label):
                self.assertEqual((runs, {}, {}), self.landing("behind", head, newer, last_passed, tested_base))
        passed, broken, newer = head, self.commit({"docs/more.md": "m\n"}), self.commit({"src/app.py": "print(2)\n"})
        head = self.commit({"docs/notes.md": "changed\n"})
        self.assertEqual(({"markdown"}, {}, {}), self.landing("behind", head, newer, passed, broken),
                         "a check that failed before the tested base runs, because the tree is not the one that the pull request passed")

    def test_a_landing_that_is_not_the_merge_of_its_tested_head_runs_each_check_that_its_changes_can_affect(self) -> None:
        newer = self.commit({"src/app.py": "print(2)\n"})
        head = self.commit(self.WORKFLOW | self.MARKDOWN)
        self.assertEqual((set(), {}, {}), self.landing("behind", head, newer, newer, self.base))
        self.assertEqual(({"actionlint", "zizmor", "markdown"}, {}, {}), self.landing("behind", head, newer, newer, self.base, is_merge=False))

    def test_a_landing_without_a_tested_run_decides_over_every_change_since_the_last_passed_commit(self) -> None:
        broken = self.commit(self.MARKDOWN)
        head = self.commit(self.PACKAGE)
        path = self.lookup(case="own", head=head, landing_base=broken, last_passed={"commit": self.base, "run": 5200})
        decisions, _, _ = self.decide("--lookup", path)
        self.assertEqual({"markdown", "packages"}, {name for name in CHECKS if decisions[name] == "true"})

    def test_a_record_that_cannot_be_read_counts_only_when_a_check_runs_for_it(self) -> None:
        for files, runs, fallbacks in ((self.MARKDOWN, {"markdown"}, {"hygiene-missing-pr-results": 1}), ({"src/app.py": "print(2)\n"}, set(), {})):
            with self.subTest(runs=runs):
                git(self.repo, "checkout", "-q", "--detach", self.base)
                self.assertEqual((runs, {}, fallbacks), self.landing("identical", self.commit(files), self.base, self.base, record_fallback="missing-pr-results"))

    def test_a_lookup_together_with_a_base_is_refused(self) -> None:
        head = self.commit({"docs/notes.md": "n\n"})
        result = hygiene("changes", self.repo, "--lookup", self.lookup(case="own", head=head, landing_base=self.base), "--base", self.base, "--head", head)
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)

    def test_a_missing_or_unreadable_lookup_selects_every_check_instead_of_none(self) -> None:
        corrupt = self.root / "corrupt-lookup.json"
        corrupt.write_text("{not json\n", encoding="utf-8")
        incomplete = self.root / "incomplete-lookup.json"
        incomplete.write_text(json.dumps({"case": "unknown"}), encoding="utf-8")
        for path in (str(self.root / "missing-lookup.json"), str(corrupt), str(incomplete)):
            with self.subTest(lookup=path):
                decisions, stdout, summary = self.decide("--lookup", path)
                self.assertEqual({"true"}, {decisions[name] for name in CHECKS if name != "reuse"}, stdout)
                self.assertEqual("true", decisions["workflows"])
                self.assertEqual("false", decisions["reuse"], "the fixture has no REUSE.toml")
                self.assertIn("could not be read", summary)

    def test_a_behind_lookup_with_an_unreadable_side_selects_every_check(self) -> None:
        head = self.commit({"docs/notes.md": "n\n"})
        decisions, _, _ = self.decide("--lookup", self.lookup(case="behind", head=head, landing_base=self.base, tested_base="0" * 40))
        self.assertEqual({"true"}, {decisions[name] for name in CHECKS if name != "reuse"})
        self.assertEqual("true", decisions["workflows"])


class HygieneFallbackTests(HygieneFixture):
    """Every hygiene fallback to running more emits a counted notice by reason, and ``changes --fallbacks`` writes the
    counts that ``plan.py plan --hygiene-fallbacks`` adds to the plan's fallbacks."""

    def fallbacks(self, *arguments: str) -> tuple[dict[str, int], str]:
        path = self.root / "hygiene-fallbacks.json"
        _, stdout, _ = self.decide("--fallbacks", str(path), *arguments)
        return json.loads(path.read_text(encoding="utf-8")), stdout

    def test_an_unreadable_push_lookup_counts_the_hygiene_and_the_gitleaks_fallback(self) -> None:
        counts, stdout = self.fallbacks("--lookup", str(self.root / "missing-lookup.json"))
        self.assertEqual({"gitleaks-unreadable-push-lookup": 1, "hygiene-unreadable-push-lookup": 1}, counts)
        self.assertIn("::notice title=ci-fallback::hygiene-unreadable-push-lookup: every hygiene check runs: the push lookup could not be read", stdout)

    def test_unknown_changed_files_count_the_hygiene_and_the_gitleaks_fallback(self) -> None:
        head = self.commit({"docs/notes.md": "n\n"})
        counts, stdout = self.fallbacks("--base", "0" * 40, "--head", head)
        self.assertEqual({"gitleaks-range-unknown": 1, "hygiene-changed-files-unknown": 1}, counts)
        self.assertIn("::notice title=ci-fallback::hygiene-changed-files-unknown: every hygiene check runs: the changed files could not be determined", stdout)

    def test_a_readable_range_counts_no_fallback(self) -> None:
        head = self.commit({"docs/notes.md": "n\n"})
        for arguments in (("--base", self.base, "--head", head), ("--lookup", self.lookup(case="own", head=head, landing_base=self.base,
                                                                                                          last_passed={"commit": self.base, "run": 5200}))):
            with self.subTest(arguments=arguments[0]):
                counts, stdout = self.fallbacks(*arguments)
                self.assertEqual({}, counts)
                self.assertNotIn("title=ci-fallback", stdout)


class HygieneSharedDigestTests(HygieneFixture):
    """Hygiene check selection through shared CI digests: compared with the previous default-branch record on pull
    requests and landings, and with the tested digests for a check that only a pull request tested on an older base can
    affect, zizmor-policy only without a consumer zizmor config, missing-on-either-side
    counts as moved, and unreadable digests fail closed with counted fallbacks."""

    DIGESTS = DIGESTS

    def write_shared(self, digests: dict[str, str] | None, previous: dict[str, str] | None) -> str:
        path = self.root / "shared-lookup.json"
        path.write_text(json.dumps({"digests": digests, "previous": previous}), encoding="utf-8")
        return str(path)

    def test_a_moved_hygiene_digest_on_a_pull_request_runs_only_its_check(self) -> None:
        head = self.commit({"src/app.py": "print(2)\n"})
        for key, expected_check in (
            ("hygiene:actionlint", "actionlint"),
            ("hygiene:zizmor", "zizmor"),
            ("hygiene:packages", "packages"),
            ("hygiene:markdown", "markdown"),
        ):
            with self.subTest(moved=key):
                moved = {**self.DIGESTS, key: "1" * 64}
                decisions, stdout, _ = self.decide("--base", self.base, "--head", head, "--shared-lookup", self.write_shared(moved, self.DIGESTS))
                expected = {name: ("true" if name == expected_check else "false") for name in CHECKS}
                self.assertEqual(expected, {name: decisions[name] for name in CHECKS}, stdout)
                self.assertEqual("true" if expected_check in ("actionlint", "zizmor") else "false", decisions["workflows"])
                self.assertIn(f"`{key}` digest moved", stdout)

        # hygiene:reuse stays false without REUSE.toml and runs with REUSE.toml.
        moved_reuse = {**self.DIGESTS, "hygiene:reuse": "1" * 64}
        decisions, _, _ = self.decide("--base", self.base, "--head", head, "--shared-lookup", self.write_shared(moved_reuse, self.DIGESTS))
        self.assertEqual("false", decisions["reuse"])
        base_licensed = self.commit({"REUSE.toml": "version = 1\n"})
        head_licensed = self.commit({"src/app.py": "print(3)\n"})
        decisions, stdout, _ = self.decide("--base", base_licensed, "--head", head_licensed, "--shared-lookup", self.write_shared(moved_reuse, self.DIGESTS))
        self.assertEqual("true", decisions["reuse"])
        self.assertIn("`hygiene:reuse` digest moved", stdout)

    def test_zizmor_policy_digest_applies_only_when_the_repository_has_no_own_zizmor_config(self) -> None:
        head = self.commit({"src/app.py": "print(2)\n"})
        moved_policy = {**self.DIGESTS, "hygiene:zizmor-policy": "1" * 64}
        decisions, stdout, _ = self.decide("--base", self.base, "--head", head, "--shared-lookup", self.write_shared(moved_policy, self.DIGESTS))
        self.assertEqual("true", decisions["zizmor"], stdout)
        self.assertEqual("true", decisions["workflows"])
        self.assertEqual("false", decisions["actionlint"])

        base_with_cfg = self.commit({".github/zizmor.yml": "rules: {}\n"})
        head_with_cfg = self.commit({"src/app.py": "print(3)\n"})
        decisions, stdout, _ = self.decide("--base", base_with_cfg, "--head", head_with_cfg, "--shared-lookup", self.write_shared(moved_policy, self.DIGESTS))
        self.assertEqual("false", decisions["zizmor"], stdout)
        self.assertEqual("false", decisions["workflows"])

    def test_a_landing_runs_a_check_whose_digest_moved_unless_the_older_tested_run_passed_it_under_that_digest(self) -> None:
        tested_base = self.commit({"REUSE.toml": "version = 1\n", "docs/guide.md": "v1\n", "pyproject.toml": "[project]\nname = 'app'\n"})
        # The newer base adds a file and edits Markdown; the pull request edits a package file.
        newer = self.commit({"src/from_main.py": "1\n", "docs/guide.md": "v2\n"})
        head = self.commit({"pyproject.toml": "[project]\nname = 'app'\nversion = '1.0'\n"})
        moved = self.DIGESTS | {"hygiene:reuse": "1" * 64, "hygiene:packages": "2" * 64}
        fallbacks = self.root / "fallbacks.json"
        for label, current, tested, previous, last_passed, runs, counted in (
                ("moved before the pull request ran", moved, moved, self.DIGESTS, newer, {"reuse"}, {}),
                ("moved after the pull request ran", moved, self.DIGESTS, self.DIGESTS, newer, {"reuse", "packages"}, {}),
                ("moved back since the pull request ran", self.DIGESTS, moved, self.DIGESTS, newer, {"packages"}, {}),
                ("moved, and the newer base has not passed", moved, moved, self.DIGESTS, tested_base, {"reuse", "packages", "markdown"}, {}),
                ("unknown digests of the default branch", moved, moved, None, newer, {"reuse", "markdown"}, {"hygiene-unreadable-shared-digests": 1}),
                ("unknown tested digests", self.DIGESTS, None, self.DIGESTS, newer, {"packages"}, {"hygiene-unreadable-tested-digests": 1})):
            with self.subTest(label):
                lookup = self.lookup(case="behind", head=head, landing_base=newer, tested_base=tested_base, pull_request=9, tested_run=4100,
                                     tested_digests=tested, landed_is_merge=True, last_passed={"commit": last_passed, "run": 5200})
                decisions, stdout, _ = self.decide("--lookup", lookup, "--shared-lookup", self.write_shared(current, previous), "--fallbacks", str(fallbacks))
                self.assertEqual(runs, {name for name in CHECKS if decisions[name] == "true"}, stdout)
                self.assertEqual(counted, json.loads(fallbacks.read_text(encoding="utf-8")))

    def test_missing_digest_on_either_side_and_unreadable_shared_lookup_fail_closed(self) -> None:
        head = self.commit({"src/app.py": "print(2)\n"})
        without_links = {k: v for k, v in self.DIGESTS.items() if k != "hygiene:markdown"}
        for label, current, previous in (("missing from current", without_links, self.DIGESTS), ("missing from previous", self.DIGESTS, without_links)):
            with self.subTest(case=label):
                decisions, _, _ = self.decide("--base", self.base, "--head", head, "--shared-lookup", self.write_shared(current, previous))
                self.assertEqual("true", decisions["markdown"])
                self.assertEqual("false", decisions["packages"])

        fallbacks_file = self.root / "hygiene-fallbacks.json"
        decisions, stdout, _ = self.decide("--base", self.base, "--head", head, "--shared-lookup", self.write_shared(self.DIGESTS, None),
                                           "--fallbacks", str(fallbacks_file))
        self.assertEqual({"true"}, {decisions[name] for name in CHECKS if name != "reuse"})
        self.assertEqual({"hygiene-unreadable-shared-digests": 1}, json.loads(fallbacks_file.read_text(encoding="utf-8")))
        self.assertIn("::notice title=ci-fallback::hygiene-unreadable-shared-digests:", stdout)


if __name__ == "__main__":
    unittest.main()
