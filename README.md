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
for a human to merge.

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
- `merge-method`: `squash` (default), `rebase` or `merge`. Use one the
  repository allows.

A merge armed with `GITHUB_TOKEN` does not trigger the caller's `push`
workflows. If the default branch needs those to run, pass a GitHub App or bot
token as the `token` secret, stored as a Dependabot secret.

## How to create a new action

If you are interested in creating a new shared composite action, a good place to
start is reading the [GitHub
guide](https://docs.github.com/en/actions/creating-actions/creating-a-composite-action)

