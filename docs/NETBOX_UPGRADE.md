# NetBox and plugin upgrades

The CLI and TUI share an editable upgrade plan and a guarded executor for
NetBox-only, plugin-only and combined upgrades. This guide describes v0.6.1;
these upgrade workflows were introduced in v0.6.0 and are not available in v0.5.0.

## Supported setup

NetBox 4.0 and newer are in scope. NetBox 3.x and earlier, including upgrades
from 3.x to 4.x, are unsupported. New major-version transitions require a
reviewed upstream upgrade rule; no major-version transition is currently
approved. Downgrades are blocked. The reviewed prerequisite table covers
NetBox 4.0 through 4.7; newer releases require additional manual review.

- A recognized, root-controlled Git checkout of the official NetBox repository
  at `/opt/netbox`, with a normal `.git` directory, no tracked changes and
  the existing supported Python runtime. A matching stable release tag is
  preferred; an untagged HEAD requires explicit review. Archive, container,
  linked-worktree and custom-path installations are not supported by this
  executor. The NetBox Python version must satisfy each target's requirements;
  the netbox-ops interpreter is separate. Python runtime changes are not part
  of an upgrade plan. Validation checks the installed NetBox interpreter
  against all active plugin constraints at every planned stage.
- Configured NetBox web and RQ services, local PostgreSQL, and a media directory
  matching the running installation. Both services must be active before the
  upgrade.
- Configured plugins must map reliably to installed distributions. Unselected
  configured plugins must have exact installed pins. Non-plugin local
  requirements may be bare names or exact pins, including extras; their
  declarations and comments are preserved. Includes, URLs, editable
  installations, duplicate requirements and unsupported specifications need
  manual review. Compatibility warnings still require strong confirmation.
- Provide the installation's explicit `/api/status/` URL. Local HTTP without
  credentials or HTTPS with normal certificate validation is supported. A
  required Authorization header is supplied in memory, never in the recovery
  record or audit messages.

The caller supplies a fresh plan builder and the explicit approval, including
the plan fingerprint and acknowledgement of uncertain compatibility. The
executor verifies that the service and upgrade environments refer to the same
database, media and configured plugins, and that the selected base Python will
survive the official script's virtualenv rebuild. It does not install or
upgrade system Python, PostgreSQL, Redis or Nginx.

## Dependency review before downtime

Every executable plan reviews the exact target core requirements, configured
plugin pins and supported local declarations for each stage. Target Git requirements are read from private
temporary storage without checking out the live installation. The plan shows
resolved package version changes, conflicts and uncertainty, and binds the
review to its fingerprint. For NetBox 4.7 and later it also checks PostgreSQL
`ltree` usability and, when needed, whether the core migration can create it.

The review links the official NetBox notes for the installed, intervening and
target minor series. Read the changes after the installed patch through the
target, including relevant changes to API clients, scripts and plugins.

A confirmed dependency conflict or incomplete dependency resolution blocks
execution. An uncertain plugin compatibility declaration can still require
explicit additional approval. Recalculate the plan after resolving blockers.
Under the shared operation lock the executor rebuilds the plan, checks the
fingerprint and prepares the approved offline wheel sets before downtime.
Source builds are restricted to the official core `psycopg[c]` dependency
and the exact known `python-ldap` version when LDAP is explicitly declared.
The LDAP wheel is built in a temporary unprivileged systemd unit with bounded
runtime and restricted filesystem access. Existing compiler, Python and
library development dependencies are required; netbox-ops does not install
them. Arbitrary source-only packages remain unsupported.

### PostgreSQL ltree

If discovery finds missing extension files, it shows the running PostgreSQL
version when the existing catalogue observations agree. Ask the DBA to check
the provider of `ltree.control` for that server and verify or restore the files.
For PostgreSQL 16, conditional examples include Ubuntu 24.04's
[`postgresql-16`](https://packages.ubuntu.com/noble/all/postgresql-16/filelist),
[PGDG's EL9 `postgresql16-contrib`](https://download.postgresql.org/pub/repos/yum/16/redhat/rhel-9-x86_64/)
and [RHEL 9 AppStream's `postgresql-contrib`](https://docs.redhat.com/en-us/documentation/red_hat_enterprise_linux/9/html/package_manifest/repositories)
for PostgreSQL 16. The application cannot identify the server's package
origin from this probe. A missing file does not establish that a package is
uninstalled. D Details retains the service and migration observations. After
the DBA resolves the file issue, enter the dashboard and use F5 Rediscover.

Target discovery lazily runs the existing read-only database/runtime probe once
per discovery context when a reviewed target requires ltree. It distinguishes
installed and usable, available for native migration, missing extension files,
permissions, unusable schema/type, identity mismatch and unverified results.
Rediscover repeats the probe. Preliminary evidence cannot authorize creation;
validation, approval and execution-time checks remain independent.

For NetBox 4.7 and later, the plan checks the extension in the verified
database, service and migration contexts. It distinguishes installed/usable,
available/installable, missing extension files, insufficient permissions,
unusable schema/type and mismatched or unverified connections. The normal
path lets the upstream migration create the extension when the migration
role can do so. An installed and usable extension needs no additional
creation privileges. Plugin-only upgrades require it to be installed and
usable. Execution verifies usability before restarting writers. See the
[NetBox database permissions guidance](https://netboxlabs.com/docs/netbox/installation/upgrading/#verify-database-permissions).

For a supported local database where the migration role cannot create the
extension, preview the narrow administrative action:

```sh
netbox-ops upgrade ltree
```

Only a review with a verified local administrative connection and a safe
public schema offers an installation fingerprint. Review the exact target,
backup location and evidence before repeating the command with
`--install --approve-ltree <fingerprint>` (replace the placeholder with the
complete displayed value). The TUI offers the same contextual action with
the literal `INSTALL LTREE` confirmation. Under the operation lock, the
action rejects stale approval or pending recovery, creates and verifies a
database backup, rechecks the identity and executes only the guarded
extension creation transaction. No service restart or role changes are
performed by this separate action. Recalculate the upgrade plan afterward.

For an unverified or remote administrative connection, insufficient privileges, or an unusable existing
extension, ask the DBA to review the evidence; do not drop or move an
extension. netbox-ops never installs OS packages or grants privileges.
After an unsuccessful installation attempt, inspect the reported database
backup and actual extension state before retrying; no automatic rollback
is performed.

## Execution and recovery

When moving from an earlier release across NetBox 4.7.0, allow extra
maintenance time for hierarchy migration, database locks and cache rebuild.
These migrations are effectively irreversible. Recovery requires the verified
pre-upgrade backup and saved configuration because reverting the code leaves
the migrated database in place. See the
[NetBox 4.7 release notes](https://netboxlabs.com/docs/netbox/release-notes/version-4.7).

The executor holds the shared operation lock, creates a persistent pending
marker and stops only NetBox writers. It captures and verifies a combined
database/media backup before changing the checkout, and stores the local
configuration, plugin requirements, old Git revision and exact stage commits
in a private `pre-upgrade-*` directory under the configured backup directory.
Recovery directories are root:root 0700; files are root:root 0600. They are
separate from the ordinary backup listing.

Each target and required intermediate release is fetched from the official
remote and checked against its pinned commit before downtime. During maintenance,
each stage is checked out without forcing or overwriting ignored files and
processed by the official NetBox upgrade script. The
executor checks Django, migrations and plugin packages before moving to the
next stage. Writers stay stopped across intermediate stages. The final start
must pass service checks and the NetBox HTTP status, plugin and RQ worker
checks before the pending marker is removed.

If a step fails, the operation stops and reports the phase and recovery
directory, if available. Check the NetBox service state and the audit log
(`/var/log/netbox-ops/operations.log`) before taking further action. Inspect
`recovery.json` and verify the combined archive before relying on it. The
original checkout revision and saved requirements are recovery evidence, not
a database rollback. Once migrations may have run, recovering only the Git
checkout or Python environment is unsafe.

A pending marker at `/var/lib/netbox-ops/upgrade.pending` blocks another
upgrade and ordinary start/restart actions for NetBox writers until an
administrator has investigated and safely resolved the interrupted operation.
Pin changes and uninstall are blocked. A restore while recovery is pending
requires both writers already stopped and does not start them or clear the
marker. The executor's controlled final start is a separate path. Do not remove
the marker simply to retry. The executor never automatically restores the
database or claims a successful rollback (#63).

Managed upgrade subprocesses run in separate process groups. On timeout or
catchable interruption the executor requests termination, escalates to SIGKILL
and verifies that live group members are gone before releasing its lock.
SIGINT and SIGTERM are handled cooperatively, not as a guarantee of immediate
cancellation. A process stuck in uninterruptible kernel sleep can prolong the
wait; detached descendants, SIGKILL of the controlling process, host crashes
and power loss are not covered by a complete cleanup guarantee. Inspect the
actual process and service state before manual recovery. Failure diagnostics
identify a reviewed command, exit status or timeout when known, stage and
recovery location; arbitrary command output, arguments and credentials are
not logged.


## Plugin-only upgrades

`execute_plugin_upgrade` uses the same approved-plan, maintenance, backup and
recovery workflow without fetching a NetBox release or changing the Git revision.
The planner offers the newest stable plugin release or an explicit alternative;
only selected packages receive new pins.

The backend supports ordinary PyPI names and exact versions (including
extras). Resolve ambiguous local requirements, duplicate entries and
unpinned unselected configured plugins before execution. All enabled plugins
must map to installed distributions. Non-plugin declarations and comments
are preserved byte-for-byte. Installed core dependency versions must match
the current NetBox release requirements.

Before downtime the resolver checks all local declarations with exact core
and plugin pins using NetBox's current Python. It prefers installed bare
package versions when feasible, reports required changes and binds approved
resolved versions to temporary execution constraints. It then prepares and
verifies the offline wheel set. Dependency conflicts and incomplete
resolution block execution.

Once the verified backup is captured, the executor atomically writes the
approved pins and installs the reviewed dependency set from the prepared
wheelhouse in the existing NetBox virtualenv. Unlike the NetBox version upgrade script, this does not
rebuild the entire virtualenv. It runs pip's dependency check and verifies
installed package versions before applying Django migrations and collecting
static files. Only NetBox services are started afterward. The final HTTP status
must match the locally loaded plugin registry and unchanged NetBox release.

If installation, migrations, static collection or validation fails, retain the
recovery point and pending marker; do not restart writers automatically or
assume restoring the old requirements is sufficient after database migrations.


### Automatic service credentials

For NetBox and PostgreSQL on the same host, leave
`upgrade.migration_environment` absent. NetBox can load its credentials
internally or receive them from systemd. The default works for NetBox,
plugin-only and combined upgrades. No binding key or second password file
is required.

The read-only probes use the effective environments of `netbox` and
`netbox-rq`. Only nonempty `NETBOX_DB_PASSWORD`, `NETBOX_SECRET_KEY` and
`NETBOX_REDIS_PASSWORD` are selected for migration commands. Both services
must agree. Before maintenance, netbox-ops verifies that the resolved
systemd settings (including EnvironmentFile and drop-ins) supply those
same values with the services stopped. If they differ, reconcile the units
and their running environments, then rediscover. Exporting a password in
the operator's shell does not supply it to migrations.

Values stay in memory for the operation. The pinned upstream script reads
them through anonymous input and exports them only for its
`python3 netbox/manage.py` calls. Dependency tools and the documentation
builder run without them. Keep NetBox and plugin code trusted. Database
identity, ltree, backup and approval checks still apply.

### Optional migration credentials

For a separate migration source, explicitly configuring
`upgrade.migration_environment` overrides automatic selection and limits
upgrades to plugins. Core and combined upgrades remain blocked with this
override. The separate [ltree review](#postgresql-ltree) still requires
explicit approval for installation.

1. Identify which variables the NetBox configuration reads during migrations.
   Keep the service environment working independently. You can reuse a
   compatible systemd EnvironmentFile or maintain a dedicated source.
   With this override netbox-ops does not copy service or caller variables, create the source,
   change its permissions or configure the services.
2. Add the following reference to the existing root-managed
   `/etc/netbox-ops/config.json`, preserving other settings. Replace the
   illustrative absolute path and allow only the names your installation
   needs. Keep values out of the JSON.

   ```json
   {
     "upgrade": {
       "migration_environment": {
         "file": "/etc/netbox/migration.env",
         "allow": ["NETBOX_DB_PASSWORD"]
       }
     }
   }
   ```

   The supported names are `NETBOX_DB_PASSWORD`, `NETBOX_SECRET_KEY` and
   `NETBOX_REDIS_PASSWORD`. Each selected name must occur once with a nonempty
   value. Other credentials may remain internal. Only selected values go to
   the required application processes. Keep NetBox and plugin code trusted
   because their child processes can inherit those values.
3. As root, run `netbox-ops upgrade environment init` once after configuring
   the policy. For a custom configuration, use the same `--config PATH`
   before `upgrade` on every command. This creates a private 32-byte binding
   key at `/var/lib/netbox-ops/migration-environment.key`. A valid existing key
   is retained. An invalid key blocks setup. Read-only review never creates it.

The source and key must be regular files owned by root with mode `0400` or
`0600`. Use root-owned directories throughout, without group or other write
access, symlinks or `..` components. The source accepts a restricted literal
EnvironmentFile syntax.

- Use UTF-8 with LF line endings, at most 65,536 bytes, 128 declarations
  and 8,192 bytes per value. Blank lines and whole-line comments beginning
  with `#` or `;` are allowed.
- Use one `NAME=value` per line. Names match `[A-Za-z_][A-Za-z0-9_]{0,127}`.
  All declarations must be valid and unique, including unselected names.
- Unquoted values cannot contain whitespace or quotes. Enclose values with
  spaces in matching single or double quotes without the enclosing quote
  inside the value. No backslashes, control characters, escapes or continuations are
  supported. There is no shell evaluation or variable expansion.

Review the plugin plan again after changing the policy, selected values or
key. Approval binds the credential revision to the reviewed configuration,
database and interpreter. The executor rechecks them under the operation
lock before downtime and during maintenance. For NetBox 4.7 and later,
plugin-only execution requires usable ltree on the verified database.
Resolve missing variables or authentication failures before drawing
conclusions about the extension.

Back up and recover the external source and binding key separately under
root-only protection. The upgrade recovery point excludes both. Coordinate
rotation with the services and database. If a change interrupts maintenance,
preserve the pending marker and [inspect recovery](#execution-and-recovery)
before restarting writers. Verify current credentials independently.
netbox-ops does not roll them back automatically.

## Combined upgrades

`execute_combined_upgrade` uses one approved plan, one operation lock, one
verified recovery point and one maintenance window. It pins the official Git
commits and resolves the exact core and local package requirements of every
required NetBox release before downtime.

Intermediate releases retain the original plugin pins. The final release
receives the selected plugin pins after checkout, before the official
`upgrade.sh` runs. Unselected requirements are preserved, and exact package
constraints are passed to the script to prevent dependency resolution from
silently changing approved versions. The combined backend uses the existing
Python runtime and requires wheels for installation. Before maintenance it
prepares one complete wheel set per stage, including pip and wheel, in a
private temporary directory. Source-build exceptions are restricted to
`psycopg-c` when required by the official core pin `psycopg[c]`, and the exact
known `python-ldap` version for explicitly declared LDAP. Existing C compiler,
Python headers and the respective PostgreSQL/LDAP client development files
are required; netbox-ops does not install system build dependencies. Both upstream
installation calls use only that local wheel set, so an unavailable package
fails before service interruption and dependency versions cannot change
between preflight and installation. Temporary wheels are removed on exit.

Before maintenance the refreshed plan verifies compatibility for each stage's
exact versions. Before each stage the executor verifies the live PostgreSQL
and Redis prerequisites and reruns dependency resolution using prepared
artifacts. A new conflict or newly unverified requirement stops
the operation. Each completed stage must pass dependency, package-version,
Django migration and plugin registry checks. The writers remain stopped
between stages; HTTP and worker health are verified after the final start.

Recovery metadata contains the planned Git revisions and plugin versions for
each stage. Failure reports include the number and release of the last
validated stage, if any. Review the pending marker, audit log and recovery
record before performing manual recovery. A failed stage may already have
applied migrations; there is no automatic full rollback.


## CLI and terminal interface

Upgrade NetBox starts with read-only discovery. A full bar means all phases
finished. Review and Partial identify limitations. Press Enter to open the
editable targets. Failed inventory discovery keeps the reason and retry
controls on screen. The dashboard automatically reassesses each change and
shows the global plan verdict above the selected component.

Press D to inspect the plan. Changed targets appear before issues, even when
the issue affects an unchanged component. Use the arrows and Enter to expand
unchanged rows or technical evidence. Page Up/Down scrolls the report. Esc
returns to the selected component. Check release coverage here for newer
versions, incomplete catalogues and per-component diagnostics.

Release discovery reports lookup failures separately from empty or unusable
tag data. Installed versions can still be shown when inventory is trustworthy.
Check Git access when the lookup fails, and press F5 to request a fresh
catalogue. A failed lookup leaves release availability unknown.

The dashboard first assesses the selected NetBox release and its intrinsic prerequisites. Plugins remain not assessed (muted `-`) while the core assessment is pending, uncertain or conflicting; their selected targets are retained. Individual plugin conflicts and staged/shared dependency findings contribute to preliminary overall plan feasibility, not to intrinsic core status. A core OK is not a statement that the plan is executable. Exact validation, approval, revalidation, backup and recovery checks are unchanged.

The preliminary dashboard checks for a common Python version for the selected
NetBox and plugin releases at each applicable stage. Intermediate stages use
the installed plugin versions until the final pin change. The dashboard
distinguishes a match with the installed Python, a match only with another
Python version, a verified conflict, and incomplete evidence, including when
the assessment reaches its evaluation limit.
For plugin-only changes, the unchanged running combination is the baseline.
If an alternative Python is needed, its assessment also includes unchanged
configured plugins. A plugin's individual OK covers that release alone.

The alternative version is an example that satisfies the reviewed version
ranges. Use D for stage findings and next actions. Review and execute checks the selected
targets with the installed interpreter and reviews their dependencies.

A Git worktree blocker can coexist with a verified installed inventory. The
dashboard and `upgrade inspect` show the verified NetBox, Python and configured
plugin versions they can establish safely. They also show a bounded list and
count of tracked changes and unrecognized untracked paths. Review each finding
manually. Move confirmed configuration backups such as `configuration.py.bak`
and timestamped variants to protected storage outside the checkout. Then press
F5 or rerun `upgrade inspect`. netbox-ops leaves local files untouched.

While the worktree is blocked, target selection is preliminary. With a complete
local inventory, the dashboard compares the PostgreSQL version from the
configured local database and the installed Redis binary version with each
stage's numeric requirements. OK or Not OK describes only the displayed
comparison. Unknown means the comparison could not be made. The binary
cannot identify the running Redis Tasks or Cache servers.
When the selected target requires ltree, the dashboard also reads the ltree
catalogue of that database. With `upgrade inspect`, this check applies to the
installed release. These observations leave the NetBox PostgreSQL and Redis
connections and service and migration roles unverified. A failed independent
check is shown as unavailable. Discovery keeps application probes disabled
for every worktree blocker, including an unexpected configuration backup.

Validation, execution, pin review and ltree review require a strict local
inspection. A refresh clears any prior review, reads the observations again
and keeps target selections that are still valid. Configuration, Python or
plugin inventory failures have separate diagnostics. `upgrade inspect` can
succeed with a complete local inventory and an explicit worktree blocker.
Partial or failed inventory returns a nonzero exit status.

Choose Review and execute to validate the current selection. If validation
cannot verify the selected tag or a required intermediate release, the
dashboard retains your target and clears the previous plan. Use D to see
the reason and next action. Review the target or upgrade guide for confirmed
path blockers. For a failed catalogue lookup, refresh or retry Review and
execute. A fresh exact plan is required before review
and execution. Unchanged rows are neutral when no changes are
planned and no real conflict is known; this does not verify compatibility. An edited
selection invalidates the previous plan. Execution requires the literal
`UPGRADE` confirmation and, for uncertain plans, a second `UNCERTAIN`
confirmation. The API authorization header is optional and entered without echo.

The CLI previews a plan without changing the installation:

```sh
netbox-ops upgrade inspect
netbox-ops upgrade versions example-plugin
netbox-ops upgrade pins
netbox-ops upgrade netbox --version 4.4.2 --details
netbox-ops upgrade plugins --plugin example-plugin==2.0.0
netbox-ops upgrade stack --netbox-version 4.4.2 --plugin example-plugin
```

Use `--all` for plugins or `--plugins all` for a combined plan to select
only installed packages reliably mapped to configured `PLUGINS` modules.
The mapping uses installed distribution metadata (`top_level.txt` or wheel
`RECORD`), not package names or local requirement declarations. Missing or
ambiguous metadata needs manual review. Additional local declarations remain
unchanged and are included in dependency review; they are not pin-management
or plugin upgrade targets. Repeat `--plugin` to select multiple packages. Omitting a plugin version selects its latest
stable release. Review the resulting versions and warnings, not just the
requested selection. Published alternatives are candidates, not verified
NetBox compatibility. Choose a version and recalculate the plan.

Use `upgrade pins --plugin example-plugin` or `upgrade pins --all` to review
exact proposed corrections. To write the displayed corrections, repeat the
same selection with `--apply --approve-pins <fingerprint>`. The TUI offers
pin selection, exact before/after review and a literal `PIN` confirmation.
Pin review alone never writes a file; a stale review is rejected under the
operation lock. Recalculate the upgrade plan after applying pins.

If a local requirement also appears in the core requirements of a target
release, the plan shows the local declaration and exact core pin for that
stage. Bare non-plugin names, extras and identical exact non-plugin pins
are resolved together with the core pin. No non-plugin declaration or comment
is edited or removed automatically. Review whether a declaration is still
needed before a later upgrade changes the core version. Conflicting exact
pins, configured-plugin overlaps and unsupported declarations block execution
until resolved manually or a compatible target is chosen.
Independent prerequisite checks (including PostgreSQL ltree) still run
when the resolver cannot safely run; the plan explicitly reports skipped
dependency resolution. Every stage must pass before approval.

To execute, repeat the same preview command with `--execute`,
`--approve-plan <fingerprint>` (copy the complete displayed fingerprint)
and `--health-url https://netbox.example/api/status/`. Add
`--accept-unknowns` only after reviewing uncertain compatibility. The
fingerprint must match the freshly generated plan; a changed plan requires
a new review. Use `--prompt-authorization` if API authentication is needed.
Never place credentials in the URL or command arguments.

Progress counts validated stages, not estimated time or downloaded bytes.
A successful execution displays the recovery directory. On failure, consult
the safe diagnostic, audit log and recovery record before taking further action.
See the disposable VM validation below.


## Disposable VM validation

The `VM E2E - NetBox upgrades` workflow reuses the pinned, checksum-verified
Ubuntu 24.04 baseline. This is not full upgrade validation on Rocky Linux;
Rocky Linux 9 is covered separately by PostgreSQL integration tests. Each matrix job creates an independent QCOW2 overlay and a
fresh database with a real upstream Git release; it never downgrades the
baseline database or publishes a new image.

The scenarios cover NetBox 4.7.2 to 4.7.3, NetBox Inventory 2.7.0 to 2.7.1
without a NetBox change, a combined upgrade, a cross-minor upgrade from
4.4.10 to 4.7.3 with reorder-rack 1.1.4 to 1.1.5 and preserved bare LDAP/local
requirements, and an injected final health validation failure after real
migrations. The cross-minor case verifies denied migration permissions,
explicit local administrative ltree installation and native migration creation
on a disposable database. LDAP import is verified, not login against a real
directory. Required intermediate stages remain covered by unit tests using
hypothetical reviewed major boundaries until a supported real transition
is available.

Each case rejects a wrong plan fingerprint before downtime, verifies the
protected combined archive and recovery metadata, and checks real database
and media fixtures, Git revision, configuration integrity and unchanged
PostgreSQL, Redis and Nginx service start timestamps. Success requires the
expected NetBox status and RQ workers; the failure scenario instead requires
stopped writers, a pending marker and a recovery diagnostic. Failure injection
is confined to the test process; no production failure switch exists.

The workflow runs on relevant pull requests to `main`, on pushes to `main`
that change its definition, the package version or the CI routing policy,
or through manual dispatch
once the workflow exists on the default branch.
Never run the guest fixture on an ordinary host. The script requires the
explicit CI marker and QEMU/KVM virtualization, and the host harness checks
the unchanged baseline hash.

### Documentary plugin upgrade paths

Target compatibility and upgrade-path evidence answer different questions.
A compatible target can still have a documented sequencing requirement or a
known transition problem. The Upgrade NetBox dashboard shows the path status
in the component details. **D** shows the paths for all affected plugins and
**Enter** expands the evidence. Validation review and the CLI preview display the
same findings for the exact versions under review. Use CLI `--details` for the
observed Python, configured plugin modules and the list of notes inspected.
Dashboard **F5 Rediscover** repeats both the observations and the documentary review.
A neutral unchanged selection needs no documentary requests. A reviewed rule
can apply to an unchanged plugin when the NetBox version changes.

The reviewed catalogue covers specific IP Fabric, NetBox DNS and NetBox ACLs
transitions. Each entry identifies its upstream source and review date.
“Required ordering” means the publisher explicitly calls for that sequence in
the stated release range. Treat the direct transition as unendorsed and review
compatible version choices and separate operations before revalidating each
selection. A recommendation has weaker force. Check the stated conditions
before applying any conditional guidance. A known risk describes the affected
release. This view does not construct an executable sequence or change the
existing plan, fingerprint or approval rules.

The general review accepts exact installed and target PyPI release metadata
that identify the same supported publisher GitHub repository. It inspects
relevant published release notes within the first eight GitHub release
records and checks the exact target tag when it is absent from that page. It
reports exact release references and uses the text only to flag
notes for review. It does not interpret text matches as requirements, inspect
mutable default-branch files, or run upstream commands. Other repository
layouts and older notes may be outside the review. An unavailable source,
conflicting identity or incomplete response is reported explicitly. “No
signal” describes only the notes examined and gives no assurance of a
successful migration.

A review makes at most six HTTPS requests across all affected packages and
reads up to 96 KiB per response and 384 KiB per review (plus one byte for
oversize detection). It uses a nine-second shared deadline checked between
reads and a socket timeout of at most three seconds for each request. An
in-flight I/O may finish after a cancellation or deadline. Redirects are
rejected. There are no automatic network retries. At most 24 successful or
partially inspected transitions are cached per inventory for five minutes.
Failed retrievals are eligible for a later review, and F5 clears the cache.
The dashboard does not request path evidence for each picker candidate.

### Static plugin migration continuity

The same advisory also compares migration declarations for configured plugins
whose selected release differs from the observed installed release. The
comparison uses the published artifacts for those exact version numbers. It
does not verify that locally installed code matches the published wheel.
Compatibility, plan readiness and existing approval remain independent.
In compact validated views, a material finding appears with readiness and
the next action. When there is a blocker, the summary retains the blocker
and points to **D** for the paths. Expanded details and the pre-approval view retain
the exact findings and provenance. The CLI shows the results with the
existing preview and fingerprint.

The static review accepts a single non-yanked universal `py3-none-any`
wheel for each release. It verifies the canonical PyPI metadata, a fixed
HTTPS file origin without redirects, the exact size and SHA-256, the
wheel's internal distribution name and version, and a conventional,
literal `PluginConfig` name and Django label. The source and digest
appear in the advisory. Unsupported formats, ambiguous releases and
unsupported layouts yield incomplete or unknown coverage. No wheel is
installed or extracted to disk. Migration and configuration source is
read as inert text and bounded Python syntax.

The comparison recognizes literal dependencies and squash replacements,
unavailable same-app predecessors, removed migrations, changed
predecessors and new `RunPython` or `RunSQL` markers. Cross-app and
symbolic dependencies, reverse-order directives and dynamic declarations limit coverage. Missing
originals in a squash can matter for a partly applied chain. Check the
applied history and upstream guidance before deciding whether separate
operations are appropriate. The advisory leaves the selected versions
and execution stages as the operator selected them. A documented
candidate, when one applies, comes from a reviewed upstream rule.
The presence of a squash or a filename does not establish a bridge.

Applied migration history is reported as unknown. The existing database
probe loads Django settings, and the administrative probe uses a different
role. Neither establishes the verified read-only application connection
required for this advisory without loading application code. The comparison
therefore uses static evidence only, and the absence of an observed
structural gap does not certify a direct upgrade or its data semantics.

Static retrieval has a separate shared budget per assessment: six
requests, 96 KiB per new metadata response, 2 MiB per wheel and 5 MiB
received in total, plus an oversize-detection byte. A nine-second deadline
is checked between reads and parsing operations, with at most a
three-second socket timeout and no in-assessment retry. An in-flight
operation can finish after cancellation or the deadline. The scanner
accepts single-disk ZIP records without archive comments, at most 1,024 entries
and 12 MiB of advertised uncompressed data per wheel. It rejects unsafe or
duplicate paths, links, nested archive filenames, encryption and compression
other than stored or deflate. Paths are limited to 240 characters and
24 components. It reads at most 100 migration files per wheel and 64 KiB
per source or metadata member. Across the assessment it reads at most
240 members and 1 MiB of uncompressed content. Syntax is limited to 3,200
nodes and depth 40 per file, 30,000 total nodes and 100 literal references
per declaration. The inventory cache retains at most 12 inspected artifacts
for five minutes. Failed retrievals can be retried on a subsequent review.
Dashboard **F5** replaces the cache and invalidates the displayed review
while preserving still-valid target choices.
