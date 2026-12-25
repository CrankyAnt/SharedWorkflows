"""The promotion of ``v1`` as the maintenance document and the publication policy state it, against the promotion program
and its workflow."""

from __future__ import annotations

import json
import re
import unittest

from tests.hygiene_v1_promotion_support import REPOSITORY_ROOT, RESOURCES, promote


class ToolDocumentTests(unittest.TestCase):
    def test_the_automatic_move_section_states_the_constants_and_the_job_timeout(self) -> None:
        tool = (REPOSITORY_ROOT / "docs" / "maintaining.md").read_text(encoding="utf-8")
        section = tool.split("#### Automatic v1 move\n", 1)[1].split("\n#### ", 1)[0]
        workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "promote-v1.yml").read_text(encoding="utf-8")
        job_timeout = re.search(r"(?m)^  await:\n    needs: decide\n    if: needs\.decide\.outputs\.follow == 'true'\n    runs-on: ubuntu-slim\n    timeout-minutes: (\d+)$", workflow).group(1)
        figures = {
            r"polls the runs every (\d+) seconds": str(promote.CI_INTERVAL),
            r"Each request times out after (\d+) seconds": str(promote.REQUEST_TIMEOUT),
            r"ends within (\d+) minutes of the start of the wait": str(promote.CI_TIMEOUT // 60),
            r"`timeout-minutes: (\d+)`": job_timeout,
        }
        self.assertEqual(0, promote.CI_TIMEOUT % 60)
        for pattern, value in figures.items():
            with self.subTest(pattern=pattern):
                self.assertEqual([value], re.findall(pattern, section))
        self.assertIn("15-minute limit of `ubuntu-slim` ([GitHub changelog, 2026-01-22](https://github.blog/changelog/2026-01-22-1-vcpu-linux-runner-now-generally-available-in-github-actions/))", section)

    def test_the_publication_policy_and_the_maintenance_procedure_state_the_promotion_rules(self) -> None:
        policy = (REPOSITORY_ROOT / "docs" / "agents" / "publication.md").read_text(encoding="utf-8")
        questions = policy.split("**One-way actions that require a user question:**", 1)[1].split("**Standalone PR merge:**", 1)[0]
        for text in ("every promotion that changes the write class or the template class of the shared surface", "every rollback", "the first creation",
                     "every move that changes a check name", "also replaces the management repository's sync caller", "and starts the sync there",
                     "the answer to the question covers that write and that start",
                     "The automatic move of `promote-v1.yml` is not one", "stay in the read class",
                     "after the commit's CI on `main` passed",
                     "A merged Dependabot pull request moves `v1` only that way",
                     "a pins-only pull request that the updater App opened from `chore/update-ci-pins` and the repository owner merged"):
            with self.subTest(document="publication.md", text=text):
                self.assertIn(text, questions)
        tool = (REPOSITORY_ROOT / "docs" / "maintaining.md").read_text(encoding="utf-8")
        channel = tool.split("### The v1 channel\n", 1)[1].split("\n### ", 1)[0]
        surface = json.loads((RESOURCES / "shared-surface.json").read_text(encoding="utf-8"))
        for heading in ("#### Who moves v1", "#### Promotion classes", "#### Automatic v1 move", "#### Promote v1 by hand", "#### Roll v1 back"):
            with self.subTest(heading=heading):
                self.assertEqual(1, channel.count(f"{heading}\n"))
        classes = channel.split("#### Promotion classes\n", 1)[1].split("\n#### ", 1)[0]
        self.assertEqual(["read", "write", "template"], re.findall(r"(?m)^\| (read|write|template) \|", classes), "one row per class")
        for text in ("a Dependabot pull request that merged itself moves `v1` only when its changes stay in the read class",
                     "states the question for a promotion by hand",
                     "starts `sync.yml` in the management repository with `workflow_dispatch`", "git config --local sharedworkflows.managementRepository <owner>/<name>",
                     "replaces the file with one commit only when the two blobs differ", "promote_v1.py caller",
                     "the move replaces the management repository's caller when it differs from the caller at the target",
                     "the merge commit of a merged pull request that the updater App opened from `chore/update-ci-pins`", "the repository owner's account merged it",
                     "the commit changes only `pins.json`", "No other file of the write class and no other pull request takes this exception"):
            with self.subTest(document="maintaining.md", text=text):
                self.assertIn(text, channel)
        self.assertNotIn("#### The proof", channel)
        self.assertEqual(["pins", "updater_branch", "paths", "classes"], list(surface))

    def test_the_manual_procedures_give_prepare_the_question_and_promote(self) -> None:
        tool = (REPOSITORY_ROOT / "docs" / "maintaining.md").read_text(encoding="utf-8")
        for heading in ["Promote v1 by hand", "Roll v1 back"]:
            with self.subTest(section=heading):
                section = tool.split(f"#### {heading}\n", 1)[1].split("\n### ", 1)[0].split("\n#### ", 1)[0]
                self.assertIn("python3 actions/repository-hygiene/promote_v1.py prepare", section)
                self.assertRegex(section, r"Ask the user the (question as printed|printed question)")
                self.assertIn("printed `promote` command" if heading == "Roll v1 back" else "promote_v1.py promote --old <object> --new <commit>", section)
                self.assertNotIn("git push", section, "the tag push goes through promote")
        for subcommand in ["prepare", "promote", "caller"]:
            self.assertIn(f"python3 promote_v1.py {subcommand} ", promote.__doc__)
            self.assertIn(f"``{subcommand}``", promote.__doc__)
        for text in ("brings the sync caller of the management repository in line with ``v1`` and starts the sync there", "replaces the file\nwith one commit only when the two differ",
                     "nothing that ``gh`` returns about it is printed"):
            self.assertIn(text, promote.__doc__)
        parser = promote.build_parser()
        for tokens in (["prepare"], ["prepare", "--commit", "a" * 40], ["promote", "--old=", "--new", "a" * 40], ["caller"], ["caller", "--remote", "upstream"]):
            parser.parse_args(tokens)


if __name__ == "__main__":
    unittest.main()
