# Terminal UI conventions

Use the existing curses frame, styles and keyboard handling. Keep the screen
usable over SSH (minimum 50 columns by 16 rows), after resize, in both
catalogues, and without colour. The upgrade views are the first application;
other views should adopt these conventions incrementally, not via a rewrite.

## Layout and interaction

- Header: product/version/language and operation title. Footer: contextual
  keyboard hints. Keep separators and headings consistent with Services and
  Backups.
- Keep a bounded overview above the scrollable action list. Show the installed
  and selected versions and explicit status first. Long lists and diagnostics
  belong in the scrollable details view; never silently imply missing checks
  succeeded. Use consistent left alignment and avoid fixed terminal widths.
- Use arrows (or j/k), Home/End and Page Up/Down for navigation, Enter for the
  focused action and Esc to go back. No initial executable focus. Q exits
  read-only navigation; it is not a confirmation token or a way to interrupt
  maintenance. Use the existing literal token confirmation, inline errors
  and cancellation behavior (#164).
- Text carries status, colour only reinforces it. Use neutral colours for data,
  restrained teal for headings/focus/progress, success for genuine OK states,
  amber for uncertainty and red for failures. Preserve meaningful confirmation
  and focus exceptions. Distinguish ready/verified,
  uncertain, blocked and not checked. Compatibility is not authorization.
  Do not offer execution for blocked or absent plans.
- Any target/selection edit or refresh invalidates its review. Review the
  complete plan before requesting approval; execution uses the exact reviewed
  fingerprint and the backend rechecks it under lock. Keep release notes,
  unchanged components, prerequisite evidence, warnings and recovery details
  accessible even when a terminal cannot fit the full overview.
- Progress reports actual phases/completed stages, not a percentage based on
  elapsed time. Display validated completion or failure/recovery guidance.
  Self-upgrade submission is not installation success; show the recorded
  outcome and recovery state on reopening.

Discovery results use a neutral count of observed newer releases and compact
installed-to-newer rows, aligned when space allows and wrapped on narrow
terminals. Qualify incomplete catalogue coverage; availability is not
compatibility. Equivalent successfully completed progress tasks use OK in
both languages. Service names, component versions and backup archive paths
are ordinary data, including self-upgrade's installed and selected versions.
Use the semantic status colour on service state markers/labels, not the
whole service name. Active progress bars use the existing teal progress
role; completed task markers remain OK/success. Preserve the special target
status-cell colour, selection, chart legends and literal confirmation tokens.

## Confirmation and input panels

Use the same top-aligned content-sized panel for service and backup
confirmation, upgrade/self-upgrade approval, pin review and URL/credential
input. Keep the exact challenge in bold teal (bold in monochrome), the field
and local validation message together. Preserve literal case-sensitive tokens,
masked credentials, cancellation and the existing operation gates.
Wrap complete summary and target text; scroll the review with arrows or
Page Up/Down while keeping the input visible. Keep the leading warning
visible when it fits, with a compact warning and scrollable full text on
short screens. Resize clamps the review viewport. The normal keyboard footer
remains separate from the input panel.

## Unified NetBox and plugin upgrades

The main Upgrade NetBox entry opens a version-target dashboard. NetBox and
reliably mapped configured plugins are the only rows. Runtime and database
versions are prerequisites in details; self-upgrade remains separate.

```text
NETBOX-OPS                    v0.6.1 EN
Upgrade management
PLANNED CHANGES
Core                 CURRENT    TARGET     STATUS
  NetBox             4.4.9      *4.7.6     OK

Plugins
  example-plugin     1.0.0      *2.0.0     Warning
Components: 2 | Changes: 2
UPGRADE OPERATIONS
[Suggest targets] [Reset targets] [Validate plan] [Rediscover]
 Review and execute
COMPONENT DETAILS                 UPGRADE PLAN
example-plugin                    Plan: Not checked
1.0.0 -> 2.0.0                   NetBox: 4.4.9 -> 4.7.6
Warning                           Stages: ?
Q Quit | Esc Back | Enter Open | Tab Actions | D Plan details | E Evidence | P Pins | F5 Rediscover
```

The aligned table sizes columns to content and groups Core and Plugins without
selectable group headings. On short screens, the current group remains visible
above the scroll window. Counts and operations follow the visible rows. Use the Services/Backups
frame-background operation bar and separators, sharing separator rows with
headings on short terminals. Enabled actions have brackets; a disabled
focused action keeps its muted label and a distinct focus marker. D summarizes the plan. E retains prerequisite reasons and stage evidence.
An asterisk marks a changed target, not a checkbox. The target cell uses the
same semantic colour as its status; component names and current versions stay
neutral. In monochrome, text and focus remain explicit. Move with arrows/j/k,
Home/End and Page Up/Down. Enter opens the version picker, D opens the scrollable plan overview, E opens complete technical evidence (including the fingerprint),
P reviews local pins, and Tab or Shift+Tab switches between rows and actions.
The plan overview prioritizes readiness, blockers and required actions ahead of
warnings and stage validation. A contextual Correct plugin pins action appears only for
correctable diagnostics. Unrun checks never appear as passed. On compact
screens the readiness is retained in the overview and D provides scrollable
untruncated reasons; the full execution review and approval are unchanged.

The version picker opens with Keep installed version first, followed by all
eligible discovered releases in descending order. It uses the available screen
height and continuous navigation; Page Up/Down moves by the visible viewport.
The NetBox row reports intrinsic release, path and runtime evidence only. Dependent plugin rows are deferred with a muted `-` until that core assessment is OK; details explain the deferral. Shared Python constraints, intermediate-stage plugin requirements and inventory findings belong to overall preliminary plan feasibility, not the core row. Changing the core or refreshing inventory invalidates dependent findings; plugin-only edits preserve the accepted core while reassessing affected targets. The exact plan review remains authoritative, and preliminary status does not authorize or prevent execution independently of that review.

Listing and preliminary compatibility assessment run separately in one
read-only worker. The focused version gets priority within its batch. A pending
focused row gets its own bounded continuation requests while lookups make
progress, up to three requests. If assessment remains incomplete or a lookup
failed, the picker offers F5 to retry. Recent completed
findings are reused for the same target context. Navigation remains available
while checking. Only the version cell highlights focus, and status colours
retain their meaning. Notes show the available compatibility evidence.
The installed plugin is assessed against the selected NetBox target too.
Plugin evidence includes conventional exact-tag compatibility tables and,
where publisher repository/package/module identity and a literal exported
PluginConfig can be mapped, explicit runtime minimum/maximum NetBox versions.
Out-of-range documentation is a warning; a recognized runtime gate or
declared dependency conflict blocks the target. Tagged README tables are a
fallback only; remote source is parsed, never imported or executed. If the
publisher link is missing or stale, a bounded static fallback can check a
small universal wheel and matching source distribution from the exact PyPI
release. Both must match the published SHA256 digests and agree on the literal
runtime limits. Downloads use the fixed PyPI file host without redirects; no
installation, build hooks or on-disk archive extraction is performed. Other
artifact layouts, missing, ambiguous or dynamic declarations remain uncertain. The core-aware dependency
resolver and execution-time review remain mandatory.
D opens complete evidence, F5 refreshes the picker listing and retries
assessments within the inventory session, Enter selects and Esc cancels.
Dashboard F5 Rediscover reads the inventory and official NetBox releases again. The
footer lists the shortcuts available in the current state. Cancellation may wait for a bounded in-flight lookup
to finish before reusing the model. Discovery failure still permits retaining
the installed version. Incomplete evidence is not approval.
The picker keeps short reason categories in Notes and shows the focused
version's reasons and actions in Component Details. D Details exposes full
evidence when the panel cannot show all findings.

Ordinary re-entry during the same TUI process reuses the accepted preliminary
snapshot and selected targets. Completed discovery awaiting review still
requires Enter. Leaving the dashboard discards exact validation and approval.
Canceled work never becomes a reusable result. A relevant mutation attempt
or a detectable change to the config or installation binding requires
Rediscover. This does not monitor external changes; exact validation and
locked execution-time checks remain authoritative.

Upgrade NetBox starts with read-only discovery. Count settled phases separately
from coverage. A finished partial result can show 3/3 with a warning and Partial
task label. A failed, cancelled, pending or unrun phase gets no completion credit.
Backups keep the counts supplied by the backup worker.

Lead discovery results with the blocker and remedy. Group local observations
under a shared scope note and keep catalogue coverage beside the release list.
In D, pair each local observation with the corresponding NetBox requirement
and check status. In E, retain stage, source and role context, including
overall findings when a plugin has focus. Leave operational remedies in D.
Show refresh keys only where they work. Read-only reports use the scroll and
Back footer, including discovery and picker details.

D expands the current discovery result or picker selection. On the dashboard,
D shows plan readiness, the primary blocker and next action, changes, requirements
and coverage gaps. E shows focused evidence, distinct overall findings and the
exact validated summary when available. Both reports use the normal scroll and
Back footer. Enter returns to the dashboard with focus intact. Keep local backup
database observations and Redis binary versions explicitly scoped alongside the
requirements. Neither establishes NetBox connectivity or role privileges.
Separate report sections with whitespace, indent their contents, and keep each
local observation and its stage requirements beneath the corresponding
component label. Preserve child indentation on wrapping at narrow widths.
Use bold headings in the result and read-only reports, including expanded
discovery. On small screens prioritise the D and Enter labels over extra
scroll hints. Show incomplete coverage before newer releases. Keep each
catalogue diagnostic with the affected component, even when errors match.

In D, lead with readiness and required actions. In E, show the blocking
inventory before the focused checks. Colour the bracketed status separately
from versions and requirements. A status on a NetBox stage describes that
application check. The backup database and local Redis binary cannot establish
the application's database identity or live Tasks and Cache endpoints.
Keep the exact plan summary and fingerprint intact. Unrelated acknowledgement
views retain their existing layout.

Enter on a usable discovery result opens the planned changes dashboard. Operations
stay immediately below the scrollable target table. Reserve rows for overall
readiness, the primary reason and the footer before expanding the table.
Use side-by-side component and plan panels on wider screens; use a compact
plan summary on narrow or short screens. D/E expose complete evidence. Exact
validation runs in the existing read-only worker while retaining the dashboard;
execution stays disabled until the matching plan has been accepted. For an
actual offline curses capture (synthetic plan, no live installation), run
`python -m tests.upgrade.terminal_dashboard_capture /tmp/dashboard.json en`
in a terminal from the repository root; use `pt` and `NO_COLOR=1` as needed.
The regression suite captures 50x16, 80x24, 120x30, 160x45 and 240x60, including resize.
On wide terminals, use roughly 60/40 aligned component and plan panels, with
content-sized prerequisite names and neutral installed/required values. Colour
only prerequisite status markers and text. Show the focused component/version in neutral text and the primary reason.
Avoid repeating the global NetBox version in the plugin summary. Reserve the
global readiness, change counts and
most relevant blocker or next action independently of focus. Keep counters
separate from hints; D/E retain full plan and evidence, including on compact
terminals. Wrap long reasons and requirements within the visible detail area.
Dynamic
pin actions retain focus by identity, never implicitly move focus to execution.
With no changed targets, use neutral Unchanged labels unless there is a real
compatibility, runtime or inventory problem; this is not verification. Raw
evidence stays available on E. Application-owned upgrade diagnostics render
in EN or PT-PT. Versions, package names, source URLs, configuration paths,
fingerprints, technical fields such as `Requires-Dist` and `search_path`, and
literal confirmation tokens retain their original values. Evidence supplied
without a local diagnostic category is shown as technical data in PT-PT.
The CLI and plan fingerprints retain their existing English text representation.
First entry, explicit rediscovery and suggestions use a separate discovery
progress view with PROGRESS, TASKS / STATUS and RESULT. First entry shows
installed inventory, official releases, and preparation of upgrade suggestions.
Preparation covers suggestion lookup and preliminary assessment. Rediscovery
that retains selected targets shows assessment without suggesting new targets.
Failed or incomplete checks remain visible with F5 where a retry is available.

The initial result lists verified newer stable releases from the official NetBox
tags and PyPI catalogues checked for installed plugins. It identifies incomplete
coverage and marks newer releases verified in a partial catalogue as observed.
Use the arrow keys or Page Up/Page Down to scroll and D for inventory and release
details. Press Enter to review options once the inventory and assessment are
accepted. The dashboard starts with the prepared selection and shows any
target-specific compatibility findings, with full evidence on D and E. Esc
returns to the menu. Local target edits and reset retain the dashboard.
A failed inventory refresh invalidates the previous review and hides stale rows.
When safe local inventory is available with Git worktree blockers, the result
shows the blockers and manual actions and allows read-only target selection.
Keep the blocked readiness and the full diagnostic available through D and E.
Validation, execution, pin review and ltree review require fresh strict
inspection. F5 clears the prior review and retains valid target selections.
The worker uses the
existing bounded requests and cooperative cancellation on exit, not forced
termination of a running external command.
Initial suggestions and reassessment run in a single bounded read-only worker;
while it runs, changes and execution are disabled. Suggest continues a partial
search or explicitly recomputes plugin targets without changing NetBox.
Reset restores installed versions; rediscovery preserves valid intent and clears
review. Full validation derives the exact changed pins and existing operation.
A failed local requirements check names the affected package, declaration,
installed version, stage, reason and next action in both CLI and TUI.
Use the contextual Correct plugin pins dashboard action for correctable exact
pins, or the existing P shortcut for manual pin review. D remains a read-only
plan overview; Enter activates only the focused dashboard action. Corrections
are restricted to reliably mapped configured plugins. Non-plugin local
declarations (including bare names, exact pins, extras and comments) remain
unchanged. Resolve supported declarations together with exact core and plugin
pins, preferring installed bare-package versions when feasible. Review all
resolved version changes before approval; bind the full report to temporary
execution constraints, not permanent non-plugin pins. For a declared LDAP
requirement, a known exact python-ldap version may be built in a temporary
unprivileged systemd unit with a private temporary directory. Missing build
prerequisites or an unverified wheel block execution; no arbitrary source
builds or automatic OS package installation are allowed. Conflicting core pins,
ambiguous plugin mapping and complex/unsafe declarations require manual review.
Only explicitly approved plugin pin changes are written under the
existing lock and inventory revalidation; original requirements and their
permissions/hash are retained in a protected pin-recovery directory outside
the NetBox checkout before replacement. A successful correction invalidates
the prior plan, refreshes inventory and rebuilds validation; no package
installation or service action is authorized by pin review.
Only an executable plan matching the current selection enables review and
execution. The existing exact fingerprint, confirmation, revalidation, health
and recovery gates remain unchanged. On narrow terminals use D for full
untruncated details. Q/Esc leave read-only navigation without executing.

## netbox-ops self-upgrade

```text
NETBOX-OPS                     v0.6.1 EN
Upgrade netbox-ops (self-upgrade)
────────────────────────────────────────────────
Installed netbox-ops: 0.6.1
Target release: v0.7.0
Compatible — review required
Required upgrade path: v0.7.0
Last self-upgrade result: No result recorded
────────────────────────────────────────────────
  Select target release
  Release notes and compatibility
  Review selected release
  Last self-upgrade result
  Refresh installed versions and releases
────────────────────────────────────────────────
Q Quit | ↑↓ Select | Enter Open | Esc Back
```

The release picker lists stable releases and their actual compatibility.
A compatible reviewed release may expose Install reviewed next step; unknown,
blocked, absent or recovery-pending targets cannot be installed. Refresh
clears the review. Check pending handoff/transaction and trusted result before
offering installation and again before execution; the backend still owns the
lock, archive verification, fresh plan validation and transactional handoff.
Reopening the view shows the last recorded status, never an inferred success.

## Selection menus

Simple selectors share a content-sized panel, a section heading, a consistent
selection highlight and the standard keyboard footer. They do not arm a
selection until the operator navigates; Enter alone cannot choose a default.
For fixed short menus, show matching numeric shortcuts and the localized
open hint; numbers select an option, never confirm a protected operation.
Keep contextual details next to the menu on wide terminals and stack them on
narrow terminals. Database and media-only backups do not stop NetBox. Media
is a live archive, not an atomic snapshot; combined backups temporarily stop
active NetBox and RQ writers for database/media consistency. None includes
configuration. Restore scope keeps its selected backup and precautionary backup
warning visible and Esc cancels immediately. Other selectors retain their
existing Esc behavior, scrolling and confirmation gates. For real offline
curses captures, run `python -m tests.tui.terminal_selector_capture /tmp/selectors.json en`
in a terminal from the repository root; use `pt` and `NO_COLOR=1` as needed.
The regression suite exercises actual curses at 50x16 and 140x34 without
performing backups or restores.

## Backup task progress

Backup create, restore, verify and delete show planned tasks before starting.
The backend emits explicit pending, running, done, failed, skipped,
not-applicable and not-run states; a later task never implies earlier success.
For combined archives, extraction is required even for database-only restore;
a PostgreSQL dump does not require extraction. Tasks that are not applicable
or skipped do not contribute to the completed/total task counts. Batch file
tasks have distinct identities. Recovery and cleanup tasks are appended only
when attempted. Overall success requires a successful worker result, including
required service restart and cleanup. Legacy progress callbacks retain the
four-argument signature with task-based counters.

Present PROGRESS, TASKS / STATUS and RESULT as separate top-aligned panels.
Keep applicable planned rows stable. Show a muted hollow circle (○) with no
status text before a task starts, and omit non-applicable tasks. Use a filled
circle (●) for observed states. In periodically refreshed backup and discovery
views, only the running marker pulses through local teal colour pairs over
about 2.4 seconds; keep it visible and stop the pulse on completion or failure.
Use static markers with limited colours or monochrome. Synchronous service
callbacks and phase-only execution messages remain static; do not introduce
threads or change operations just for animation. Show Running, OK, Failed,
Skipped and Not run when meaningful; never infer completion. The result panel
has a neutral dash until an outcome exists. Colour reinforces the state,
not the entire row. Wrap long names and result
messages without losing characters. Up/Down and Page Up/Down scroll tasks,
with automatic active-task following until the operator scrolls manually.
After completion, Tab switches between task and result scrolling; a visible
focus marker works without colour. Enter/Esc/Space acknowledges the final
result. Q and other cancellation keys remain disabled while the worker runs.
Resize clamps both viewports and keeps the outcome accessible at 50x16.
Apply the same presentation to planned service actions and upgrade discovery.
Service batches show the applicable service list and observed outcomes;
read-only discovery omits non-applicable phases. Upgrade execution and
self-upgrade report actual phases, without adding fabricated task lists.
Recovery-pending conditions remain explicit; internal states are unchanged.

## Backup inventory counters

Available Backups is a standalone heading. An empty inventory displays only
the empty message, not table headers. The read-only Selected counter follows
Select all in the operation bar and counts marked entries, not keyboard focus.
Backup Storage counts database, media and combined archives once each, with
legacy and unclassified rows only when present. Total comes from the same
in-memory list; the separate disk measurement supplies bytes, not inventory
counts. An inventory refresh failure is reported separately from an empty list.
Use B for full storage and inventory details, including multi-selection size
and restore restrictions, on terminals where the counters do not fit.

## Main dashboard

The platform table uses translated headings and content-sized columns with a
three-cell gap when space permits, compact spacing otherwise, and right-aligned
CPU/RAM values. On narrow terminals, omit Version first, then RAM and CPU;
retain service identity and text state. An ellipsis indicates a version lookup
in progress or a truncated long version; a dash means unavailable. Failed,
inactive and transitioning services have distinct text states, without depending
on colour. Refresh errors replace stale observations.

Use three separate panel backgrounds (Menu, Platform Status, Backup Storage),
with frame-background gaps, no internal border lines, and a shared lower edge
for Menu and Backup Storage when space permits. Keep the live CPU/RAM note
inside Platform Status below the table. The four numeric TUI menu entries are
Services, Backups, Upgrade NetBox, Upgrade netbox-ops; leave one blank row before
the last group (4, L, Q). CLI commands and menu numbering remain unchanged.
Update discovery is available in the corresponding upgrade views.

The storage panel uses the existing disk chart only when its legend fits;
otherwise show compact textual usage/count. When the legend column is wide
enough and the full details fit, place Latest Backup under the legend beside
the chart, separated by one empty row. Size the panel to the taller content.
Otherwise keep the vertical layout or compact B details. The latest local
backup section has aligned Date, Name, Type and Tag fields. It selects the
newest recognized local archive using the same chronological inventory as
backup management. For the selected file only, read a bounded regular JSON
sidecar when available. Prefer its validated timezone-aware creation timestamp
and recognized purpose; otherwise show the filename timestamp or filesystem
modification time explicitly. Imported filenames without managed provenance
have unknown tags. Escape non-ASCII/control characters in untrusted filenames
for unambiguous terminal display. No archive contents are opened or verified.
This is a local observation, not a guarantee of a successful backup or a
complete recovery point.

Refresh every 15 seconds, on F5/R and after returning from backup management.
Clear the snapshot on refresh errors. Wrap long names without truncation on
larger terminals; on compact terminals that cannot fit all fields, display
B (Backup details) to open the full scrollable read-only summary. The menu,
keyboard hints and footer remain accessible at 50x16. No new dependency or
backup/restore behavior change.

If an inventory refresh fails, discard old marks, preview metadata and storage observations. Require a successful refresh and new selection before operating on existing backups; never show stale entries as current or count an unavailable inventory as zero.

### PostgreSQL ltree prerequisite

Show the observed read-only ltree result in component prerequisites during
applicable target discovery; reuse it until inventory refresh. Available but
not installed is a required action, not an OK status. The contextual admin
action remains available only after matching full plan validation.

When Git blocks upgrades, show the reason and count as a blocking status.
Use neutral text for sanitized paths, manual remediation and F5 Rediscover
guidance. Keep these lines scrollable on compact terminals. Label independent
observations with their source, the local backup database or Redis binary,
and show application connection and role checks as unverified. In D and E,
keep each stage's numeric backup database compatibility beside its
application PostgreSQL check and label its backup database scope. A local
catalogue result leaves ltree usability unverified for the NetBox roles.

For NetBox 4.7+ the read-only plan matches the database against the backup target and distinguishes installed/usable, available/installable, missing files, insufficient migration privileges, unusable schema, mismatched runtime and unverified connections. Detailed review shows role, server version, schema and search path without credentials. Native NetBox migrations create the extension when permitted; execution verifies usability before restarting writers. No extension is created by plan review. Unverified peer/OS-user-dependent migration authentication and unresolved prerequisites require DBA review.

When the migration role cannot install ltree, the contextual Install ltree
action is available only for a verified local loopback connection matching the
configured backup database, a peer-authenticated postgres administrator and
a protected public schema. The CLI equivalent is `upgrade ltree` followed by
`upgrade ltree --install --approve-ltree <fingerprint>`. Both require explicit
review, the operation lock, a verified database backup and a fresh identity
check inside the fixed CREATE EXTENSION transaction. Revalidate the upgrade
plan afterwards. Never grant privileges, drop/relocate extensions or restart
services; remote, ambiguous or writable schemas require DBA intervention.
