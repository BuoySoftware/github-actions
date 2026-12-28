# github-actions

This repository is a compilation of GitHub Workflow Actions we use across our
repositories.

## Releasing a change

Consumers pin these actions to a commit SHA, with the tag named in a trailing
comment (`uses: BuoySoftware/github-actions/<action>@<sha> # v1.0.1`). Merging
to `main` does not reach them: a change ships only when a `vX.Y.Z` tag is cut
on the merged tip.

```sh
git tag v1.0.2 origin/main
git push origin v1.0.2
```

Dependabot in the consuming repositories watches the tags and raises a pin-bump
PR within a day. A change that must land together with a consumer-side edit
should not wait for that: bump the pin in the consumer's own PR, pointing at
the new tag's SHA.

Tags are never moved or deleted once pushed — cut a new one instead.

## Reusable workflows

A few shared steps need a whole job (its trigger guard, runner and
permissions), which a composite action cannot carry. Those live in
`.github/workflows/` and are called with `uses:` at the job level, pinned the
same way as the actions.

### Dependabot auto-merge

`dependabot-auto-merge.yml` enables auto-merge on a Dependabot PR. It only arms
the merge: branch protection still decides when it happens, so the PR waits for
its required approvals and checks. Patch and minor updates are armed by
default; a major update, or one whose type Dependabot does not report, is left
for a human to merge. On every Dependabot push that it does not arm, it also
turns off auto-merge if that was already on, however it was turned on.

The calling repository needs **Allow auto-merge** turned on under Settings →
General. Without it the job fails with an error saying auto-merge is not
allowed.

It also needs branch protection on the default branch with a required review.
When GitHub already reports a PR as mergeable, `gh pr merge --auto` merges it
at once, even with a non-required check failing. With no required review, a
patch or minor update would then merge unseen.

```yaml
name: Dependabot auto-merge

on:
  pull_request:

permissions: {}

jobs:
  auto-merge:
    uses: BuoySoftware/github-actions/.github/workflows/dependabot-auto-merge.yml@<sha> # vX.Y.Z
    permissions:
      contents: write
      pull-requests: write
```

Use `pull_request`, not `pull_request_target`. On a Dependabot PR the
`permissions` block raises `GITHUB_TOKEN` to what the job needs, so the
broader trigger buys nothing.

Inputs:

- `update-types`: comma-separated, default
  `version-update:semver-patch,version-update:semver-minor`. Add
  `version-update:semver-major` to arm majors too.
- `major-ecosystems`: comma-separated package ecosystems whose major updates
  are armed too, named as Dependabot names them in its branch
  (`github_actions`, `uv`, `npm_and_yarn`). Empty by default. Use it to arm
  major action updates while majors of application packages stay with a person.
- `hold-dependencies`: comma-separated dependency names or globs
  (`actions/github-script`, `docker/*`) that are never armed, whatever the
  update type. Use it for a dependency the required checks do not exercise,
  such as an action that only runs in a release job. The PR gets one comment
  naming the match.
- `merge-method`: `squash` (default), `rebase` or `merge`. Use one the
  repository allows.

A merge armed with `GITHUB_TOKEN` does not trigger the caller's `push`
workflows. If the default branch needs those to run, pass a GitHub App or bot
token as the `token` secret, stored as a Dependabot secret.

### Dependabot full CI

A workflow run that Dependabot triggers gets no Actions secrets, so a
repository whose checks need them usually skips those jobs on a Dependabot PR.
`dependabot-full-ci.yml` runs them after a person has approved the update: for
each open, approved Dependabot PR whose head commit has no dispatched run yet,
it dispatches the named workflow on the PR's branch. A dispatched run is
started by `GITHUB_TOKEN`, not by Dependabot, so it gets the repository's
secrets. Approval comes first because that run hands those secrets to the
updated code.

```yaml
name: Dependabot full CI

on:
  pull_request_review:
    types:
      - submitted
  schedule:
    - cron: "*/30 * * * 1-4"
  workflow_dispatch:

permissions: {}

jobs:
  full-ci:
    # On the job: a skipped run must not replace a pending one.
    concurrency:
      group: dependabot-full-ci
      cancel-in-progress: false
    if: >-
      github.event_name != 'pull_request_review' ||
      (github.event.review.state == 'approved' &&
      github.event.pull_request.user.login == 'dependabot[bot]')
    uses: BuoySoftware/github-actions/.github/workflows/dependabot-full-ci.yml@<sha> # vX.Y.Z
    permissions:
      actions: write
      contents: write
      pull-requests: write
    with:
      workflow: ci.yml
```

A dispatch names a branch, not a commit, so the run is told which commit was
approved. The dispatched workflow needs all of this:

```yaml
run-name: >-
  ${{ inputs.expected_sha && format('CI expected-sha:{0}', inputs.expected_sha) || '' }}

on:
  workflow_dispatch:
    inputs:
      expected_sha:
        type: string

jobs:
  build:
    # Run nothing when the branch moved after the dispatch was requested.
    if: ${{ !inputs.expected_sha || inputs.expected_sha == github.sha }}
```

GitHub refuses the dispatch without the `workflow_dispatch` trigger and the
`expected_sha` input. Nothing checks the rest, and without the job condition a
branch that moved runs unapproved code with the secrets.

Put that condition on every job that runs code from the branch or reads a
secret. The job that reports the required check has to fail on a mismatch and
post no status. The `expected-sha:` marker in the run's name lets a later pass
tell such a run from a test of the commit the branch moved to. A branch cut
before the workflow had the input cannot be dispatched until it is updated. For a dispatch
GitHub refuses, the run comments on the PR and fails once per commit; later
passes keep trying without failing.

For the run to gate the merge, the caller has to do two more things:

- Keep the Dependabot-triggered `pull_request` run from reporting the required
  check, for example by giving the job that reports it another `name` when
  `github.actor == 'dependabot[bot]'`. The check then stays "expected" on the
  PR.
- Have the dispatched run post the required check's name as a commit status on
  the commit it tested (`statuses: write`). The check runs of a
  `workflow_dispatch` run do not satisfy a required check, even on the PR's
  head commit; a commit status does.

The base branch has to require an approving review, or GitHub reports no review
decision and nothing is dispatched.

An approval counts only when it comes from someone with write access, and only
for the commit it was given on, or for a merge of the base branch into that
commit, which is what an update of the branch makes. Only the parents of such a
merge are checked, so changes a writer puts in one by hand are not reviewed
again.
GitHub moves a review to the new commit when a push leaves the PR's diff
unchanged, so such a push keeps the approval. After a push that changes the
diff, the PR is skipped with a notice until a person approves again, so unread
code never gets the secrets. A branch carrying a commit that is neither
Dependabot's nor a merge of the base is skipped too.

A run does nothing for a commit that already has a dispatched run, unless that
run was cancelled, so a failed run is re-run by a person.

Inputs:

- `workflow`: file name of the workflow to dispatch. Required.
- `update-behind`: set `true` when branch protection requires branches to be
  up to date. Each run then updates one approved PR that has auto-merge
  enabled and is behind its base, and only when no other such PR is up to date
  and still able to merge. Such a PR is not dispatched until its branch has
  been updated. A PR that passed but is blocked, by an
  unresolved review thread for one, does not count. Nor does a PR that is
  skipped or whose dispatch GitHub refuses; when that happens right after an
  update, the same run updates the next one. Approved updates then merge
  one at a time, one per scheduled run. When the branch cannot be updated (the
  token may not push a merge that carries workflow file changes, for one), the
  run comments on the PR asking a person to update it, fails once, and moves
  on to the next PR.

A merge armed with `GITHUB_TOKEN` triggers no workflow, so nothing but the
schedule starts the next update. Keep the schedule even when the review
trigger is enough to start the first run.

## How to create a new action

If you are interested in creating a new shared composite action, a good place to
start is reading the [GitHub
guide](https://docs.github.com/en/actions/creating-actions/creating-a-composite-action)

