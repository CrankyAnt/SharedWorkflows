"""The register command checks consumer requests against a GitHub API stand-in, switch-over against the running
schema and removed workaround registrations against the pull request's base commit."""

from __future__ import annotations

import unittest

from tests.consumer_checks_fixtures import CONSUMER, SHARED, WORKFLOWS, ConsumerFixture
from tests.pipeline_fixtures import CONFIGURATION, FIXTURE_PARTS, SCHEMAS, git

TEMPORARY = f"{WORKFLOWS}/nightly-report.yml"
PERMANENT = f"{WORKFLOWS}/weekly-monitor.yml"
WORKAROUND = "tests/FaultBuild.csproj"
REGISTER = (f"version: 1\nlocal-workflows:\n  - workflow: {TEMPORARY}\n    request: 12\n    waits-for: python-release\n"
            f"  - workflow: {PERMANENT}\n    declined-request: 15\n")


class WorkaroundTests(ConsumerFixture):
    WAITING = (f"version: 1\nworkarounds:\n  - path: {WORKAROUND}\n"
               "    request: 12\n    waits-for: fixture-test.depth\n")

    def test_a_workaround_waits_for_a_missing_setting_with_an_open_shared_ci_request(self) -> None:
        self.consumer({CONFIGURATION: self.WAITING, WORKAROUND: "<Project />\n"})
        self.api.issue(12, "open", labels=("shared-ci",))
        checked = self.start("register")
        self.assertEqual(0, checked.status, checked.stdout + checked.stderr + checked.summary)
        self.assertIn("Every workaround names an open `shared-ci` request", checked.summary)
        self.assertEqual([f"/repos/{CONSUMER}/issues/12"], [path for path, _ in self.api.requests])

    def test_a_workaround_request_must_be_an_open_issue_with_the_shared_ci_label(self) -> None:
        self.consumer({CONFIGURATION: self.WAITING, WORKAROUND: "<Project />\n"})
        for state, labels, pull_request, reason in (
            (None, (), False, "is no issue of this repository"),
            ("open", ("shared-ci",), True, "is a pull request and no issue"),
            ("closed", ("shared-ci",), False, "is closed"),
            ("open", ("unrelated",), False, "has no `shared-ci` label"),
        ):
            with self.subTest(state=state, labels=labels, pull_request=pull_request):
                if state is not None:
                    self.api.issue(12, state, pull_request=pull_request, labels=labels)
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout + checked.stderr + checked.summary)
                self.assertIn(f"The workaround `{WORKAROUND}` names the request #12, which {reason}", checked.summary)

    def test_a_workaround_must_switch_to_the_available_dotnet_setting(self) -> None:
        self.schemas = SCHEMAS
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-test.depth", "dotnet-test.msbuild-properties"),
                       WORKAROUND: "<Project />\n"})
        self.api.issue(12, "open", labels=("shared-ci",))
        for event, author, status, annotation in (("pull_request", "example-author", 1, "error"),
                                                  ("pull_request", "dependabot[bot]", 0, "notice"),
                                                  ("push", "", 0, "notice")):
            with self.subTest(event=event, author=author):
                checked = self.check("register", event=event, author=author)
                self.assertEqual(status, checked.status, checked.stdout + checked.stderr + checked.summary)
                self.assertIn(f"::{annotation} file={CONFIGURATION}::", checked.stdout)
                self.assertIn(f"The workaround `{WORKAROUND}` waits for the setting `msbuild-properties` of the part `dotnet-test`",
                              checked.summary)
                self.assertIn("remove the workaround file and its entry, and close the request #12", checked.summary)

    def test_removing_only_the_entry_fails_and_removing_the_workaround_with_it_passes(self) -> None:
        self.schemas = SCHEMAS
        adopted = ("version: 1\nparts:\n  dotnet-test:\n    projects:\n"
                   "      - project: tests/MainTests.csproj\n        sdk-version: '10.0.x'\n"
                   "        msbuild-properties: {SceneFaults: 'true'}\n")
        workaround_part = f"parts:\n  dotnet-test:\n    projects:\n      - project: {WORKAROUND}\n        sdk-version: '10.0.x'\n"
        old = self.WAITING.replace("fixture-test.depth", "dotnet-test.msbuild-properties") + workaround_part
        base = self.commit({CONFIGURATION: old, WORKAROUND: "<Project />\n"})
        self.commit({CONFIGURATION: "version: 1\n" + workaround_part})
        self.commit({"README.md": "# Fixture consumer\n"})
        checked = self.start("register", "--base", base)
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr + checked.summary)
        self.assertIn(f"`{WORKAROUND}` is still present", checked.summary)
        self.assertIn("`dotnet-test.msbuild-properties`", checked.summary)

        self.commit({CONFIGURATION: adopted, WORKAROUND: None, "tests/MainTests.csproj": "<Project />\n"})
        checked = self.check("register", "--base", base)
        self.assertEqual(0, checked.status, checked.stdout + checked.stderr + checked.summary)
        self.assertEqual([], self.api.requests)

    def test_a_shallow_checkout_without_the_pull_request_base_fails_the_comparison(self) -> None:
        base = self.commit({CONFIGURATION: self.WAITING, WORKAROUND: "<Project />\n"})
        self.commit({CONFIGURATION: "version: 1\n"})
        shallow = self.directory / "shallow"
        git(self.repository, "clone", "--quiet", "--depth", "1", self.repository.as_uri(), str(shallow))
        self.repository = shallow
        checked = self.check("register", "--base", base)
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr + checked.summary)
        self.assertIn("Could not compare `.github/ci-config.yml` with the pull request's base commit", checked.summary)

    def test_the_workaround_notice_route_checks_only_workarounds(self) -> None:
        configuration = self.WAITING.replace("fixture-test.depth", "fixture-test.level") + REGISTER.removeprefix("version: 1\n")
        self.consumer({CONFIGURATION: configuration, WORKAROUND: "<Project />\n"})
        self.api.issue(12, "open", labels=("shared-ci",))
        checked = self.check("register", "--workarounds-only", event="push", author="")
        self.assertEqual(0, checked.status, checked.stdout + checked.stderr + checked.summary)
        self.assertIn(f"The workaround `{WORKAROUND}` waits for the setting `level`", checked.summary)
        self.assertNotIn(PERMANENT, checked.summary)
        self.assertEqual([f"/repos/{CONSUMER}/issues/12"], [path for path, _ in self.api.requests])


class RegisterCheckTests(ConsumerFixture):
    def setUp(self) -> None:
        super().setUp()
        self.consumer({CONFIGURATION: REGISTER})

    def test_entries_that_name_an_issue_and_a_closed_issue_pass(self) -> None:
        self.api.issue(12, "open")
        self.api.issue(15, "closed")
        checked = self.start("register")
        self.assertEqual(0, checked.status, checked.stdout + checked.stderr)
        self.assertIn("Every entry of the local workflow register names its issue", checked.summary)
        self.assertEqual([f"/repos/{CONSUMER}/issues/12", f"/repos/{CONSUMER}/issues/15"], [path for path, _ in self.api.requests])
        self.assertEqual({"Bearer token-for-the-test"}, {headers["authorization"] for _, headers in self.api.requests})

    def test_a_temporary_entry_whose_issue_does_not_exist_fails(self) -> None:
        self.api.issue(15, "closed")
        checked = self.start("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr)
        self.assertIn(f"::error file={CONFIGURATION}::", checked.stdout)
        self.assertIn(f"The entry of `{TEMPORARY}` names the request #12, which is no issue of this repository", checked.summary)
        self.assertNotIn(PERMANENT, checked.summary)

    def test_a_temporary_entry_that_names_a_closed_issue_passes(self) -> None:
        self.api.issue(12, "closed")
        self.api.issue(15, "closed")
        self.assertEqual(0, self.check("register").status)

    def test_a_temporary_entry_whose_request_was_closed_as_completed_passes(self) -> None:
        self.api.issue(12, "closed", reason="completed")
        self.api.issue(15, "closed", reason="not_planned")
        self.assertEqual(0, self.check("register").status)

    def test_a_temporary_entry_whose_request_was_declined_fails_a_pull_request_with_the_instruction_to_make_it_permanent(self) -> None:
        self.api.issue(12, "closed", reason="not_planned")
        self.api.issue(15, "closed", reason="not_planned")
        checked = self.start("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr)
        self.assertIn(f"::error file={CONFIGURATION}::", checked.stdout)
        self.assertIn(f"The entry of `{TEMPORARY}` names the request #12, which was closed as not planned: the request was declined, so make the entry permanent, "
                      "with `declined-request: 12` in place of `request` and `waits-for`.", checked.summary)
        self.assertNotIn(PERMANENT, checked.summary, "a permanent entry names a declined request")

    def test_a_declined_request_of_a_temporary_entry_is_a_notice_on_a_dependabot_pull_request_and_on_a_push(self) -> None:
        self.api.issue(12, "closed", reason="not_planned")
        self.api.issue(15, "closed")
        for event, author in (("pull_request", "dependabot[bot]"), ("push", "")):
            with self.subTest(event=event):
                checked = self.check("register", event=event, author=author)
                self.assertEqual(0, checked.status, checked.stdout)
                self.assertIn("**Notice.**", checked.summary)
                self.assertIn("which was closed as not planned: the request was declined, so make the entry permanent", checked.summary)
                self.assertIn(f"::notice file={CONFIGURATION}::", checked.stdout)
                self.assertNotIn("::error", checked.stdout)

    def test_an_entry_that_names_a_pull_request_fails(self) -> None:
        self.api.issue(12, "open", pull_request=True)
        self.api.issue(15, "closed")
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn(f"The entry of `{TEMPORARY}` names the request #12, which is a pull request and no issue", checked.summary)

    def test_a_permanent_entry_whose_issue_is_open_or_missing_fails(self) -> None:
        self.api.issue(12, "open")
        self.api.issue(15, "open")
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn(f"The entry of `{PERMANENT}` names the declined request #15, which is still open; a permanent entry names a closed request", checked.summary)
        del self.api.issues[15]
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn(f"The entry of `{PERMANENT}` names the declined request #15, which is no issue of this repository", checked.summary)

    def test_a_temporary_entry_that_names_no_part_fails(self) -> None:
        self.api.issue(12, "open")
        self.consumer({CONFIGURATION: f"version: 1\nlocal-workflows:\n  - workflow: {TEMPORARY}\n    request: 12\n"})
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn(f"`{CONFIGURATION}` cannot be used", checked.summary)
        self.assertIn("local-workflows[0]: is neither a temporary entry (workflow, request, waits-for) nor a permanent entry (workflow, declined-request)", checked.summary)
        self.assertEqual([], self.api.requests)

    def test_an_issue_that_cannot_be_read_fails(self) -> None:
        self.api.status = 403
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn(f"The entry of `{TEMPORARY}` names the request #12, which could not be read: HTTP 403", checked.summary)

    def test_transient_api_errors_are_retried_before_failing(self) -> None:
        self.api.issue(12, "open")
        self.api.issue(15, "closed")
        self.api.statuses = [502, 429]
        checked = self.check("register")
        self.assertEqual(0, checked.status, checked.stdout + checked.stderr)
        self.assertEqual(4, len(self.api.requests), "two retries on #12, then #12 succeeds, then #15")

    def test_repeated_transient_api_errors_fail_after_bounded_retries(self) -> None:
        self.api.issue(15, "closed")
        self.api.statuses = [502, 502, 502]
        checked = self.check("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr)
        self.assertIn("HTTP 502", checked.summary)
        self.assertEqual(4, len(self.api.requests), "three attempts for #12, then one for #15")

    def test_a_dependabot_pull_request_and_a_push_get_a_notice(self) -> None:
        for event, author in (("pull_request", "dependabot[bot]"), ("push", "")):
            with self.subTest(event=event):
                checked = self.check("register", event=event, author=author)
                self.assertEqual(0, checked.status, checked.stdout)
                self.assertIn("**Notice.**", checked.summary)
                self.assertIn("which is no issue of this repository", checked.summary)
                self.assertIn(f"::notice file={CONFIGURATION}::", checked.stdout)
                self.assertNotIn("::error", checked.stdout)

    def test_an_empty_register_asks_github_nothing(self) -> None:
        self.consumer({CONFIGURATION: "version: 1\n"})
        checked = self.check("register")
        self.assertEqual(0, checked.status)
        self.assertIn("The local workflow register is empty", checked.summary)
        self.assertEqual([], self.api.requests)

    def test_the_repository_of_the_shared_parts_passes_without_a_check(self) -> None:
        checked = self.check("register", repository=SHARED)
        self.assertEqual(0, checked.status)
        self.assertIn("This repository holds the shared parts", checked.summary)
        self.assertEqual([], self.api.requests)


class SwitchOverTests(ConsumerFixture):
    """A temporary entry waits for a part; once the schema of the pipeline's own revision holds that part, the entry is
    a finding. The fixture schema holds the parts ``fixture-build``, ``fixture-test`` and ``fixture-floor``."""

    WAITING = f"version: 1\nlocal-workflows:\n  - workflow: {TEMPORARY}\n    request: 12\n    waits-for: fixture-build\n"
    INSTRUCTION = (f"The entry of `{TEMPORARY}` waits for the part `fixture-build`, which exists now: switch the part on under `parts` in "
                   f"`{CONFIGURATION}`, remove the workflow and its entry, and close the request #12.")

    def setUp(self) -> None:
        super().setUp()
        self.consumer({CONFIGURATION: self.WAITING})
        self.api.issue(12, "open")

    def test_a_pull_request_fails_with_the_instruction_to_switch_remove_the_workflow_and_close_the_request(self) -> None:
        checked = self.start("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr)
        self.assertIn(self.INSTRUCTION, checked.summary)
        self.assertIn(f"::error file={CONFIGURATION}::", checked.stdout)
        self.assertIn(f"The catalogue describes the part: https://github.com/{SHARED}/blob/v1/catalogue.json", checked.summary)

    def test_a_dependabot_pull_request_gets_a_notice_and_passes(self) -> None:
        checked = self.check("register", author="dependabot[bot]")
        self.assertEqual(0, checked.status, checked.stdout)
        self.assertIn("**Notice.** This pull request is Dependabot's, so these findings do not fail it", checked.summary)
        self.assertIn(self.INSTRUCTION, checked.summary)
        self.assertIn(f"::notice file={CONFIGURATION}::", checked.stdout)
        self.assertNotIn("::error", checked.stdout)

    def test_a_push_gets_a_notice_and_passes(self) -> None:
        checked = self.check("register", event="push", author="")
        self.assertEqual(0, checked.status, checked.stdout)
        self.assertIn(self.INSTRUCTION, checked.summary)
        self.assertNotIn("::error", checked.stdout)

    def test_a_part_that_always_runs_exists_too(self) -> None:
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", "fixture-floor")})
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn("waits for the part `fixture-floor`, which exists now", checked.summary)

    def test_an_entry_whose_part_does_not_exist_yet_passes(self) -> None:
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", "fixture-release")})
        checked = self.check("register")
        self.assertEqual(0, checked.status, checked.stdout)
        self.assertNotIn("exists now", checked.summary)

    def test_a_permanent_entry_waits_for_no_part(self) -> None:
        self.consumer({CONFIGURATION: f"version: 1\nlocal-workflows:\n  - workflow: {PERMANENT}\n    declined-request: 15\n"})
        self.api.issue(15, "closed")
        self.assertEqual(0, self.check("register").status)

    def test_an_entry_that_waits_for_a_setting_fails_once_the_part_knows_that_setting(self) -> None:
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", "fixture-test.level")})
        checked = self.start("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr)
        self.assertIn(f"The entry of `{TEMPORARY}` waits for the setting `level` of the part `fixture-test`, which exists now: state it under "
                      f"`parts.fixture-test` in `{CONFIGURATION}`, remove the workflow and its entry, and close the request #12.", checked.summary)
        self.assertIn(f"The catalogue describes the part: https://github.com/{SHARED}/blob/v1/catalogue.json", checked.summary)

    def test_an_entry_or_a_free_job_that_waits_for_an_exclusion_of_repository_hygiene_fails_in_the_real_schema(self) -> None:
        self.schemas = SCHEMAS
        for setting in ("coverage-exclude", "link-exclude"):
            with self.subTest(entry=setting):
                self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", f"repository-hygiene.{setting}")})
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout)
                self.assertIn(f"The entry of `{TEMPORARY}` waits for the setting `{setting}` of the part `repository-hygiene`, which exists now: state it under "
                              f"`parts.repository-hygiene` in `{CONFIGURATION}`, remove the workflow and its entry, and close the request #12.", checked.summary)
            with self.subTest(free_job=setting):
                self.consumer({CONFIGURATION: f"version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    request: 12\n    waits-for: repository-hygiene.{setting}\n"})
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout)
                self.assertIn(f"the setting `{setting}` of the part `repository-hygiene`, which exists now", checked.summary)
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", "repository-hygiene.zizmor-persona")})
        self.assertEqual(0, self.check("register").status, "a setting that the part lacks keeps the entry")

    def test_an_entry_or_a_free_job_that_waits_for_the_runner_of_the_free_job_fails_in_the_real_schema(self) -> None:
        self.schemas = SCHEMAS
        for kind, text in (("entry", self.WAITING.replace("fixture-build", "custom.runner-label")),
                           ("free job", "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    request: 12\n    waits-for: custom.runner-label\n")):
            with self.subTest(kind=kind):
                self.consumer({CONFIGURATION: text})
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout)
                self.assertIn("waits for the setting `runner-label` of the part `custom`, which exists now", checked.summary)

    def test_a_temporary_workflow_or_free_job_waiting_for_powershell_test_must_switch_over(self) -> None:
        self.schemas = SCHEMAS
        for owner, configuration, removal in (
            (f"The entry of `{TEMPORARY}`", self.WAITING.replace("fixture-build", "powershell-test"),
             "remove the workflow and its entry"),
            ("The free job, `parts.custom`,", "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n"
             "    request: 12\n    waits-for: powershell-test\n", "remove the work from the free job"),
        ):
            with self.subTest(owner=owner):
                self.consumer({CONFIGURATION: configuration})
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout + checked.stderr)
                self.assertIn(f"{owner} waits for the part `powershell-test`, which exists now", checked.summary)
                self.assertIn(f"switch the part on under `parts` in `{CONFIGURATION}`", checked.summary)
                self.assertIn(removal, checked.summary)
                self.assertIn("close the request #12", checked.summary)
                self.assertIn(f"https://github.com/{SHARED}/blob/v1/catalogue.json", checked.summary)

    def test_the_free_job_waiting_for_fs25_verify_must_switch_over(self) -> None:
        self.schemas = SCHEMAS
        configuration = (
            "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n"
            "    request: 12\n    waits-for: fs25-verify\n"
        )
        self.consumer({CONFIGURATION: configuration.replace("fs25-verify", "unknown-part")})
        self.assertEqual(0, self.check("register").status)
        self.consumer({CONFIGURATION: configuration})
        checked = self.check("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr)

    def test_an_entry_or_a_free_job_switches_over_to_the_dotnet_test_item_settings_in_the_real_schema(self) -> None:
        self.schemas = SCHEMAS
        for setting in ("console-runner", "configuration", "msbuild-properties"):
            target = f"dotnet-test.{setting}"
            for kind, text in (("entry", self.WAITING.replace("fixture-build", target)),
                               ("free job", f"version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    request: 12\n    waits-for: {target}\n")):
                with self.subTest(setting=setting, kind=kind):
                    self.consumer({CONFIGURATION: text})
                    checked = self.check("register")
                    self.assertEqual(1, checked.status, checked.stdout)
                    self.assertIn(f"waits for the setting `{setting}` of the part `dotnet-test`, which exists now", checked.summary)
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", "dotnet-test.framework")})
        self.assertEqual(0, self.check("register").status, "a setting that the part lacks keeps the entry")

    def test_an_entry_or_a_free_job_switches_over_to_a_dotnet_part_in_the_real_schema(self) -> None:
        self.schemas = SCHEMAS
        for part, kind, text in (case for part in ("dotnet-build", "dotnet-verify") for case in (
                (part, "entry", self.WAITING.replace("fixture-build", part)),
                (part, "free job", f"version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    request: 12\n    waits-for: {part}\n"))):
            with self.subTest(part=part, kind=kind):
                self.consumer({CONFIGURATION: text})
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout)
                self.assertIn(f"waits for the part `{part}`, which exists now", checked.summary)

    def test_an_entry_or_a_free_job_that_waits_for_release_kinds_fails_in_the_real_schema(self) -> None:
        self.schemas = SCHEMAS
        waits_for = "github-release.release-kinds"
        for subject, text, removal in (
            (f"The entry of `{TEMPORARY}`", self.WAITING.replace("fixture-build", waits_for),
             "remove the workflow and its entry"),
            ("The free job, `parts.custom`,",
             f"version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    request: 12\n    waits-for: {waits_for}\n",
             "remove the work from the free job with `request` and `waits-for` of `parts.custom`"),
        ):
            with self.subTest(subject=subject):
                self.consumer({CONFIGURATION: text})
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout)
                self.assertIn(f"{subject} waits for the setting `release-kinds` of the part `github-release`, which exists now: "
                              f"state it under `parts.github-release` in `{CONFIGURATION}`, {removal}, and close the request #12.",
                              checked.summary)
                self.assertIn(f"The catalogue describes the part: https://github.com/{SHARED}/blob/v1/catalogue.json", checked.summary)

    def test_an_entry_that_waits_for_a_setting_passes_while_the_part_lacks_it(self) -> None:
        for waits_for in ("fixture-test.depth", "fixture-build.level", "fixture-floor.level", "fixture-release.level"):
            with self.subTest(waits_for=waits_for):
                self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", waits_for)})
                checked = self.check("register")
                self.assertEqual(0, checked.status, checked.stdout)
                self.assertNotIn("exists now", checked.summary)

    def test_a_setting_of_an_item_of_a_list_counts_as_a_setting_of_the_part(self) -> None:
        nested = {"fixture-matrix": {"description": "An invented part with a list of projects.",
                                     "configuration": {"type": "object", "additionalProperties": False, "properties": {
                                         "projects": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                                                 "properties": {"runner-label": {"type": "string"}}}}}}}}
        self.schemas = self.schema_folder("nested", versions=(1,), parts=nested)
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", "fixture-matrix.runner-label")})
        checked = self.check("register")
        self.assertEqual(1, checked.status, checked.stdout)
        self.assertIn("waits for the setting `runner-label` of the part `fixture-matrix`, which exists now", checked.summary)

    def test_a_dependabot_pull_request_gets_a_notice_for_a_setting_too(self) -> None:
        self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", "fixture-test.level")})
        checked = self.check("register", author="dependabot[bot]")
        self.assertEqual(0, checked.status, checked.stdout)
        self.assertIn("waits for the setting `level`", checked.summary)
        self.assertNotIn("::error", checked.stdout)

    def test_waits_for_names_a_part_or_a_part_and_one_setting_and_nothing_else(self) -> None:
        for waits_for in ("fixture-test.", ".level", "fixture-test.level.more", "fixture-test.Level", "fixture test"):
            with self.subTest(waits_for=waits_for):
                self.consumer({CONFIGURATION: self.WAITING.replace("fixture-build", f'"{waits_for}"')})
                checked = self.check("register")
                self.assertEqual(1, checked.status)
                self.assertIn(f"`{CONFIGURATION}` cannot be used", checked.summary)

    def test_the_entry_is_named_once_when_its_request_is_no_issue_either(self) -> None:
        del self.api.issues[12]
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn(self.INSTRUCTION, checked.summary)
        self.assertIn("names the request #12, which is no issue of this repository", checked.summary)


class FreeJobRequestTests(ConsumerFixture):
    """The free job may name the request for the part that takes over its work, and what it waits for, as a temporary
    entry does. The fixture schema holds the invented parts and a free job with the two settings as the real fragment
    states them, by the definitions of the base; ``tests/test_pipeline_custom.py`` holds the real fragment."""

    FREE_JOB = {"description": "The free job with the settings of a request.",
                "configuration": {"type": "object", "additionalProperties": False, "required": ["script"],
                                  "properties": {"script": {"$ref": "#/$defs/script"}, "request": {"$ref": "#/$defs/request"},
                                                 "waits-for": {"$ref": "#/$defs/waits-for"}}}}

    def setUp(self) -> None:
        super().setUp()
        self.schemas = self.schema_folder("with-the-free-job", versions=(1,), parts={**FIXTURE_PARTS, "custom": self.FREE_JOB})
        self.api.issue(12, "open")

    def free_job(self, settings: str, register: str = "") -> None:
        self.consumer({CONFIGURATION: f"version: 1\nparts:\n  custom:\n    script: ci/check.sh\n{settings}{register}"})

    def test_a_free_job_without_a_request_and_an_empty_register_ask_github_nothing(self) -> None:
        self.free_job("")
        checked = self.check("register")
        self.assertEqual(0, checked.status, checked.stdout)
        self.assertIn("The local workflow register is empty.", checked.summary)
        self.assertEqual([], self.api.requests)

    def test_a_free_job_that_waits_for_a_part_that_does_not_exist_yet_passes_once_its_request_is_an_issue(self) -> None:
        self.free_job("    request: 12\n    waits-for: fixture-release\n")
        checked = self.start("register")
        self.assertEqual(0, checked.status, checked.stdout + checked.stderr)
        self.assertIn("The local workflow register is empty. The free job names its request, and what it waits for does not exist yet.", checked.summary)
        self.assertEqual([f"/repos/{CONSUMER}/issues/12"], [path for path, _ in self.api.requests])

    def test_a_free_job_whose_part_exists_fails_a_pull_request_with_the_instruction_to_switch(self) -> None:
        self.free_job("    request: 12\n    waits-for: fixture-build\n")
        checked = self.start("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr)
        self.assertIn(f"The free job, `parts.custom`, waits for the part `fixture-build`, which exists now: switch the part on under `parts` in `{CONFIGURATION}`, "
                      "remove the work from the free job with `request` and `waits-for` of `parts.custom`, and close the request #12.", checked.summary)
        self.assertIn(f"::error file={CONFIGURATION}::", checked.stdout)
        self.assertIn(f"The catalogue describes the part: https://github.com/{SHARED}/blob/v1/catalogue.json", checked.summary)

    def test_a_free_job_that_waits_for_a_setting_fails_once_the_part_knows_it_and_passes_until_then(self) -> None:
        self.free_job("    request: 12\n    waits-for: fixture-test.level\n")
        checked = self.check("register")
        self.assertEqual(1, checked.status, checked.stdout)
        self.assertIn("The free job, `parts.custom`, waits for the setting `level` of the part `fixture-test`, which exists now: state it under `parts.fixture-test`", checked.summary)
        self.free_job("    request: 12\n    waits-for: fixture-test.depth\n")
        self.assertEqual(0, self.check("register").status)

    def test_the_switch_over_of_the_free_job_is_a_notice_on_a_dependabot_pull_request_and_on_a_push(self) -> None:
        self.free_job("    request: 12\n    waits-for: fixture-build\n")
        for event, author in (("pull_request", "dependabot[bot]"), ("push", "")):
            with self.subTest(event=event):
                checked = self.check("register", event=event, author=author)
                self.assertEqual(0, checked.status, checked.stdout)
                self.assertIn("**Notice.**", checked.summary)
                self.assertIn("The free job, `parts.custom`, waits for the part `fixture-build`, which exists now", checked.summary)
                self.assertNotIn("::error", checked.stdout)

    def test_the_request_of_the_free_job_is_an_issue_of_the_repository(self) -> None:
        self.free_job("    request: 13\n    waits-for: fixture-release\n")
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn("The free job, `parts.custom`, names the request #13, which is no issue of this repository.", checked.summary)
        self.api.issue(13, "open", pull_request=True)
        self.assertIn("names the request #13, which is a pull request and no issue.", self.check("register").summary)

    def test_a_declined_request_leaves_the_free_job_without_the_two_settings(self) -> None:
        self.api.issue(12, "closed", reason="not_planned")
        self.free_job("    request: 12\n    waits-for: fixture-release\n")
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn("The free job, `parts.custom`, names the request #12, which was closed as not planned: the request was declined, so remove `request` and "
                      "`waits-for` from `parts.custom`; the work stays in the free job.", checked.summary)

    def test_one_of_the_two_settings_without_the_other_is_a_finding(self) -> None:
        for settings, stated, missing in (("    request: 12\n", "request", "waits-for"), ("    waits-for: fixture-build\n", "waits-for", "request")):
            with self.subTest(stated=stated):
                self.free_job(settings)
                checked = self.check("register")
                self.assertEqual(1, checked.status, checked.stdout)
                self.assertIn(f"The free job, `parts.custom`, states `{stated}` without `{missing}`: a request for shared CI names both, or neither.", checked.summary)
                self.assertEqual([], self.api.requests)
                self.assertNotIn("exists now", checked.summary)

    def test_the_free_job_and_the_entries_of_the_register_are_checked_together(self) -> None:
        self.api.issue(14, "open")
        self.free_job("    request: 12\n    waits-for: fixture-release\n", f"local-workflows:\n  - workflow: {TEMPORARY}\n    request: 14\n    waits-for: fixture-build\n")
        checked = self.check("register")
        self.assertEqual(1, checked.status)
        self.assertIn(f"The entry of `{TEMPORARY}` waits for the part `fixture-build`, which exists now", checked.summary)
        self.assertNotIn("The free job", checked.summary)
        self.free_job("    request: 12\n    waits-for: fixture-release\n", f"local-workflows:\n  - workflow: {TEMPORARY}\n    request: 14\n    waits-for: fixture-release\n")
        checked = self.check("register")
        self.assertEqual(0, checked.status)
        self.assertIn("Every entry of the local workflow register names its issue, and no part that an entry waits for exists yet. "
                      "The free job names its request, and what it waits for does not exist yet.", checked.summary)
        self.assertEqual([f"/repos/{CONSUMER}/issues/14", f"/repos/{CONSUMER}/issues/12"], [path for path, _ in self.api.requests][-2:], "the entries, then the free job")

    def test_the_two_settings_take_the_form_of_a_temporary_entry(self) -> None:
        for settings, reason in (("    request: 0\n    waits-for: fixture-build\n", "parts.custom.request"), ("    request: 12\n    waits-for: Fixture Build\n", "parts.custom.waits-for")):
            with self.subTest(reason=reason):
                self.free_job(settings)
                checked = self.check("register")
                self.assertEqual(1, checked.status)
                self.assertIn(f"`{CONFIGURATION}` cannot be used", checked.summary)
                self.assertIn(reason, checked.summary)

    def test_switch_over_recognises_nexus_release_in_the_real_schema(self) -> None:
        self.schemas = SCHEMAS
        self.api.issue(257, "open")
        self.consumer({
            CONFIGURATION: (
                "version: 1\n"
                "local-workflows:\n"
                f"  - workflow: {TEMPORARY}\n"
                "    request: 257\n"
                "    waits-for: nexus-release\n"
            ),
        })
        checked = self.check("register")
        self.assertEqual(1, checked.status, checked.stdout + checked.stderr + checked.summary)
        self.assertIn("waits for the part `nexus-release`, which exists now", checked.summary)
        self.assertIn("close the request #257", checked.summary)


if __name__ == "__main__":
    unittest.main()
