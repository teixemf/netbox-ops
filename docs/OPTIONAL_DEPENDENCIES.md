# Optional NetBox features

NetBox's Git Data Source backend imports `dulwich` at synchronization time.
A missing optional dependency can cause a `SyncError`, even when the source
was successfully configured. See the [NetBox installation guide][upstream].

The initial netbox-ops implementation manages **Git only**, not Amazon S3,
remote storage, LDAP, or plugin-specific dependencies. It supports the existing
root-controlled Git checkout layout at `/opt/netbox` (NetBox 4.0–4.7).
Archive/symlink installations, experimental Python-package installations and
nonstandard service runtimes are not supported by this operation.

## Use

Choose **Optional features** in the main TUI or text menu. Status separates
the package installed in NetBox's Python virtual environment, a persistent
local requirement, and the backend imports. Installation and removal are
independent choices, with no executable action initially focused.

The CLI offers the same workflow:

```bash
sudo netbox-ops optional-features status
sudo netbox-ops optional-features install
sudo netbox-ops optional-features remove
```

Install/remove without approval only review a plan. The preview lists the
package changes and exact fingerprint. Plan resolution uses the official PyPI
index, wheels only, and the current installed package versions as constraints.
Existing packages are not upgraded or downgraded. Complex or conflicting
requirements require manual review.

Schedule a maintenance window: the web and RQ services may be briefly
unavailable. The operator does not need to stop or start them manually.

```bash
sudo netbox-ops optional-features install
sudo netbox-ops optional-features install --approve-plan REVIEWED_FINGERPRINT
```

For removal, substitute `remove` for `install`. Use the real fingerprint
printed by the CLI preview, not the placeholder. The former
`optional-dependencies` CLI spelling remains an alias. The TUI and text
menu display the reviewed changes without the technical fingerprint and use
a single short confirmation (`YES` in English, `SIM` in Portuguese; cancel
with Esc in the TUI). Execution revalidates the exact plan under the shared
operation lock.

After confirmation, netbox-ops automatically:

1. Checks the existing package environment and downloads hash-verified
   wheels for installation or recovery before stopping any service.
2. Records which of the two NetBox writers are active and places the shared
   maintenance marker. Stops active writers in dependency order and verifies
   both writers are inactive.
3. Rechecks Git Data Sources before removal, applies the change offline
   using the prepared wheels where required, checks package consistency and
   backend imports, and updates the persistent requirements atomically.
4. Restores only the writers that were originally active and verifies the
   original service state. Clears the maintenance marker on success.

The UI reports the actual operation phases. No restart is required when the
review finds no change. PostgreSQL, Redis and Nginx are not stopped.

A newly added requirement is pinned in `local_requirements.txt`; existing
simple declarations are retained as written. This is the upstream mechanism
for persistence across upgrades. The core `requirements.txt`, system Python,
and netbox-ops' own venv are never modified. The backend verifies package
consistency and importability, not the credentials or connectivity of a
particular remote repository.

## Removal safeguards

Removal is blocked when either NetBox service runtime cannot be verified,
any Git Data Source is configured (even disabled), or installed distribution
metadata declares a dependency on dulwich (including conditional requirements).
The service-user probe checks the configured database without displaying
source details or credentials. Remove or migrate the Data Sources in NetBox
first; their objects and configuration are never changed by netbox-ops.
Other transitive packages are deliberately retained. Administrators must
also review any undeclared dependencies in their custom scripts/code before
removing a package; Python metadata cannot establish arbitrary runtime imports.

## Automatic recovery

If a change or service restoration fails, netbox-ops attempts to restore the
original package versions, exact previous requirements (including absence of
the file), and original service state. An installation rollback uninstalls
only newly introduced reviewed distributions; a removal rollback uses the
exact original dulwich version from a hash-verified wheel staged before
maintenance. Removal is blocked before downtime if that wheel cannot be
obtained or the original Git imports are already inconsistent. The operation
reports failure even if rollback succeeds.

If rollback or service-state verification cannot complete, the shared
`upgrade.pending` marker is retained and netbox-ops attempts to stop both
writers. An interrupted or unverified recovery is not safe to retry blindly.
Inspect the audit log, venv (`pip check`), previous and current local
requirements, and actual service state. Clear the marker only after a manual
recovery review following [the NetBox upgrade recovery guidance](NETBOX_UPGRADE.md).
A process or host crash can still require manual recovery; the staged wheels
are temporary. No migrations or database changes are part of this operation.

[upstream]: https://github.com/netbox-community/netbox/blob/v4.7.5/docs/installation/3-netbox.md#optional-requirements
