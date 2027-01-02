# Changelog

Notable changes to netbox-ops are listed below. The project is currently in early development.

## Unreleased

- Discover and verify the NetBox web and RQ credential context for staged restores, plugin upgrades, and compatible core and combined upgrades. Use native systemd delivery for supported credential files, including encrypted credentials, and keep application credentials out of dependency tools.
- Recheck credential revisions at approval and maintenance boundaries. Rehearse target runtimes before stopping writers and collect static files as the NetBox service account.

## [0.6.1] — Upgrade reliability and user experience

- Unified NetBox and plugin upgrades in an adaptive exact-target dashboard, with installed inventory, version suggestions, continuous version selection, clear compatibility reasons, readiness and contextual actions. Discovery uses a separate progress screen with component-specific diagnostics, full evidence, and explicit handling of incomplete retrieval versus completed compatibility findings; the dashboard operation bar follows the Services/Backups conventions, with concise change counts, content-sized prerequisite details and a stable global readiness summary. Full dependency validation and explicit approval remain mandatory.
- Improved compatibility assessment using publisher release matrices, exact tagged plugin configuration and verified static release artifact evidence. Distinguish advisory ranges from enforced runtime constraints and retain uncertainty where evidence is incomplete. Resolve legacy repository transfers and verified stale-fork upstreams, and use exact release rows in publisher default-branch compatibility matrices; avoid redundant preliminary artifact downloads. Combine Python release/file declarations and assess preliminary candidates against the reviewed NetBox runtime range without changing execution-time interpreter checks. Avoid remote recertification of unchanged installed combinations while retaining local findings, new-release discovery and full validation.
- Restricted upgrade targets and permanent pin management to reliably mapped configured plugins. Preserve other local declarations and comments, prefer installed bare package versions where feasible and bind reviewed dependency versions to execution. Support bounded unprivileged builds of the exact known python-ldap version for explicitly declared LDAP where build prerequisites already exist.
- Improved PostgreSQL ltree prerequisite diagnostics, including read-only discovery evidence reused until inventory refresh. Let native migrations install the extension where permitted; offer narrowly scoped, explicitly approved local administrative creation only with verified identity, a lock and a verified backup. No automatic OS package installation or role changes.
- Reuse supported credentials from matching NetBox and worker service environments for local NetBox, plugin and combined upgrades. Check systemd settings before stopping writers. A separate, explicitly configured migration environment remains available for plugin-only upgrades and binds the reviewed credential revision and database identity to execution.
- Added guided certificate rotation for supported single-site NetBox Nginx installations on RHEL 9. Import from a private operator inbox, review the certificate and matching key, then verify every configured hostname and the NetBox status API. Restore the previous certificate and service if the replacement fails verification. See [Update TLS](https://github.com/teixemf/netbox-ops/blob/v0.6.1/docs/NGINX_TLS.md).
- Fixed plugin-only plan fingerprint consistency between TUI review and locked execution without relaxing inventory or approval checks.
- Separated verified read-only installed inventory from strict upgrade readiness (#231). Report bounded, escaped Git worktree findings and manual remediation in English and PT-PT; allow preliminary target selection when safe, skip live checks on blocked worktrees, and require fresh strict validation for planning, execution, pin changes and ltree installation.
- Refined platform status, latest backup information, service runtime/startup actions, confirmation and selection panels, and backup inventory. Report actual backup task outcomes and applicable progress instead of inferring completion, with hollow markers for unstarted tasks and a subtle running-marker pulse in periodically refreshed backup and upgrade discovery views (static on limited-colour and monochrome terminals). Fixed short selectors use numeric shortcuts, responsive contextual details and explicit database/media consistency guidance without changing backup execution.
- Adopted GitHub Flow with protected main, short-lived PR branches and explicit stable release publication. Improved CI impact-based test selection and differential coverage reporting, with manual and weekly full regression workflows. Reuse a checksum-verified NetBox 4.4.9 source baseline for regular cross-minor upgrade tests; retain the fresh 4.4.10 scenario in full regression. Mandatory KVM, disposable overlays, upgrade assertions and release validation remain unchanged.
- Expanded disposable Ubuntu 24.04 VM tests for real TUI upgrade selection, validation, cancellation, approval and execution, including cross-minor plugin compatibility, LDAP declaration preservation, ltree creation, stale approvals, protected recovery and service health.

**Upgrade from v0.6.0:** Use the transactional self-upgrade mechanism for supported archive installations after the official v0.6.1 release is published. Review the compatibility plan and verified release assets, and follow [self-upgrade and recovery](https://github.com/teixemf/netbox-ops/blob/v0.6.1/docs/SELF_UPGRADE_RECOVERY.md). Do not extract over an existing installation. Upgrading from v0.5.0 requires manual replacement.

**Validation scope and limitations:** NetBox upgrade E2E uses disposable Ubuntu 24.04 guests and a synthetic terminal for TUI input/rendering, with real planning, execution, service health and recovery. Offline real curses layout captures supplement these tests. PostgreSQL integration on Ubuntu 22.04 and Rocky Linux 9 is separate evidence, not full upgrade E2E on those platforms. LDAP import is tested, not login against a live directory. Automatic NetBox upgrade rollback (#63), published-release self-upgrade pair testing (#132), broader interruption protection (#201), safe restore cache invalidation (#204) and maintenance coordination (#99) remain outstanding. Unknown or unapproved Git worktree changes still block upgrade planning and execution, pin changes and ltree installation. Verified inventory can remain available with explicit blockers; unsafe or incomplete observations are reported as such. Review local files manually without changing the safety allowlist.

## [0.6.0] — Upgrade management and recoverability

- Added editable CLI and TUI plans for NetBox-only, plugin-only and combined upgrades, with exact target versions, compatibility warnings and explicit approval.
- Added plugin inventory, alternative version selection and safe local requirement pin review.
- Hardened upgrade execution with dependency preflight and prepared offline artifacts, verified database/media backups, persistent recovery records, service and health checks, and safe interruption handling.
- Added netbox-ops self-upgrade for supported archive installations, including official release browsing, compatibility and checksum validation, mandatory intermediate steps, transactional installation, rollback and independent recovery.
- Added a safe interactive uninstaller and weekly audit log rotation that preserves customized policies.
- Improved TUI navigation, service logs, global quit and automatic English/PT-PT locale selection.
- Added release compatibility manifests, validated release packaging and manual GitHub Release publication with safe retries.
- Expanded disposable VM coverage for database and media restores, NetBox and plugin upgrades, and self-upgrade. CI selects relevant suites for development changes and retains full release validation.

**Upgrade from v0.5.0:** Download and verify the official archive and checksum, then follow the manual replacement procedure in [self-upgrade and recovery](https://github.com/teixemf/netbox-ops/blob/v0.6.0/docs/SELF_UPGRADE_RECOVERY.md#initial-upgrade-from-v050). Do not extract over the existing installation. Python 3.12+ with venv support is required; transactional self-upgrade also requires the recognized archive layout and working Linux `pidfd_open`.

**NetBox upgrade requirements:** The executor supports reviewed NetBox 4.x releases in a recognized Git installation at `/opt/netbox`, with compatible existing Python, exact local package pins and an explicit API status URL. Archive, container and custom-path NetBox installations are not supported by the executor. Review [NetBox upgrades](https://github.com/teixemf/netbox-ops/blob/v0.6.0/docs/NETBOX_UPGRADE.md) before use.

**Validation scope and limitations:** The Ubuntu 24.04 VM suites cover core, plugin, combined and cross-minor upgrades, controlled failure, database/media restores and self-upgrade recovery with unpublished candidates. Real PostgreSQL integration also covers Ubuntu 22.04 and Rocky Linux 9, not full upgrade E2E on those platforms. Mandatory intermediate NetBox stages are covered by unit tests using hypothetical reviewed boundaries; no real major-version transition is currently approved. Automatic NetBox upgrade rollback is not implemented (#63), published-release self-upgrade pair testing remains outstanding (#132), and broader maintenance coordination is deferred (#99).

## [0.5.0] — Reliability, security and development foundations

- Hardened configuration file permissions and improved PostgreSQL restore staging and migration checks.
- Improved installation and upgrade scripts, including Python detection and failure handling.
- Refactored shared service logic and improved TUI layouts and action navigation.
- Added PostgreSQL backup and restore integration tests on Ubuntu 22.04 and Rocky Linux 9.
- Added reusable NetBox VM baselines and smoke tests for service restart, HTTP availability and database backup verification.
- Reorganized the test suite, added Ruff checks and documented a lightweight development and release workflow.

**Validation:** CI passed on Python 3.12–3.15 and with real PostgreSQL integration tests. A real NetBox VM smoke test passed for service management and database backup verification. Full end-to-end NetBox restore and recovery testing remains outstanding.

## [0.4.0] — RHEL/Debian compatibility and TUI improvements

- Added RHEL- and Debian-family detection and safer discovery of PostgreSQL and Redis systemd units.
- Improved support for PostgreSQL client paths and cluster ports.
- Updated installation scripts to use an isolated Python 3.12 environment.
- Added the read-only `netbox-ops platform` diagnostic command.
- Improved backup labels, selection details, restore scope selection, and confirmation feedback in the TUI.
- Extended automated regression coverage.

**Validation:** 168 isolated automated tests were reported for this release. Real PostgreSQL restore and end-to-end recovery tests on RHEL/Debian VMs remain outstanding.

## [0.3.6] — Backup management fixes

- Sorted backups by timestamp across backup types.
- Fixed database-only restores from full backup archives.
- Removed the standalone “delete all” operation.
- Improved backup verification and explanations for unavailable restore actions.
- Continued to require explicit confirmation for destructive operations.

## [0.3.5] — Backup provenance and live service logs

- Identified automatically created pre-restore safety backups.
- Added live journal viewing in service management.
- Improved service and backup screen layout and storage chart legends.

## [0.3.4] — Backup management layout

- Added a persistent backup details panel and a responsive horizontal action bar.
- Improved multi-selection summaries and disabled unavailable actions.
- Reduced redundant file reads when refreshing the list.

## [0.3.3] — Terminal theme and progress reporting

- Introduced the NetBox Dark terminal palette and a Braille storage chart.
- Kept operation results visible on the progress screen until dismissed.

## [0.3.2] — Service visibility and backup selection

- Corrected NetBox version detection to use `release.yaml` rather than Django's version.
- Added service log viewing and multi-select backup actions.
- Added progress task lists and stronger handling of older backup metadata.

## [0.3.1] — TUI performance

- Improved service metrics, version caching, and context-sensitive actions.
- Optimized backup listing and metadata caching.
- Added JSON sidecar metadata for new media and full backups.

## [0.3.0] — Unified backup management

- Reorganized the TUI around service and backup management.
- Added combined database and media backups with selective restore options.
- Restricted new media backups to uploaded media rather than configuration files.
- Kept older configuration-bearing archives as legacy, without restore support.

---

**Safety note:** Automated tests do not replace recovery testing on real target environments. Validate backup and restore workflows in disposable systems before production use.
