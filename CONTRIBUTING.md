# Contributing to netbox-ops

netbox-ops is a small, early-stage project. Keep contributions simple, focused, and safe.

## Branches

- `main`: the single integration branch for validated changes; it may contain unreleased work. Published stable releases are identified by their version tags and official GitHub Release assets.
- Create a short-lived branch from the latest `main` for each normal change, then open a Pull Request (PR) to `main`.
- Require PR review and passing applicable CI before integration. Use **Squash Merge** for normal PRs. Never push directly to `main` or force-push it.
- A merge does not publish a release. Follow the [release policy](docs/RELEASING.md) and its explicit publication gates.

During the migration only, keep `dev` protected and use the existing development PR flow until the final history-preserving `dev` -> `main` merge commit is integrated. Suspend other development and release publication during that cutover. Then use `main` for new work, update its ruleset to permit squash merges, and remove temporary `dev` CI compatibility in a follow-up PR before retiring `dev`. Do not delete `dev` until its history is reachable from `main` and the new flow is validated.

Branch names can be simple: `feat/backup-status`, `fix/service-detection`, or `docs/contributing`. Include an Issue number when there is one.

## Issues and Pull Requests

Create an Issue when a bug, feature, or larger task needs discussion or tracking. **An Issue is not required for every PR**, especially for small fixes, tests, and documentation.

Keep PRs small. Describe what changed, why, and how it was tested. Link related Issues when applicable. A self-review is sufficient when working alone; ask for another review when available or when a change is particularly risky.

Use clear commit messages, preferably in Conventional Commits style (for example, `fix(backups): validate archive path`). This is a convention, not a merge blocker.

## Testing and safety

Run the relevant tests before merging. The standard test command is:

```bash
python -m unittest discover -s tests -p 'test_*.py' -v
```

Run Ruff to check basic Python code quality:

```bash
python -m pip install ruff==0.17.6
ruff check .
```

Run the complete suite in an isolated development environment when elevated permissions are required. CI should pass before merging. See the [CI coverage policy](docs/CI_COVERAGE_POLICY.md) for coverage reporting and review.

Changes involving backups, restores, upgrades, installation, permissions, or services deserve extra care. Test destructive operations only in disposable, non-production environments. Clearly document any important testing limitation; do not claim untested restore or upgrade paths are production-ready.

## Documentation and translations

Write repository documentation, PR descriptions, and release notes in **English**. Keep supported PT-PT and EN application messages aligned when changing user-facing text.

See [Release Policy](docs/RELEASING.md) for the lightweight release process.
