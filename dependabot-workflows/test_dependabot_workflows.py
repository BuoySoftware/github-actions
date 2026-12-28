"""Run the scripts of the Dependabot reusable workflows against a fake gh.

The scripts are read out of the workflow files, so these tests check the text
a caller runs. The fake gh answers from a table of canned outputs keyed by the
start of its command line, and logs every call.
"""

import json
import os
import stat
import subprocess
import tempfile
import typing
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

TWO_ARMED = [(7, "dependabot/x", "aaa"), (8, "dependabot/y", "bbb")]
DEPENDABOT = {"login": "dependabot[bot]"}
WEB_FLOW = {"login": "web-flow"}

# Answers are the JSON GitHub would give, so each --jq filter in a script is
# run by jq as gh would run it.
FAKE_GH = """#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
line = " ".join(args).replace("\\n", " ")
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(line + "\\n")
with open(os.environ["FAKE_GH_TABLE"]) as table:
    answers = json.load(table)
for prefix, answer in answers.items():
    if line.startswith(prefix):
        if answer == "FAIL":
            sys.exit(1)
        if "--jq" in args:
            program = args[args.index("--jq") + 1]
            sys.exit(subprocess.run(
                ["jq", "-r", "-c", program], input=json.dumps(answer), text=True
            ).returncode)
        sys.exit(0)
if "--jq" in args:
    sys.stderr.write("no answer for: " + line + "\\n")
    sys.exit(1)
sys.exit(0)
"""


def pr_list(*prs: tuple[int, str, str], armed: bool = True) -> list[dict]:
    return [
        {
            "number": number,
            "headRefName": branch,
            "headRefOid": sha,
            "baseRefName": "main",
            "reviewDecision": "APPROVED",
            "isDraft": False,
            "autoMergeRequest": {"mergeMethod": "SQUASH"} if armed else None,
        }
        for number, branch, sha in prs
    ]


def review(sha: str, state: str = "APPROVED") -> dict:
    """The writers-only latest reviews of a PR, as GraphQL returns them."""
    nodes = [{"state": state, "commit": {"oid": sha}}]
    reviews = {"latestOpinionatedReviews": {"nodes": nodes}}
    return {"data": {"repository": {"pullRequest": reviews}}}


def commit(
    sha: str,
    author: dict = DEPENDABOT,
    committer: dict = WEB_FLOW,
    verified: bool = True,
    parents: tuple[str, ...] = ("p0",),
) -> dict:
    return {
        "sha": sha,
        "author": author,
        "committer": committer,
        "commit": {"verification": {"verified": verified}},
        "parents": [{"sha": parent} for parent in parents],
    }


def comparison(*commits: dict, behind: int = 0, ahead: int | None = None) -> dict:
    commits = commits or (commit("c"),)
    return {
        "behind_by": behind,
        "ahead_by": len(commits) if ahead is None else ahead,
        "total_commits": len(commits),
        "commits": list(commits),
    }


def run(status: str, conclusion: str = "", title: str = "CI") -> dict:
    return {"status": status, "conclusion": conclusion, "displayTitle": title}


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
        output = Path(tmp) / "output"
        output.touch()
        result = subprocess.run(
            ["bash", "-c", script],
            env={
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "FAKE_GH_TABLE": str(table),
                "FAKE_GH_LOG": str(log),
                "GITHUB_OUTPUT": str(output),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        calls = log.read_text(encoding="utf-8").splitlines()
        text = result.stdout + result.stderr + output.read_text(encoding="utf-8")
        return result.returncode, text, calls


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
        answers = {"pr view": {"comments": []}}
        code, output, calls = run_with_fake_gh(self.script, env, answers)
        self.assertEqual(code, 0, output)
        # The next step disarms unless this output says the merge is armed.
        armed = any(c.startswith("pr merge --auto") for c in calls)
        self.assertEqual("armed=true" in output, armed, output)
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
        held = "<!-- dependabot-auto-merge: held -->\nAuto-merge is off"
        answers = {"pr view": {"comments": [{"body": held}]}}
        code, output, calls = run_with_fake_gh(self.script, env, answers)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 1, calls)

    def test_a_name_that_only_contains_a_held_name_is_not_held(self) -> None:
        calls = self.decide(
            DEPENDENCY_NAMES="actions/github-script-extra",
            HOLD_DEPENDENCIES="actions/github-script",
        )
        self.assert_armed(calls)


class DisarmTest(unittest.TestCase):
    script = run_script("dependabot-auto-merge.yml", "Leave auto-merge off")

    def calls_for(self, request: dict | None) -> list[str]:
        answers = {"pr view": {"autoMergeRequest": request}}
        code, output, calls = run_with_fake_gh(self.script, {"PR_URL": "u"}, answers)
        self.assertEqual(code, 0, output)
        return calls

    def test_an_armed_pr_is_disarmed(self) -> None:
        calls = self.calls_for({"mergeMethod": "SQUASH"})
        self.assertEqual(calls[-1], "pr merge --disable-auto u")

    def test_an_unarmed_pr_is_left_alone(self) -> None:
        self.assertEqual(len(self.calls_for(None)), 1)

    def test_it_runs_on_every_path_that_did_not_arm(self) -> None:
        text = (WORKFLOWS / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
        self.assertIn(
            "if: ${{ !cancelled() && steps.arm.outputs.armed != 'true' }}", text
        )


class FullCiTest(unittest.TestCase):
    script = run_script(
        "dependabot-full-ci.yml",
        "Dispatch the workflow on approved Dependabot branches",
    )
    env: typing.ClassVar = {"GH_REPO": "o/r", "WORKFLOW": "ci.yml"}
    dispatch_x = "workflow run ci.yml --ref dependabot/x -f expected_sha=aaa"

    def answers(self, extra: dict | None = None) -> dict:
        """PR 7 at aaa, approved, armed, up to date and with no run yet."""
        extra = extra or {}
        defaults = {
            "pr list": pr_list((7, "dependabot/x", "aaa")),
            "api graphql -F number=7": review("aaa"),
            "api graphql -F number=8": review("bbb"),
            "api repos/o/r/compare/main...": comparison(),
            "run list": [],
        }
        # The first matching prefix answers, so the specific ones go first.
        return {**extra, **{k: v for k, v in defaults.items() if k not in extra}}

    def run_pass(
        self, answers: dict, update_behind: str = "false", code: int = 0
    ) -> tuple[str, list[str]]:
        actual, output, calls = run_with_fake_gh(
            self.script, {**self.env, "UPDATE_BEHIND": update_behind}, answers
        )
        self.assertEqual(actual, code, output)
        return output, calls

    def dispatches(self, calls: list[str]) -> list[str]:
        return [c for c in calls if c.startswith("workflow run")]

    def updates(self, calls: list[str]) -> list[str]:
        return [c for c in calls if "update-branch" in c]

    def test_nothing_approved_does_nothing(self) -> None:
        listed = pr_list((7, "dependabot/x", "aaa"), (8, "dependabot/y", "bbb"))
        listed[0]["reviewDecision"] = "REVIEW_REQUIRED"
        listed[1]["isDraft"] = True
        output, calls = self.run_pass({"pr list": listed})
        self.assertIn("No approved Dependabot PR", output)
        self.assertEqual(len(calls), 1)

    def test_dispatch_names_the_approved_commit(self) -> None:
        _, calls = self.run_pass(self.answers())
        self.assertEqual(self.dispatches(calls), [self.dispatch_x])

    def test_commit_with_a_dispatched_run_is_not_dispatched_again(self) -> None:
        for existing in (
            run("in_progress"),
            run("completed", "failure"),
            run("completed", "success", "CI expected-sha:aaa"),
        ):
            _, calls = self.run_pass(self.answers({"run list": [existing]}))
            self.assertEqual(self.dispatches(calls), [], existing)

    def test_cancelled_run_and_run_for_another_commit_do_not_count(self) -> None:
        for existing in (
            run("completed", "cancelled"),
            run("completed", "failure", "CI expected-sha:old"),
        ):
            _, calls = self.run_pass(self.answers({"run list": [existing]}))
            self.assertEqual(self.dispatches(calls), [self.dispatch_x], existing)

    def test_an_older_real_run_counts_behind_a_cancelled_one(self) -> None:
        runs = [run("completed", "cancelled"), run("completed", "failure")]
        _, calls = self.run_pass(self.answers({"run list": runs}))
        self.assertEqual(self.dispatches(calls), [])

    def test_behind_pr_is_left_alone_unless_update_behind(self) -> None:
        answers = self.answers({"api repos/o/r/compare/main...": comparison(behind=2)})
        _, calls = self.run_pass(answers)
        self.assertEqual(self.updates(calls), [])
        self.assertEqual(self.dispatches(calls), [self.dispatch_x])

    def base_merge(self, head: str, approved: str) -> dict:
        """The answers for head being a merge of the base into approved."""
        return {
            f"api repos/o/r/commits/{head}": {
                "parents": [{"sha": approved}, {"sha": "base1"}]
            },
            "api repos/o/r/compare/main...base1": comparison(ahead=0),
        }

    def two_prs(self, first: int, second: int, extra: dict | None = None) -> dict:
        return self.answers(
            {
                "pr list": pr_list(*TWO_ARMED),
                "api repos/o/r/compare/main...aaa": comparison(behind=first),
                "api repos/o/r/compare/main...bbb": comparison(behind=second),
                "api -X PUT repos/o/r/pulls/7/update-branch": {},
                "pr view 7 --json headRefOid": {"headRefOid": "ccc"},
                **self.base_merge("ccc", "aaa"),
                **(extra or {}),
            }
        )

    def test_one_behind_pr_is_updated_then_dispatched_and_the_next_waits(self) -> None:
        output, calls = self.run_pass(self.two_prs(1, 1), update_behind="true")
        self.assertEqual(len(self.updates(calls)), 1)
        self.assertEqual(
            self.dispatches(calls),
            ["workflow run ci.yml --ref dependabot/x -f expected_sha=ccc"],
        )
        self.assertIn("#8 is behind main and waits for #7", output)

    def test_refused_dispatch_does_not_hold_back_updates(self) -> None:
        extra = {
            "workflow run ci.yml --ref dependabot/y": "FAIL",
            "pr view 8 --json comments": {"comments": []},
        }
        answers = self.two_prs(1, 0, extra)
        marker = "<!-- dependabot-full-ci: cannot dispatch bbb -->\n"
        for code, comments in ((1, []), (0, [{"body": marker}])):
            answers["pr view 8 --json comments"] = {"comments": comments}
            _, calls = self.run_pass(answers, update_behind="true", code=code)
            self.assertEqual(len(self.updates(calls)), 1, code)
            # Still tried on every pass, so a passing error does not drop it.
            self.assertIn(
                "workflow run ci.yml --ref dependabot/y -f expected_sha=bbb", calls
            )

    def test_refused_dispatch_after_an_update_frees_the_queue(self) -> None:
        extra = {
            "workflow run ci.yml --ref dependabot/x": "FAIL",
            "pr view 7 --json comments": {"comments": []},
            "api -X PUT repos/o/r/pulls/8/update-branch": {},
            "pr view 8 --json headRefOid": {"headRefOid": "ddd"},
            **self.base_merge("ddd", "bbb"),
        }
        answers = self.two_prs(1, 1, extra)
        _, calls = self.run_pass(answers, update_behind="true", code=1)
        self.assertEqual(len(self.updates(calls)), 2)

    def test_up_to_date_armed_pr_holds_back_updates(self) -> None:
        for existing, state in (
            ([], "BLOCKED"),
            ([run("in_progress")], "BLOCKED"),
            ([run("completed", "success")], "CLEAN"),
            ([run("completed", "success")], "UNKNOWN"),
        ):
            extra = {
                "run list": existing,
                "pr view 8 --json mergeStateStatus": {"mergeStateStatus": state},
            }
            answers = self.two_prs(1, 0, extra)
            output, calls = self.run_pass(answers, update_behind="true")
            self.assertEqual(self.updates(calls), [], (existing, state))
            self.assertIn("#7 is behind main and waits for #8", output)

    def test_pr_that_cannot_merge_does_not_hold_back_updates(self) -> None:
        eighth = "run list --workflow ci.yml --event workflow_dispatch --commit bbb"
        for conclusion, state in (
            ("failure", "BLOCKED"),
            ("success", "BLOCKED"),
            ("success", "DIRTY"),
        ):
            extra = {
                eighth: [run("completed", conclusion)],
                "pr view 8 --json mergeStateStatus": {"mergeStateStatus": state},
            }
            answers = self.two_prs(1, 0, extra)
            _, calls = self.run_pass(answers, update_behind="true")
            self.assertEqual(len(self.updates(calls)), 1, (conclusion, state))

    def test_unarmed_pr_is_dispatched_but_never_updated(self) -> None:
        answers = self.answers(
            {
                "pr list": pr_list((7, "dependabot/x", "aaa"), armed=False),
                "api repos/o/r/compare/main...": comparison(behind=3),
            }
        )
        _, calls = self.run_pass(answers, update_behind="true")
        self.assertEqual(self.updates(calls), [])
        self.assertEqual(self.dispatches(calls), [self.dispatch_x])

    def test_approval_at_an_earlier_commit_is_not_dispatched(self) -> None:
        for reviews in (review("old"), review("aaa", "DISMISSED")):
            answers = self.answers(
                {
                    "api graphql -F number=7": reviews,
                    "api repos/o/r/commits/aaa": {"parents": [{"sha": "p1"}]},
                }
            )
            output, calls = self.run_pass(answers, update_behind="true")
            self.assertEqual(self.dispatches(calls), [])
            self.assertEqual(self.updates(calls), [])
            self.assertIn("needs a new approval", output)

    def merged_head(self, parents: tuple[str, str], ahead: int) -> dict:
        merge = commit("mmm", {"login": "someone"}, parents=parents)
        return self.answers(
            {
                "pr list": pr_list((7, "dependabot/x", "mmm")),
                "api repos/o/r/commits/mmm": {
                    "parents": [{"sha": parent} for parent in parents]
                },
                "api repos/o/r/compare/main...mmm": comparison(commit("aaa"), merge),
                "api repos/o/r/compare/main...base1": comparison(ahead=0),
                "api repos/o/r/compare/main...evil": comparison(ahead=ahead),
            }
        )

    def test_merge_of_the_base_into_the_approved_commit_is_dispatched(self) -> None:
        _, calls = self.run_pass(self.merged_head(("aaa", "base1"), 1))
        self.assertEqual(
            self.dispatches(calls),
            ["workflow run ci.yml --ref dependabot/x -f expected_sha=mmm"],
        )

    def test_merge_that_brings_in_other_commits_is_not_dispatched(self) -> None:
        for parents, ahead in ((("aaa", "evil"), 1), (("evil", "aaa"), 0)):
            _, calls = self.run_pass(self.merged_head(parents, ahead))
            self.assertEqual(self.dispatches(calls), [], parents)

    def test_merge_of_the_base_into_an_unapproved_commit_is_not_dispatched(
        self,
    ) -> None:
        answers = self.merged_head(("aaa", "base1"), 0)
        answers["api graphql -F number=7"] = review("old")
        output, calls = self.run_pass(answers)
        self.assertEqual(self.dispatches(calls), [])
        self.assertIn("needs a new approval", output)

    def test_signed_merge_of_another_branch_is_not_dispatched(self) -> None:
        # only_dependabot passes over this merge, so approved_at has to refuse it.
        answers = self.merged_head(("aaa", "evil"), 2)
        merge = commit("mmm", parents=("aaa", "evil"))
        answers["api repos/o/r/compare/main...mmm"] = comparison(commit("aaa"), merge)
        _, calls = self.run_pass(answers)
        self.assertEqual(self.dispatches(calls), [])

    def test_foreign_commit_that_arrives_with_an_update_is_not_dispatched(
        self,
    ) -> None:
        foreign = commit("x", author={"login": "someone"})
        answers = self.answers(
            {
                "api repos/o/r/compare/main...aaa": comparison(behind=1),
                "pr view 7 --json headRefOid": {"headRefOid": "ccc"},
                "api repos/o/r/compare/main...ccc": comparison(foreign),
                **self.base_merge("ccc", "aaa"),
            }
        )
        output, calls = self.run_pass(answers, update_behind="true")
        self.assertEqual(len(self.updates(calls)), 1)
        self.assertEqual(self.dispatches(calls), [])
        self.assertIn("neither Dependabot's nor a merge", output)

    def test_failed_approval_query_fails_the_run(self) -> None:
        answers = self.answers({"api graphql -F number=7": "FAIL"})
        output, calls = self.run_pass(answers, code=1)
        self.assertEqual(self.dispatches(calls), [])
        self.assertIn("could not check #7", output)
        self.assertNotIn("needs a new approval", output)

    def test_failed_lookup_behind_an_approval_check_fails_the_run(self) -> None:
        parents_lookup = self.answers(
            {
                "api graphql -F number=7": review("old"),
                "api repos/o/r/commits/aaa": "FAIL",
            }
        )
        second_parent = self.merged_head(("aaa", "base1"), 0)
        second_parent["api repos/o/r/compare/main...base1"] = "FAIL"
        merge_on_branch = commit("h", {"login": "someone"}, parents=("aaa", "evil"))
        branch_merge = self.answers(
            {
                "api repos/o/r/compare/main...aaa": comparison(merge_on_branch),
                "api repos/o/r/compare/main...evil": "FAIL",
            }
        )
        for answers in (parents_lookup, second_parent, branch_merge):
            output, calls = self.run_pass(answers, code=1)
            self.assertEqual(self.dispatches(calls), [])
            self.assertIn("could not check #7", output)

    def test_approved_head_with_another_authors_commit_is_not_dispatched(self) -> None:
        other = {"login": "someone"}
        for extra in (
            commit("h", author=other),
            commit("h", committer=other),
            commit("h", verified=False),
            commit("h", author=other, parents=("aaa", "evil")),
        ):
            answers = self.answers(
                {
                    "api repos/o/r/compare/main...aaa": comparison(extra),
                    "api repos/o/r/compare/main...evil": comparison(ahead=1),
                }
            )
            output, calls = self.run_pass(answers)
            self.assertEqual(self.dispatches(calls), [], extra)
            self.assertIn("neither Dependabot's nor a merge of main", output)

    def test_branch_with_more_commits_than_listed_is_not_dispatched(self) -> None:
        listing = {**comparison(), "total_commits": 251}
        answers = self.answers({"api repos/o/r/compare/main...aaa": listing})
        _, calls = self.run_pass(answers)
        self.assertEqual(self.dispatches(calls), [])

    def test_pr_that_cannot_be_updated_asks_a_person_and_frees_the_queue(
        self,
    ) -> None:
        extra = {
            "api -X PUT repos/o/r/pulls/7/update-branch": "FAIL",
            "api -X PUT repos/o/r/pulls/8/update-branch": {},
            "pr view 7 --json comments": {"comments": []},
            "pr view 8 --json headRefOid": {"headRefOid": "ddd"},
            **self.base_merge("ddd", "bbb"),
        }
        answers = self.two_prs(1, 1, extra)
        output, calls = self.run_pass(answers, update_behind="true", code=1)
        self.assertIn("a person has to update it", output)
        self.assertFalse([c for c in calls if "@dependabot" in c])
        self.assertEqual(len([c for c in calls if c.startswith("pr comment 7")]), 1)
        self.assertEqual(
            self.dispatches(calls),
            ["workflow run ci.yml --ref dependabot/y -f expected_sha=ddd"],
        )

        marker = "<!-- dependabot-full-ci: cannot update aaa -->\nThis branch"
        answers["pr view 7 --json comments"] = {"comments": [{"body": marker}]}
        _, calls = self.run_pass(answers, update_behind="true")
        self.assertFalse([c for c in calls if c.startswith("pr comment")])

    def test_failed_compare_is_not_dispatched(self) -> None:
        answers = self.answers({"api repos/o/r/compare/main...aaa": "FAIL"})
        _, calls = self.run_pass(answers, code=1)
        self.assertEqual(self.dispatches(calls), [])

    def test_only_writers_reviews_are_asked_for(self) -> None:
        _, calls = self.run_pass(self.answers())
        query = next(c for c in calls if c.startswith("api graphql -F number=7"))
        self.assertIn("latestOpinionatedReviews(first: 100, writersOnly: true)", query)

    def test_failed_behind_check_is_neither_updated_nor_dispatched(self) -> None:
        # The first compare (only_dependabot) passes, the behind check fails.
        answers = self.answers(
            {"api repos/o/r/compare/main...aaa --jq .behind_by": "FAIL"}
        )
        output, calls = self.run_pass(answers, update_behind="true")
        self.assertEqual(self.updates(calls), [])
        self.assertIn("could not compare #7", output)

    def test_head_that_has_not_moved_after_an_update_holds_the_queue(self) -> None:
        behind = comparison(behind=1)
        answers = self.answers(
            {
                "pr list": pr_list(*TWO_ARMED),
                "api repos/o/r/compare/main...aaa": behind,
                "api repos/o/r/compare/main...bbb": behind,
                "pr view 7 --json headRefOid": {"headRefOid": "aaa"},
            }
        )
        output, calls = self.run_pass(answers, update_behind="true")
        self.assertEqual(len(self.updates(calls)), 1)
        self.assertIn("has not moved off", output)
        self.assertEqual(self.dispatches(calls), [])

    def test_unapproved_head_after_an_update_is_not_dispatched(self) -> None:
        extra = {
            "api repos/o/r/commits/ccc": {"parents": [{"sha": "aaa"}]},
            "api -X PUT repos/o/r/pulls/8/update-branch": {},
            "pr view 8 --json headRefOid": {"headRefOid": "ddd"},
            **self.base_merge("ddd", "bbb"),
        }
        answers = self.two_prs(1, 1, extra)
        output, calls = self.run_pass(answers, update_behind="true")
        # Not in flight, so the next one is updated in the same run.
        self.assertEqual(len(self.updates(calls)), 2)
        self.assertEqual(
            self.dispatches(calls),
            ["workflow run ci.yml --ref dependabot/y -f expected_sha=ddd"],
        )
        self.assertIn("#7 moved to ccc", output)

    def test_refused_dispatch_comments_and_fails_once_per_commit(self) -> None:
        answers = self.answers(
            {"workflow run": "FAIL", "pr view 7 --json comments": {"comments": []}}
        )
        output, calls = self.run_pass(answers, code=1)
        self.assertIn("expected_sha input", output)
        comments = [c for c in calls if c.startswith("pr comment 7")]
        self.assertEqual(len(comments), 1)

        marker = "<!-- dependabot-full-ci: cannot dispatch aaa -->\n"
        answers["pr view 7 --json comments"] = {"comments": [{"body": marker}]}
        _, calls = self.run_pass(answers)
        self.assertEqual(self.dispatches(calls), [self.dispatch_x])
        self.assertFalse([c for c in calls if c.startswith("pr comment")])


if __name__ == "__main__":
    unittest.main()
