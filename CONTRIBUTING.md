# Contributing

## Issues

Issues are very welcome: bug reports, questions, ideas and proposals all help. For a bug, a minimal reproducing scenario with the observed behaviour and the result you expected, and why, makes it quick to investigate. For a change to financial behaviour, describe the rule, the evidence behind it and the worked examples it would affect.

## Code Contributions

External code contributions cannot be merged yet, until a contribution policy is in place. In the meantime, please describe the change you have in mind in an issue rather than a pull request; that is the best way to get it considered.

## How Changes Reach `main`

Every change, including the maintainer's own, reaches `main` through a pull request. `main` is protected: a pull request can be merged only when its branch is up to date with `main`, every CI job has passed and every review conversation is resolved. These rules apply to administrators too.

1. **Start from an updated `main`.** Fetch and branch from the current `main`, not from an older branch.
2. **Keep the branch focused.** One branch, one change. A substantial change (new behaviour, a change to financial rules, a new dependency or CI job) starts with an issue that states its acceptance criteria. A small correction, such as a typo or a broken link, needs no issue.
3. **Open a draft pull request early for substantial work,** so the change and its CI results are visible while it is in progress.
4. **Describe the change** with the template: the problem, the resulting behaviour, the validation that shows it works, and its limitations. The description should make sense to someone who has only this repository.
5. **Before merging,** review the final diff as a whole and confirm that every CI job passed on the final commit.
6. **Squash merge,** so each pull request becomes one commit on `main`, with a title that describes the change. The branch is deleted automatically after the merge.

CI stays offline: tests block network access, and no job deploys anything, contacts AWS, calls a model or uses a paid service. The infrastructure job downloads only the pinned wheels for the Lambda package and the locked Terraform provider, and tests the Terraform against a mocked provider. Workflow actions are pinned to commit SHAs, and the workflow's token can only read the repository's contents. A new CI job is added to the required checks when it is introduced.
