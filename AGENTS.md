# netbox-ops agent guidance

## Development

- Follow [CONTRIBUTING.md](CONTRIBUTING.md) for branch, PR and testing conventions. Verify the branch, base commit and worktree before editing. Base normal changes on `main` and use short-lived branches for PRs.
- Keep changes focused, preserve existing work and reuse project patterns. Write documentation and PR text in English. Keep EN and PT-PT application messages aligned and consult the [TUI conventions](docs/TUI_UX.md) for terminal UI changes.
- Start with the affected files and their direct callers or tests. Read linked documents as needed for the task and inspect relevant sections of long files.

## Engineering principles

- **KISS:** choose the simplest solution that meets the concrete requirement. Prefer mature distribution, operating-system, standard-library and existing project mechanisms over custom substitutes.
- **YAGNI:** do not add speculative features, layers, abstractions, configurations or validation without a demonstrated need.
- **DRY:** reuse reliable mechanisms and a single authoritative implementation of each invariant. Do not duplicate platform safeguards or force abstractions across distinct semantics.
- **Convention over configuration:** prefer documented, supported deployment and package-management conventions; keep test installations representative of actual NetBox installations.
- Complexity must earn its place. Justify additional controls by a distinct requirement or demonstrated risk, why existing mechanisms are insufficient, observable acceptance evidence and maintenance cost. Review alternatives before adding machinery. Simplicity does not authorize removal of approved safeguards or changes to security, functional, regression or release contracts; material changes require explicit maintainer approval.
- Test the product, not the operating system. Prefer native package management and signature verification with trusted official sources, SELinux Enforcing where applicable, actual product behavior and proportionate regression checks. Do not substitute mocks for required real validation. Reuse valid exact-revision evidence and avoid redundant runs or validation layers.
- When a supporting mechanism repeatedly fails without decisive new evidence, or its requirement is doubtful, stop and reassess the approach before another diagnostic attempt. Propose a simpler alternative and residual risk; never use simplification to bypass a gate or self-authorize a reserved action. Keep work orders, documentation and evidence concise, link authoritative sources, and prefer direct routine operations to unnecessary agent handoffs.

## UX and terminal UI development

- Treat substantive user-facing changes as operator experience design, not just cosmetic edits. Study the current implementation, affected journey and relevant existing views before choosing a solution. Compare meaningful alternatives when the problem warrants it; prioritize scanability, clear information hierarchy, grouping, typography within terminal capabilities, alignment, spacing, indentation, semantic status, and contextual navigation. Follow [TUI conventions](docs/TUI_UX.md); keep distinct views complementary and preserve all unique technical evidence.
- Keep scope focused and use existing presentation mechanisms. Preserve operational semantics, CLI contracts, trust boundaries, exact validation and execution gates. Separate observations, compatibility, uncertainty, endpoint identity and readiness; never imply an unverified check succeeded.
- For substantive UX work, inspect actual rendered before/after curses output in EN and PT-PT, colour and monochrome, representative compact (50x16), standard (80x24) and wide (120x30 or larger) terminals, including relevant scroll/resize and meaningful success, warning, uncertain, blocked or partial states. Include validated-plan states when affected. Scale evidence to the change; use existing harnesses and exact-revision evidence. Do not require the full matrix for trivial text corrections. Review the rendered result as an operator, refine demonstrated usability defects within scope, and report missing evidence explicitly. Passing automated tests alone does not establish UX acceptance. Keep owner practical acceptance and reserved approvals separate from technical review.

## Autonomy and safety

- Within an approved task, proceed with read-only investigation, scoped edits, proportionate checks, retries of transient CI failures, commits, pushes to short-lived branches and opening PRs without separate approval. Ask the maintainer before expanding scope, changing operational safety contracts, using elevated privileges outside disposable fixtures, or taking destructive actions. Require explicit authorization to merge PRs, change repository protections or permissions, delete permanent branches, manually dispatch CI other than targeted transient-failure retries, or tag or publish releases.
- Preserve operation locks, explicit confirmations, plan revalidation, backup verification and recovery safeguards. Use only disposable, non-production environments and data for destructive or privileged validation. Consult the [NetBox upgrade guide](docs/NETBOX_UPGRADE.md), [self-upgrade recovery guide](docs/SELF_UPGRADE_RECOVERY.md) and [compatibility contract](docs/SELF_UPGRADE_COMPATIBILITY.md) for affected paths.

## Shared evidence

- When the maintainer configures a private evidence workspace, use its guidance and current handoff for substantive tasks. Keep the product repository authoritative for code, issues, PRs and CI. Record concise sanitized checkpoints, decisions and validation gaps in the authorized evidence workspace; routine evidence-only writes may use its documented workflow. Do not copy private evidence, credentials or sensitive environment details into the public repository. Report unavailable evidence access without weakening authentication or networking.
- Before creating commits, verify the effective author and committer identity. Use the maintainer-approved GitHub noreply identity when required by email privacy, configured locally in the relevant checkout. Do not change global identity or disable privacy protection. Correct only unpublished task commits when necessary, preserving their file tree.

## Validation

- For documentation-only changes, review the diff, links and whitespace. For Python changes, use the commands in [the test guide](tests/README.md) and the [CI-pinned Ruff](.github/workflows/tests.yml). Start with affected tests and broaden checks for shared code, packaging or operational risks. Report checks run and any gaps.
- Follow [CI test selection](docs/CI_TEST_SELECTION.md) and the [coverage policy](docs/CI_COVERAGE_POLICY.md). Let ordinary CI run its configured checks. Reuse passing results for the same revision and scope. Reserve manual runs for missing or stale evidence or for required gates. Follow the [release policy](docs/RELEASING.md) for exact-revision validation before publication.
