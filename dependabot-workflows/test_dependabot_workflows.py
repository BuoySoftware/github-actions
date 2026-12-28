"""Run the scripts of the Dependabot reusable workflows against a fake gh.

The scripts are read out of the workflow files, so these tests check the text
a caller runs. The fake gh answers from a table of canned outputs keyed by the
start of its command line, and logs every call.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import typing
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

TWO_ARMED = "7\tdependabot/x\taaa\tmain\ttrue\n8\tdependabot/y\tbbb\tmain\ttrue"
APPROVED_AT_HEAD = {
    "api repos/o/r/pulls/7/reviews": "aaa",
    "api repos/o/r/pulls/8/reviews": "bbb",
}
RUN_LIST = "run list --workflow ci.yml --event workflow_dispatch --commit"

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
line = " ".join(args).replace("\\n", " ")
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(line + "\\n")
with open(os.environ["FAKE_GH_TABLE"]) as table:
    answers = json.load(table)
for prefix, answer in answers.items():
    if line.startswith(prefix):
        if isinstance(answer, list):
            # A list answers successive calls in order, repeating the last.
            count_path = os.environ["FAKE_GH_LOG"] + "." + str(abs(hash(prefix)))
            seen = int(open(count_path).read()) if os.path.exists(count_path) else 0
            open(count_path, "w").write(str(seen + 1))
            answer = answer[min(seen, len(answer) - 1)]
        if answer == "FAIL":
            sys.exit(1)
        if answer:
            print(answer)
        sys.exit(0)
sys.exit(0)
"""


def run_script(workflow: str, step: str) -> str:
    """Return the `run: |` block of the named step, without a YAML parser."""
    lines = (WORKFLOWS / workflow).read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {step}")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip()) + 2
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    return "\n".join(body)


def run_with_fake_gh(
    script: str, env: dict[str, str], answers: dict
) -> tuple[int, str, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        gh = Path(tmp) / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        (Path(tmp) / "sleep").write_text("#!/bin/sh\n", encoding="utf-8")
        (Path(tmp) / "sleep").chmod(0o755)
        table = Path(tmp) / "table.json"
        table.write_text(json.dumps(answers), encoding="utf-8")
        log = Path(tmp) / "calls.log"
        log.touch()
        result = subprocess.run(
            ["bash", "-c", script],
            env={
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "PYTHONHASHSEED": "0",
                "FAKE_GH_TABLE": str(table),
                "FAKE_GH_LOG": str(log),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        calls = log.read_text(encoding="utf-8").splitlines()
        return result.returncode, result.stdout + result.stderr, calls


class AutoMergeTest(unittest.TestCase):
    script = run_script("dependabot-auto-merge.yml", "Enable auto-merge")

    def decide(self, **overrides: str) -> list[str]:
        env = {
            "PR_URL": "https://example.test/pull/1",
            "UPDATE_TYPE": "version-update:semver-minor",
            "ECOSYSTEM": "github_actions",
            "DEPENDENCY_NAMES": "actions/checkout",
            "ALLOWED_TYPES": "version-update:semver-patch,version-update:semver-minor",
            "MAJOR_ECOSYSTEMS": "",
            "HOLD_DEPENDENCIES": "",
            "MERGE_METHOD": "squash",
            **overrides,
        }
        code, output, calls = run_with_fake_gh(self.script, env, {})
        self.assertEqual(code, 0, output)
        return calls

    def assert_armed(self, calls: list[str]) -> None:
        self.assertEqual(
            calls, ["pr merge --auto --squash https://example.test/pull/1"]
        )

    def test_minor_is_armed_by_default(self) -> None:
        self.assert_armed(self.decide())

    def test_major_is_left_off_by_default(self) -> None:
        self.assertEqual(self.decide(UPDATE_TYPE="version-update:semver-major"), [])

    def test_major_is_armed_for_a_listed_ecosystem(self) -> None:
        calls = self.decide(
            UPDATE_TYPE="version-update:semver-major",
            MAJOR_ECOSYSTEMS="npm_and_yarn,github_actions",
        )
        self.assert_armed(calls)

    def test_major_in_another_ecosystem_is_left_off(self) -> None:
        calls = self.decide(
            UPDATE_TYPE="version-update:semver-major",
            ECOSYSTEM="uv",
            MAJOR_ECOSYSTEMS="github_actions",
        )
        self.assertEqual(calls, [])

    def test_major_with_no_ecosystem_reported_is_left_off(self) -> None:
        calls = self.decide(
            UPDATE_TYPE="version-update:semver-major",
            ECOSYSTEM="",
            MAJOR_ECOSYSTEMS="github_actions",
        )
        self.assertEqual(calls, [])

    def test_missing_update_type_is_left_off(self) -> None:
        self.assertEqual(
            self.decide(UPDATE_TYPE="", MAJOR_ECOSYSTEMS="github_actions"), []
        )

    def test_held_dependency_is_commented_once_and_never_armed(self) -> None:
        calls = self.decide(
            DEPENDENCY_NAMES="actions/checkout,docker/metadata-action",
            HOLD_DEPENDENCIES="foo/bar,docker/*",
        )
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("pr view "))
        self.assertTrue(calls[1].startswith("pr comment "))
        self.assertIn("docker/metadata-action", calls[1])

    def test_held_dependency_with_a_comment_already_is_not_commented_again(
        self,
    ) -> None:
        env = {
            "PR_URL": "u",
            "UPDATE_TYPE": "version-update:semver-patch",
            "ECOSYSTEM": "github_actions",
            "DEPENDENCY_NAMES": "actions/github-script",
            "ALLOWED_TYPES": "version-update:semver-patch",
            "MAJOR_ECOSYSTEMS": "github_actions",
            "HOLD_DEPENDENCIES": "actions/github-script",
            "MERGE_METHOD": "squash",
        }
        answers = {"pr view": "<!-- dependabot-auto-merge: held -->\nAuto-merge is off"}
        code, output, calls = run_with_fake_gh(self.script, env, answers)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 1, calls)

    def test_a_name_that_only_contains_a_held_name_is_not_held(self) -> None:
        calls = self.decide(
            DEPENDENCY_NAMES="actions/github-script-extra",
            HOLD_DEPENDENCIES="actions/github-script",
        )
        self.assert_armed(calls)


class FullCiTest(unittest.TestCase):
    script = run_script(
        "dependabot-full-ci.yml",
        "Dispatch the workflow on approved Dependabot branches",
    )
    env: typing.ClassVar = {"GH_REPO": "o/r", "WORKFLOW": "ci.yml"}

    def run_pass(
        self, answers: dict, update_behind: str = "false"
    ) -> tuple[str, list[str]]:
        answers = {
            **answers,
            **{k: v for k, v in APPROVED_AT_HEAD.items() if k not in answers},
        }
        code, output, calls = run_with_fake_gh(
            self.script, {**self.env, "UPDATE_BEHIND": update_behind}, answers
        )
        self.assertEqual(code, 0, output)
        return output, calls

    def test_nothing_approved_does_nothing(self) -> None:
        output, calls = self.run_pass({"pr list": ""})
        self.assertIn("No approved Dependabot PR", output)
        self.assertEqual(len(calls), 1)

    def test_approved_pr_without_a_run_is_dispatched(self) -> None:
        _, calls = self.run_pass(
            {"pr list": "7\tdependabot/x\taaa\tmain\ttrue", "run list": ""}
        )
        self.assertEqual(calls[-1], "workflow run ci.yml --ref dependabot/x")

    def test_commit_with_a_dispatched_run_is_not_dispatched_again(self) -> None:
        for run in ("in_progress ", "completed failure", "completed success"):
            _, calls = self.run_pass(
                {"pr list": "7\tdependabot/x\taaa\tmain\ttrue", "run list": run}
            )
            self.assertFalse([c for c in calls if c.startswith("workflow run")], run)

    def test_behind_pr_is_left_alone_unless_update_behind(self) -> None:
        answers = {
            "pr list": "7\tdependabot/x\taaa\tmain\ttrue",
            "api repos/o/r/compare": "2",
            "run list": "",
        }
        _, calls = self.run_pass(answers)
        self.assertFalse([c for c in calls if "update-branch" in c])
        self.assertEqual(calls[-1], "workflow run ci.yml --ref dependabot/x")

    def test_one_behind_pr_is_updated_then_dispatched_and_the_next_waits(self) -> None:
        answers = {
            "pr list": TWO_ARMED,
            "api repos/o/r/compare": "1",
            "api -X PUT repos/o/r/pulls/7/update-branch": "",
            "pr view 7": "ccc",
            "run list": "",
        }
        output, calls = self.run_pass(answers, update_behind="true")
        self.assertEqual(len([c for c in calls if "update-branch" in c]), 1)
        self.assertEqual(
            [c for c in calls if c.startswith("workflow run")],
            ["workflow run ci.yml --ref dependabot/x"],
        )
        self.assertIn("#8 is behind main and waits for #7", output)

    def test_up_to_date_armed_pr_holds_back_updates(self) -> None:
        answers = {
            "pr list": TWO_ARMED,
            "api repos/o/r/compare/main...aaa": "1",
            "api repos/o/r/compare/main...bbb": "0",
            "run list": "in_progress ",
        }
        output, calls = self.run_pass(answers, update_behind="true")
        self.assertFalse([c for c in calls if "update-branch" in c])
        self.assertIn("#7 is behind main and waits for #8", output)

    def test_up_to_date_pr_with_a_failed_run_does_not_hold_back_updates(self) -> None:
        answers = {
            "pr list": TWO_ARMED,
            "api repos/o/r/compare/main...aaa": "1",
            "api repos/o/r/compare/main...bbb": "0",
            "api -X PUT repos/o/r/pulls/7/update-branch": "",
            "pr view 7": "ccc",
            f"{RUN_LIST} bbb": "completed failure",
            "run list": "",
        }
        _, calls = self.run_pass(answers, update_behind="true")
        self.assertEqual(len([c for c in calls if "update-branch" in c]), 1)

    def test_unarmed_pr_is_dispatched_but_never_updated(self) -> None:
        answers = {
            "pr list": "7\tdependabot/x\taaa\tmain\tfalse",
            "api repos/o/r/compare": "3",
            "run list": "",
        }
        _, calls = self.run_pass(answers, update_behind="true")
        self.assertFalse([c for c in calls if "update-branch" in c])
        self.assertEqual(calls[-1], "workflow run ci.yml --ref dependabot/x")

    def test_approval_at_an_earlier_commit_is_not_dispatched(self) -> None:
        answers = {
            "pr list": "7\tdependabot/x\taaa\tmain\ttrue",
            "api repos/o/r/pulls/7/reviews": "old",
            "api repos/o/r/commits/aaa": "p1",
            "run list": "",
        }
        output, calls = self.run_pass(answers, update_behind="true")
        self.assertFalse([c for c in calls if c.startswith("workflow run")])
        self.assertFalse([c for c in calls if "update-branch" in c])
        self.assertIn("needs a new approval", output)

    def test_merge_of_the_base_into_the_approved_commit_is_dispatched(self) -> None:
        answers = {
            "pr list": "7\tdependabot/x\tmmm\tmain\ttrue",
            "api repos/o/r/pulls/7/reviews": "aaa",
            "api repos/o/r/commits/mmm": "aaa\nbase1",
            "api repos/o/r/compare/main...base1": "0",
            "run list": "",
        }
        _, calls = self.run_pass(answers)
        self.assertEqual(calls[-1], "workflow run ci.yml --ref dependabot/x")

    def test_merge_that_brings_in_other_commits_is_not_dispatched(self) -> None:
        for parents, ahead in (("aaa\nevil", "1"), ("evil\naaa", "0")):
            answers = {
                "pr list": "7\tdependabot/x\tmmm\tmain\ttrue",
                "api repos/o/r/pulls/7/reviews": "aaa",
                "api repos/o/r/commits/mmm": parents,
                "api repos/o/r/compare/main...": ahead,
                "run list": "",
            }
            _, calls = self.run_pass(answers)
            self.assertFalse([c for c in calls if c.startswith("workflow run")])

    def test_failed_update_asks_dependabot_to_rebase_once(self) -> None:
        answers = {
            "pr list": "7\tdependabot/x\taaa\tmain\ttrue",
            "api repos/o/r/compare": "1",
            "api -X PUT": "FAIL",
            "pr view 7": "0",
            "run list": "",
        }
        _, calls = self.run_pass(answers, update_behind="true")
        self.assertEqual(calls[-1], "pr comment 7 --body @dependabot rebase")
        answers["pr view 7"] = "1"
        _, calls = self.run_pass(answers, update_behind="true")
        self.assertFalse([c for c in calls if c.startswith("pr comment")])


if __name__ == "__main__":
    sys.exit(unittest.main())
