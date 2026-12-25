"""What the pipeline's parts run and take over, through the plan and store commands with recorded lookups and records."""

from __future__ import annotations

import io
import json
import unittest
from collections.abc import Collection
from contextlib import redirect_stdout
from pathlib import Path
from typing import NamedTuple

from tests.pipeline_fixtures import CONFIGURATION, SCHEMAS, PipelineFixture, git, plan_program

import suite_selection  # the plan program put its folder on the path

PARTS = ("custom", "dotnet-build", "dotnet-test", "dotnet-verify", "fs25-verify", "node-test", "powershell-test", "python-test", "python-verify")
DIGESTS = {name: str(number) * 64 for number, name in enumerate((*(f"part:{part}" for part in PARTS), "language:python"))} | {"tool:luau-compile": "a" * 64}
CONFIG = """\
    version: 1
    parts:
      custom:
        script: ci/check.sh
        runner-label: windows-2025
        paths: [shared/]
      dotnet-build:
        projects:
          - {sdk-version: "10.0.x", project: tools/server/Server.csproj}
        paths: [tools/]
      dotnet-test:
        projects:
          - {sdk-version: "10.0.x", project: services/shop/Shop.csproj}
        paths: [src/]
      dotnet-verify:
        sdk-version: "10.0.x"
        working-directory: src
      fs25-verify:
        working-directory: mod
        files: [modDesc.xml]
      node-test:
        projects:
          - working-directory: ./web
        paths: [shared/]
      powershell-test:
        scripts:
          - script: checks/first.ps1
            paths: []
          - script: checks/second.ps1
            paths: [shared/]
      python-test:
        projects:
          - {python-version: "3.14", working-directory: backend, install: dev}
        paths: [lib/]
      python-verify:
        projects:
          - {python-version: "3.14", working-directory: backend}
        paths: [lib/]
    """
FILES = {CONFIGURATION: CONFIG, **{path: "1\n" for path in (
    "ci/check.sh", "tools/server/Server.csproj", "services/shop/Shop.csproj", "src/App.cs", "mod/modDesc.xml", "web/package.json", "web/index.js", "checks/first.ps1",
    "checks/second.ps1", "shared/a.txt", "lib/a.py", "backend/app.py", "README.md")}}
FIRST, SECOND = "checks/first.ps1", "checks/second.ps1"
EVERY = {*PARTS, FIRST, SECOND} - {"powershell-test"}


class Run(NamedTuple):
    """One run of the pipeline: a check is a part, or a script of ``powershell-test``."""

    number: int
    ran: set[str]
    reused: dict[str, int]  # each check whose pass was taken over, with the run that the plan names
    plan: dict
    document: dict  # the plan document that the run stored
    passed: dict[str, int]  # the record that the run stored, by reuse key; empty when it stored none
    head: str = ""
    base: str = ""
    merge: str = ""


class PartReuseFixture(PipelineFixture):
    """A consumer without a suite selection whose runs go through the plan, the passed checks and the store."""

    def setUp(self) -> None:
        super().setUp()
        self.schemas = SCHEMAS
        self.base = self.commit(FILES)
        self.default_record = self.directory / "default-record.json"
        self.numbers = iter(range(100, 1000))

    def record_of(self, number: int) -> Path:
        return self.directory / f"record-{number}.json"

    def run_pipeline(self, *arguments: str, failing: Collection[str], digests: dict[str, str], previous: dict[str, str] | None,
                     default_branch: bool = False) -> Run:
        """Plan the checkout, let every started job pass except the ``failing`` ones, and store what passed."""
        number, shared = next(self.numbers), self.directory / "shared-lookup.json"
        shared.write_text(json.dumps({"digests": digests, "previous": previous}), encoding="utf-8")
        outcome = self.plan(*arguments, "--shared-lookup", str(shared), "--default-record", str(self.default_record))
        self.assertEqual(0, outcome.status, outcome.summary)
        parts = outcome.plan["parts"]
        checks = {name: part for name, part in parts.items() if name in PARTS and "scripts" not in part} | parts.get("powershell-test", {}).get("scripts", {})
        jobs = {name: "skipped" if not part["run"] else "failure" if name in failing else "success" for name, part in parts.items()}
        needs, passed, record = self.directory / "needs.json", self.directory / "passed.json", self.default_record if default_branch else self.record_of(number)
        needs.write_text(json.dumps({"plan": {"result": "success", "outputs": outcome.outputs}, **{name: {"result": result, "outputs": {}} for name, result in jobs.items()}}),
                         encoding="utf-8")
        stored = self.directory / "stored.txt"
        stored.unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, plan_program.main(["passed-checks", "--needs", str(needs), "--run-id", str(number), "--output", str(passed)]))
            self.assertEqual(0, suite_selection.main([
                "store", "--needs", str(needs), "--selection-job", "plan", "--passed", str(self.directory / "no-units"), "--checks", str(passed),
                "--run-id", str(number), "--commit", git(self.repository, "rev-parse", "HEAD"), "--tree", git(self.repository, "rev-parse", "HEAD^{tree}"),
                "--digests", json.dumps(digests), "--output", str(record), "--github-output", str(stored), *(["--default-branch"] if default_branch else [])]))
        written = json.loads(record.read_text(encoding="utf-8"))["passed"] if stored.read_text(encoding="utf-8") == "stored=true\n" else {}
        ran = {name for name, check in checks.items() if check["run"]} | {name for name, part in outcome.document["parts"].items() if "combined-into" in part}
        return Run(number, ran, {name: check["reused-run"] for name, check in checks.items() if check.get("reused")}, outcome.plan,
                   outcome.document, written)

    def push(self, base: str, files: dict[str, str | None], after: Run | None = None, *, failing: Collection[str] = (), attempt: int = 1,
             digests: dict[str, str] = DIGESTS, previous: dict[str, str] | None = DIGESTS) -> Run:
        """A push to a pull request into ``base``: its first one, or one ``after`` the run of an earlier push."""
        git(self.repository, "checkout", "-q", "-B", "topic", after.head if after else base)
        head = self.commit(files)
        git(self.repository, "checkout", "-q", "--detach", base)
        git(self.repository, "merge", "-q", "--no-ff", "-m", "merge", head)
        cached = self.record_of(after.number if after else 0)
        run = self.run_pipeline("--base", base, "--head", head, "--compare", "merge-base", "--results", str(cached), "--run-attempt", str(attempt),
                                failing=failing, digests=digests, previous=previous)
        return run._replace(head=head, base=base, merge=git(self.repository, "rev-parse", "HEAD"))

    def land(self, onto: str, change: Run | dict[str, str | None], last_passed: str | None, *, failing: Collection[str] = (), attempt: int = 1,
             digests: dict[str, str] = DIGESTS, previous: dict[str, str] | None = DIGESTS) -> Run:
        """Land a pull request, or files as a direct push, on ``onto``."""
        git(self.repository, "checkout", "-q", "-B", "main", onto)
        found: dict = {"case": "own"}
        if isinstance(change, Run):
            git(self.repository, "merge", "-q", "--squash", change.head)
        landed = self.commit({} if isinstance(change, Run) else change)
        if isinstance(change, Run):
            same = git(self.repository, "diff", "--name-only", landed, change.merge) == ""
            found = {"case": "identical" if same else "behind", "pull_request": 12, "tested_merge": change.merge, "tested_base": change.base, "tested_run": change.number}
        lookup = self.directory / "push-lookup.json"
        lookup.write_text(json.dumps({**found, "head": landed, "landing_base": onto, "reason": "recorded",
                                      "last_passed": {"commit": last_passed, "run": 1} if last_passed else None}), encoding="utf-8")
        run = self.run_pipeline("--lookup", str(lookup), "--results", str(self.record_of(change.number if isinstance(change, Run) else 0)),
                                "--run-attempt", str(attempt), failing=failing, digests=digests, previous=previous, default_branch=True)
        return run._replace(head=landed)

    def passed_base(self) -> Run:
        """The first landing, which has no last passed commit and passes every part."""
        run = self.land(self.base, {"README.md": "first\n"}, None)
        self.assertEqual((EVERY, {}), (run.ran, run.reused))
        return run


EVERY_INPUT = {path: "2\n" for path in ("ci/check.sh", "tools/server/Server.csproj", "services/shop/Shop.csproj", "src/App.cs", "mod/modDesc.xml", "web/index.js", FIRST, SECOND, "backend/app.py")}


class PullRequestReuseTests(PartReuseFixture):
    def test_a_later_push_takes_over_the_passes_of_an_earlier_one_whose_inputs_did_not_change(self) -> None:
        first = self.push(self.base, EVERY_INPUT)
        self.assertEqual((EVERY, {}), (first.ran, first.reused))
        self.assertEqual("repository-hygiene", first.plan["parts"]["repository-hygiene"]["job"])
        self.assertEqual(DIGESTS, first.document["digests"], "a later landing reads the digests of this run from its plan")
        second = self.push(self.base, {"README.md": "2\n"}, first)
        self.assertEqual((set(), dict.fromkeys(EVERY, first.number)), (second.ran, second.reused))
        self.assertEqual("plan", second.plan["parts"]["repository-hygiene"]["job"], "a part that takes over its pass starts no job")
        third = self.push(self.base, {"README.md": "3\n"}, second)
        self.assertEqual(dict.fromkeys(EVERY, first.number), third.reused, "the record names the run that earned the pass")

    def test_only_a_change_to_the_configuration_an_input_a_digest_or_the_runner_label_makes_a_part_run_again(self) -> None:
        first = self.push(self.base, EVERY_INPUT)
        python = {"python-test", "python-verify"}
        for case, files, digests, expected in (
            ("configuration", {CONFIGURATION: CONFIG.replace("working-directory: backend}", "working-directory: backend, format-check: true}")}, {}, {"python-verify"}),
            ("runner label", {CONFIGURATION: CONFIG.replace("windows-2025", "ubuntu-24.04")}, {}, {"custom"}),
            ("paths", {"shared/a.txt": "2\n"}, {}, {"custom", "node-test", SECOND}),
            ("a file that the paths gain", {"shared/b.txt": "1\n"}, {}, {"custom", "node-test", SECOND}),
            ("a renamed file with the same content", {"lib/a.py": None, "lib/b.py": "1\n"}, {}, python),
            ("declared input under ./", {"web/index.js": "3\n"}, {}, {"node-test"}),
            ("declared script", {"ci/check.sh": "3\n"}, {}, {"custom"}),
            ("declared package file", {"mod/modDesc.xml": "3\n"}, {}, {"fs25-verify"}),
            ("implied input", {"services/global.json": "{}\n"}, {}, {"dotnet-test"}),
            ("source of a project without tests", {"tools/server/Program.cs": "1\n"}, {}, {"dotnet-build"}),
            ("MSBuild configuration", {CONFIGURATION: CONFIG.replace("Server.csproj}", "Server.csproj, configuration: Release}")}, {}, {"dotnet-build"}),
            ("formatted file", {"src/App.cs": "3\n"}, {}, {"dotnet-test", "dotnet-verify"}),
            ("part digest", {}, {"part:node-test": "b" * 64}, {"node-test"}),
            ("digest of the build part", {}, {"part:dotnet-build": "b" * 64}, {"dotnet-build"}),
            ("language-step digest", {}, {"language:python": "b" * 64}, python),
            ("list of paths with the same inputs", {CONFIGURATION: CONFIG.replace("paths: [lib/]", 'paths: ["lib/*.py", docs/]')}, {}, set()),
        ):
            with self.subTest(case=case):
                second = self.push(self.base, files, first, digests=DIGESTS | digests)
                self.assertEqual(expected, second.ran)
                self.assertEqual(dict.fromkeys(EVERY - expected, first.number), second.reused)

    def test_a_pull_request_takes_over_the_default_branch_s_pass_for_equal_inputs(self) -> None:
        main = self.passed_base()
        change = self.push(main.head, {"README.md": "2\n", "ci/check.sh": "2\n"}, previous=None)
        self.assertEqual({"custom"}, change.ran)
        self.assertEqual(dict.fromkeys(EVERY - {"custom"}, main.number), change.reused)

    def test_a_part_without_declared_inputs_takes_over_a_pass_only_for_an_equal_tree(self) -> None:
        for case, configuration, files, unknown in (
            ("no paths", CONFIG.replace("runner-label: windows-2025\n        paths: [shared/]", "runner-label: windows-2025"), {}, "custom"),
            ("a script without paths", CONFIG.replace("            paths: []\n", ""), {}, FIRST),
            ("a custom formatter", CONFIG, {".csharpierrc.json": '{"overrides": [{"files": "*.x", "formatter": "csharp"}]}'}, "dotnet-verify"),
            ("paths that match no file", CONFIG.replace("runner-label: windows-2025\n        paths: [shared/]", "paths: [nothing/]"), {}, None),
        ):
            with self.subTest(case=case):
                base = self.commit({CONFIGURATION: configuration, **files})
                first = self.push(base, EVERY_INPUT)
                same = self.push(base, {}, first)
                self.assertEqual(dict.fromkeys(EVERY, first.number), same.reused)
                other = self.push(base, {"README.md": f"{case}\n"}, first)
                self.assertEqual({unknown} - {None}, other.ran)
                git(self.repository, "checkout", "-q", "-B", "main", self.base)

    def test_each_powershell_script_takes_over_and_stores_its_own_pass(self) -> None:
        first = self.push(self.base, {FIRST: "2\n"})
        self.assertEqual(({FIRST}, 1), (first.ran, len(first.passed)))
        second = self.push(self.base, {SECOND: "2\n"}, first)
        self.assertEqual(({SECOND}, {FIRST: first.number}), (second.ran, second.reused))
        self.assertEqual([SECOND], second.plan["parts"]["powershell-test"]["selected-scripts"])
        self.assertEqual([first.number, second.number], sorted(second.passed.values()))
        failed = self.push(self.base, {SECOND: "3\n"}, second, failing=["powershell-test"])
        self.assertEqual([first.number], list(failed.passed.values()))

    def test_a_python_verification_passes_with_every_job_that_runs_its_projects(self) -> None:
        both = {"python-test", "python-verify"}
        folded = self.push(self.base, {"lib/a.py": "2\n"})
        self.assertEqual("python-test", folded.document["parts"]["python-verify"]["combined-into"])
        self.assertEqual((both, 2), (folded.ran, len(folded.passed)))
        self.assertEqual(dict.fromkeys(both, folded.number), self.push(self.base, {}, folded).reused)
        self.assertEqual({}, self.push(self.base, {"lib/a.py": "3\n"}, failing=["python-test"]).passed)
        project = '          - {python-version: "3.14", working-directory: backend}\n'
        base = self.commit({CONFIGURATION: CONFIG.replace(project, project + '          - {python-version: "3.13", working-directory: backend}\n')})
        for failing, passed in (("python-test", set()), ("python-verify", {"python-test"}), ("", both)):
            with self.subTest(failing=failing):
                first = self.push(base, {"lib/a.py": "2\n"}, failing=[failing])
                self.assertEqual({"python-test", "python-verify"}, {name for name in both if first.plan["parts"][name]["run"]}, "one project is folded, one is not")
                self.assertEqual(passed, set(self.push(base, {}, first).reused))

    def test_a_re_run_takes_over_nothing(self) -> None:
        main = self.passed_base()
        first = self.push(main.head, EVERY_INPUT)
        self.assertEqual((EVERY, {}), (lambda run: (run.ran, run.reused))(self.push(main.head, {}, first, attempt=2)))
        self.assertEqual((EVERY, {}), (lambda run: (run.ran, run.reused))(self.land(main.head, first, main.head, attempt=2)))

    def test_a_part_whose_digest_is_missing_runs_and_leaves_no_pass(self) -> None:
        digests = {name: value for name, value in DIGESTS.items() if name != "tool:luau-compile"}
        first = self.push(self.base, {"mod/modDesc.xml": "2\n"}, digests=digests)
        self.assertEqual({}, first.passed)
        self.assertEqual({"fs25-verify"}, self.push(self.base, {}, first, digests=digests).ran)


class PlanDocumentTests(PartReuseFixture):
    """What the stored plan document says about the parts, for the Measurement and for whoever asks why a part ran."""

    PYTHON_MOVED = DIGESTS | {"language:python": "f" * 64}

    def rows(self, run: Run) -> dict[str, dict]:
        parts = run.document["parts"]
        return {name: part for name, part in parts.items() if name in PARTS and "scripts" not in part} | parts["powershell-test"]["scripts"]

    def causes(self, run: Run) -> dict[str, list[tuple[str, str]]]:
        """The kind and the subject of each cause of the selected checks."""
        return {name: [(cause["kind"], cause.get("file") or cause.get("digest", "")) for cause in row["causes"]] for name, row in self.rows(run).items() if "causes" in row}

    def passed_under_other_digests(self, run: Run) -> dict[str, dict]:
        return {name: row["passed-under-other-digests"] for name, row in self.rows(run).items() if "passed-under-other-digests" in row}

    def test_a_part_names_every_changed_file_and_moved_digest_that_selects_it_with_its_key(self) -> None:
        main = self.passed_base()
        changed = CONFIG.replace("runner-label: windows-2025", "runner-label: ubuntu-24.04")
        change = self.push(main.head, {"lib/a.py": "2\n", "lib/b.py": "1\n", "shared/a.txt": "2\n", CONFIGURATION: changed}, digests=self.PYTHON_MOVED)
        library = [("moved-digest", "language:python"), ("changed-file", "lib/a.py"), ("changed-file", "lib/b.py")]
        self.assertEqual({"custom": [("changed-file", CONFIGURATION), ("changed-file", "shared/a.txt")], "node-test": [("changed-file", "shared/a.txt")],
                          SECOND: [("changed-file", "shared/a.txt")], "python-test": library, "python-verify": library}, self.causes(change))
        rows = self.rows(change)
        self.assertEqual(set(change.passed) - set(main.passed), {row["key"] for row in rows.values() if row["run"] or row.get("combined-into") == "python-test"})
        self.assertEqual({"from": main.head, "to": change.head}, change.document["commits"])
        self.assertIsNone(change.document["lookup"])
        self.assertEqual({"language:python": {"old": DIGESTS["language:python"], "new": "f" * 64}}, change.document["moved-digests"]["digests"])

    def test_a_part_that_only_unknown_inputs_start_names_no_other_cause(self) -> None:
        base = self.commit({CONFIGURATION: CONFIG.replace("runner-label: windows-2025\n        paths: [shared/]", "runner-label: windows-2025"),
                            ".csharpierrc.json": '{"overrides": [{"files": "*.x", "formatter": "csharp"}]}'})
        self.assertEqual({"custom": [("unknown-inputs", "")], "dotnet-verify": [("custom-formatter", ".csharpierrc.json")]},
                         self.causes(self.push(base, {"README.md": "2\n"})))
        self.assertEqual({"custom": [("unknown-inputs", ""), ("changed-file", "ci/check.sh")], "dotnet-verify": [("custom-formatter", ".csharpierrc.json")]},
                         self.causes(self.push(base, {"ci/check.sh": "2\n"})))

    def test_dotnet_verify_names_every_configuration_file_that_makes_its_inputs_unknown(self) -> None:
        base = self.commit({".csharpierrc.json": '{"overrides": [{"files": "*.x", "formatter": "csharp"}]}', "src/.csharpierrc.json": "{invalid"})
        change = self.push(base, {"README.md": "2\n"})
        self.assertEqual([("custom-formatter", ".csharpierrc.json"), ("unreadable-configuration", "src/.csharpierrc.json")], self.causes(change)["dotnet-verify"])
        counted = {reason: count for reason, count in change.plan["fallbacks"].items() if reason.startswith("dotnet-verify")}
        self.assertEqual({"dotnet-verify-custom-formatter": 1}, counted, "the part falls back once")

    def test_a_landing_names_its_lookup_and_the_run_of_each_pass_beside_the_causes(self) -> None:
        first = self.passed_base()
        change = self.push(first.head, {"src/App.cs": "2\n"})
        landing = self.land(first.head, change, first.head)
        self.assertEqual({"case": "identical", "landing-base": first.head, "pull-request": 12, "tested-base": first.head, "tested-run": change.number,
                          "last-passed": {"commit": first.head, "run": 1}}, landing.document["lookup"])
        self.assertEqual({"from": first.head, "to": landing.head}, landing.document["commits"])
        self.assertEqual(dict.fromkeys(("dotnet-test", "dotnet-verify"), [("changed-file", "src/App.cs")]), self.causes(landing))
        self.assertEqual({(False, True, change.number)}, {(row["run"], row["reused"], row["reused-run"]) for row in self.rows(landing).values() if "causes" in row})
        self.assertEqual({"no-last-passed-commit"}, {kind for causes in self.causes(first).values() for kind, _ in causes})

    def test_a_part_names_a_pass_that_only_a_moved_digest_keeps_it_from_taking_over(self) -> None:
        first = self.push(self.base, {"web/index.js": "2\n", "lib/a.py": "2\n"})
        moved = {"run": first.number, "digests": ["language:python"]}
        for case, files, attempt, expected in (
            ("the same inputs", {}, 1, {"python-test": moved, "python-verify": moved}),
            ("a changed input", {"lib/a.py": "3\n"}, 1, {}),
            ("a re-run", {}, 2, {}),
        ):
            with self.subTest(case=case):
                second = self.push(self.base, files, first, digests=self.PYTHON_MOVED, attempt=attempt)
                self.assertEqual(expected, self.passed_under_other_digests(second))

    def test_a_part_that_is_not_selected_names_no_pass_under_other_digests(self) -> None:
        main = self.passed_base()
        change = self.push(main.head, {"web/index.js": "2\n"}, digests=self.PYTHON_MOVED, previous=self.PYTHON_MOVED)
        self.assertEqual({"node-test"}, change.ran)
        self.assertEqual({}, self.passed_under_other_digests(change))

    def test_a_part_names_no_pass_under_other_digests_when_the_changed_files_are_unknown(self) -> None:
        self.passed_base()
        run = self.run_pipeline("--base", "", "--head", "", "--compare", "merge-base", failing=(), digests=self.PYTHON_MOVED, previous=DIGESTS)
        self.assertEqual({"python-test", "python-verify"}, run.ran)
        self.assertEqual({}, self.passed_under_other_digests(run))

    def test_the_hygiene_checks_that_the_run_took_over_name_their_run(self) -> None:
        outcome = self.plan("--base", self.base, "--head", self.base, "--hygiene-taken-over", '{"zizmor": 41}')
        self.assertEqual({"zizmor": 41}, outcome.document["parts"]["repository-hygiene"]["taken-over"])


class LandingReuseTests(PartReuseFixture):
    def test_a_landing_on_a_newer_base_that_passed_runs_a_part_only_when_the_change_and_the_newer_base_can_affect_it(self) -> None:
        first = self.passed_base()
        change = self.push(first.head, {"src/App.cs": "2\n", "shared/a.txt": "2\n"})
        newer = self.land(first.head, {"shared/b.txt": "1\n", "lib/a.py": "2\n"}, first.head)
        self.assertEqual({"custom", "node-test", SECOND, "python-test", "python-verify"}, newer.ran)
        landing = self.land(newer.head, change, newer.head)
        self.assertEqual({"custom", "node-test", SECOND}, landing.ran)
        self.assertEqual(dict.fromkeys(("dotnet-test", "dotnet-verify"), change.number), landing.reused)

    def test_while_the_landing_base_has_not_passed_a_part_that_it_can_affect_runs(self) -> None:
        first = self.passed_base()
        change = self.push(first.head, {"src/App.cs": "2\n", "ci/check.sh": "2\n"})
        newer = self.land(first.head, {"src/App.cs": "2\n"}, first.head, failing=["dotnet-verify"])
        landing = self.land(newer.head, change, first.head)
        self.assertEqual({"dotnet-test", "dotnet-verify"}, landing.ran, "their inputs equal those that the pull request passed")
        self.assertEqual({"custom": change.number}, landing.reused)

    def test_the_landings_after_a_red_one_run_the_part_that_failed_unless_their_pull_request_passed_it(self) -> None:
        first = self.passed_base()
        red = self.land(first.head, {"web/index.js": "2\n"}, first.head, failing=["node-test"])
        self.assertEqual({}, red.passed)
        for case, files, ran, takes_over in (("did not run it", {"README.md": "2\n"}, {"node-test"}, False), ("passed it", {"web/index.js": "3\n"}, set(), True)):
            with self.subTest(pull_request=case):
                change = self.push(red.head, files)
                landing = self.land(red.head, change, first.head)
                self.assertEqual((ran, {"node-test": change.number} if takes_over else {}), (landing.ran, landing.reused), "the landed tree is the tested one")

    def test_a_landing_without_a_last_passed_commit_takes_over_nothing(self) -> None:
        change = self.push(self.base, EVERY_INPUT)
        landing = self.land(self.base, change, None)
        self.assertEqual((EVERY, {}), (landing.ran, landing.reused))

    def test_a_landing_whose_lookup_cannot_be_read_takes_over_nothing(self) -> None:
        first = self.passed_base()
        lookup = self.directory / "unreadable-lookup.json"
        lookup.write_text("{", encoding="utf-8")
        run = self.run_pipeline("--lookup", str(lookup), "--results", str(self.record_of(first.number)), failing=(), digests=DIGESTS, previous=DIGESTS)
        self.assertEqual((EVERY, {}), (run.ran, run.reused))

    def test_a_landing_carries_the_passes_of_the_parts_that_it_does_not_select(self) -> None:
        first = self.passed_base()
        second = self.land(first.head, {"ci/check.sh": "2\n"}, first.head)
        self.assertEqual({"custom"}, second.ran)
        self.assertEqual({first.number: len(EVERY) - 1, second.number: 1}, {run: list(second.passed.values()).count(run) for run in second.passed.values()})
        change = self.push(second.head, {}, previous=None)
        self.assertEqual({**dict.fromkeys(EVERY, first.number), "custom": second.number}, change.reused)

    def test_a_pass_under_a_moved_digest_spares_the_landing_the_part(self) -> None:
        first, moved = self.passed_base(), DIGESTS | {"part:custom": "b" * 64}
        change = self.push(first.head, {"README.md": "2\n"}, digests=moved)
        self.assertEqual({"custom"}, change.ran)
        self.assertEqual((set(), {"custom": change.number}), (lambda run: (run.ran, run.reused))(self.land(first.head, change, first.head, digests=moved)))
        self.assertEqual({"custom"}, self.land(first.head, {"README.md": "3\n"}, first.head, digests=moved | {"part:custom": "c" * 64}).ran)

    def test_a_record_that_cannot_be_read_is_a_counted_fallback_when_a_part_runs(self) -> None:
        first = self.passed_base()
        for files, ran, fallbacks in (({"ci/check.sh": "2\n"}, {"custom"}, {"missing-pr-results": 1}), ({"README.md": "2\n"}, set(), None)):
            with self.subTest(ran=ran):
                change = self.push(first.head, files)
                self.record_of(change.number).unlink()
                landing = self.land(first.head, change, first.head)
                self.assertEqual((ran, fallbacks), (landing.ran, landing.plan.get("fallbacks")))


if __name__ == "__main__":
    unittest.main()
