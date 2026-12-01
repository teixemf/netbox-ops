# netbox-ops agent guidance

## Development

- Follow [CONTRIBUTING.md](CONTRIBUTING.md) for branch, PR and testing conventions. Verify the branch, base commit and worktree before editing. Base normal changes on `main` and use short-lived branches for PRs.
- Keep changes focused, preserve existing work and reuse project patterns. Write documentation and PR text in English. Keep EN and PT-PT application messages aligned and consult the [TUI conventions](docs/TUI_UX.md) for terminal UI changes.
- Start with the affected files and their direct callers or tests. Read linked documents as needed for the task and inspect relevant sections of long files.

## Autonomy and safety

- Within an approved task, proceed with read-only investigation, scoped edits, proportionate checks, retries of transient CI failures, commits, pushes to short-lived branches and opening PRs without separate approval. Ask the maintainer before expanding scope, changing operational safety contracts, using elevated privileges outside disposable fixtures, or taking destructive actions. Require explicit authorization to merge PRs, change repository protections or permissions, delete permanent branches, manually dispatch CI other than targeted transient-failure retries, or tag or publish releases.
- Preserve operation locks, explicit confirmations, plan revalidation, backup verification and recovery safeguards. Use only disposable, non-production environments and data for destructive or privileged validation. Consult the [NetBox upgrade guide](docs/NETBOX_UPGRADE.md), [self-upgrade recovery guide](docs/SELF_UPGRADE_RECOVERY.md) and [compatibility contract](docs/SELF_UPGRADE_COMPATIBILITY.md) for affected paths.

## Validation

- For documentation-only changes, review the diff, links and whitespace. For Python changes, use the commands in [the test guide](tests/README.md) and the [CI-pinned Ruff](.github/workflows/tests.yml). Start with affected tests and broaden checks for shared code, packaging or operational risks. Report checks run and any gaps.
- Follow [CI test selection](docs/CI_TEST_SELECTION.md) and the [coverage policy](docs/CI_COVERAGE_POLICY.md). Let ordinary CI run its configured checks. Reuse passing results for the same revision and scope. Reserve manual runs for missing or stale evidence or for required gates. Follow the [release policy](docs/RELEASING.md) for exact-revision validation before publication.
