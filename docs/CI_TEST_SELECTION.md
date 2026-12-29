# CI test selection

The CI selector maps changed paths to the existing unit, PostgreSQL, packaging and three VM suites. It runs the entire selected unittest matrix, not individual tests. It logs each changed path and the mapped suites, then the selected and skipped suites. Normal PRs to `main` and integrated pushes to `main` may use this selector. Unknown paths, shared critical modules, other branches, manual/scheduled events, release workflow calls and invalid comparison data use the full scope. Changes to CI routing policy itself must run the full scope.

Known upgrade and self-upgrade modules are listed explicitly. Review dependencies when adding a module or changing its responsibility; a familiar filename prefix alone is not evidence of safe reduced testing. The CLI, menu definitions and translation runtime affect all VM suites. The NetBox upgrade VM exercises the shared curses interface. TLS certificate handling has dedicated Python tests and no VM scenario.

For English catalog edits, compare the base and HEAD values by key, including additions and removals. TLS keys (`tls_`, `nbo_stage_tls_`) select unit tests while upgrade UI (`ut_`) and optional feature (`optional_`) keys also select the NetBox upgrade VM. The optional feature interface module (`netbox_ops/optional_dependency_ui.py`) selects unit tests and the NetBox upgrade VM, which exercises the shared CLI interface. Any other changed key retains all VM suites. An unreadable or invalid comparison selects the full scope. Portuguese catalog changes retain unit coverage. Keep the release gates independent of this selector.

## Efficiency evidence

PR #161's uninstrumented Python 3.12 suite ran 805 tests in 19.009s ([run](https://github.com/teixemf/netbox-ops/actions/runs/45640747157)); PR #160's instrumented suite ran 826 tests in 22.326s ([run](https://github.com/teixemf/netbox-ops/actions/runs/45653452912)). These are different test sets and runners, not a controlled overhead benchmark. The five upgrade VM boots in #160 took a combined 65m18s, excluding setup. Fine-grained unit selection has little demonstrated value compared with avoiding irrelevant VM jobs. Do not reduce the test matrix on this evidence.

After integration, compare representative docs-only, translation-only, upgrade, backup and shared-module PRs with equivalent historical runs. Record actual job execution and runner duration, not just successful check counts; skipped jobs can also report success. The full weekly/manual workflow provides additional regression evidence, not a reason to weaken release validation.
