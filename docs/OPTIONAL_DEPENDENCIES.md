# Optional NetBox dependencies

NetBox's Git Data Source backend imports `dulwich` at synchronization time.
A missing optional dependency can cause a `SyncError`, even when the source
was successfully configured. See the [NetBox installation guide][upstream].

The initial netbox-ops implementation manages **Git only**, not Amazon S3,
remote storage, LDAP, or plugin-specific dependencies. It supports the existing
root-controlled Git checkout layout at `/opt/netbox` (NetBox 4.0–4.7).
Archive/symlink installations, experimental Python-package installations and
nonstandard service runtimes are not supported by this operation.

## Use

Choose **Optional dependencies** in the main TUI or text menu. Status separates
the package installed in NetBox's Python virtual environment, a persistent
local requirement, and the backend imports. Installation and removal are
independent choices, with no executable action initially focused.

The CLI offers the same workflow:

```bash
sudo netbox-ops optional-dependencies status
sudo netbox-ops optional-dependencies install
sudo netbox-ops optional-dependencies remove
```

Install/remove without approval only review a plan. The preview lists the
package changes and exact fingerprint. Plan resolution uses the official PyPI
index, wheels only, and the current installed package versions as constraints.
Existing packages are not upgraded or downgraded. Complex or conflicting
requirements require manual review.

Schedule a maintenance window, stop **both** NetBox services using the service
manager and review the plan again before applying it:

```bash
sudo netbox-ops services stop --service netbox --service netbox-rq
sudo netbox-ops optional-dependencies install
sudo netbox-ops optional-dependencies install --approve-plan REVIEWED_FINGERPRINT
sudo netbox-ops services start --service netbox --service netbox-rq
```

For removal, substitute `remove` for `install`. Use the real fingerprint
printed by the preview, not the placeholder. The TUI requires a separate
literal `INSTALL GIT` or `REMOVE GIT` confirmation. Execution revalidates the
plan under the shared lock. Neither operation automatically stops, starts or
restarts services.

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

The operation uses the shared `upgrade.pending` maintenance marker. If
installation, removal or verification fails after the marker was created,
the marker stays in place and the writers remain stopped. Do not retry
blindly or clear the marker to bypass safety checks. Review the audit log,
the reviewed package versions, NetBox's venv (`pip check`), and the previous
and current local requirements. Restore the intended requirement and package
state if necessary, verify imports and service configuration, then clean up
the marker only after a manual recovery review following
[the NetBox upgrade recovery guidance](NETBOX_UPGRADE.md). No migrations
or database changes are part of the dependency operation.

[upstream]: https://github.com/netbox-community/netbox/blob/v4.7.5/docs/installation/3-netbox.md#optional-requirements
