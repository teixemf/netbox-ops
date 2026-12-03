"""Static Django migration continuity evidence. No runtime or database access."""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter

from .plugin_compatibility import _release_key
from .plugin_evidence import EvidenceLimit
from .plugin_migration_artifacts import (
    ArtifactSource, MigrationGraph, MigrationKey, ScanBudget, scan_wheel,
)

_CACHE_SIZE = 12
_CACHE_SECONDS = 300
_MAX_EXAMPLES = 4
_SYMBOLIC = frozenset(('__first__', '__latest__'))


class MigrationKind(StrEnum):
    APP_CHANGED = 'app_changed'
    REMOVED = 'removed'
    MISSING = 'missing'
    CYCLE = 'cycle'
    REPLACEMENT = 'replacement'
    REPLACEMENT_MISSING_ORIGINALS = 'replacement_missing_originals'
    CONFLICT = 'conflict'
    PARTIAL_MISSING = 'partial_missing'
    PARTIAL_PRESENT = 'partial_present'
    FULL_REPLACEMENT = 'full_replacement'
    UNUSED_REPLACEMENT = 'unused_replacement'
    CROSS_APP = 'cross_app'
    SYMBOLIC = 'symbolic'
    CHANGED = 'changed'
    DATA = 'data'
    DYNAMIC = 'dynamic'
    INTACT = 'intact'


_GAPS = frozenset((MigrationKind.APP_CHANGED, MigrationKind.REMOVED, MigrationKind.MISSING,
                   MigrationKind.CYCLE, MigrationKind.CONFLICT, MigrationKind.PARTIAL_MISSING))


class MigrationCoverage(StrEnum):
    STATIC = 'static'
    PARTIAL = 'partial'
    UNKNOWN = 'unknown'


@dataclass(frozen=True)
class MigrationFinding:
    kind: MigrationKind
    count: int
    examples: tuple[str, ...] = ()


@dataclass(frozen=True)
class MigrationAdvisory:
    coverage: MigrationCoverage
    findings: tuple[MigrationFinding, ...] = ()
    sources: tuple[ArtifactSource, ...] = ()
    apps: tuple[str, ...] = ()
    limitation: str | None = None

    @property
    def headline(self):
        if any(finding.kind in _GAPS for finding in self.findings):
            return 'gap'
        if any(finding.kind != MigrationKind.INTACT for finding in self.findings):
            return 'review'
        if self.coverage == MigrationCoverage.STATIC:
            return 'observed'
        return 'unknown'


def _finding(kind, values):
    values = tuple(sorted(set(values)))
    return MigrationFinding(kind, len(values), tuple(map(str, values[:_MAX_EXAMPLES])))


def _replacement_state(originals, target, applied):
    if applied is None:
        return (MigrationKind.REPLACEMENT_MISSING_ORIGINALS if originals - target
                else MigrationKind.REPLACEMENT)
    present = originals & applied
    if present == originals:
        return MigrationKind.FULL_REPLACEMENT
    if not present:
        return MigrationKind.UNUSED_REPLACEMENT
    return MigrationKind.PARTIAL_MISSING if originals - target else MigrationKind.PARTIAL_PRESENT


def compare_migrations(installed: MigrationGraph, selected: MigrationGraph,
                       *, applied: frozenset[MigrationKey] | None = None) -> tuple[MigrationFinding, ...]:
    """Compare literal graphs, optionally with independently verified applied IDs.

    Production calls this with no applied state. The optional argument supports
    deterministic comparisons without introducing a database connection here.
    """
    if installed.app != selected.app:
        return (MigrationFinding(MigrationKind.APP_CHANGED, 1, (f'{installed.app} → {selected.app}',)),)
    app = selected.app
    previous = {MigrationKey(app, item.name): item for item in installed.migrations}
    target = {MigrationKey(app, item.name): item for item in selected.migrations}
    evidence = defaultdict(set)
    unsupported = installed.unsupported_files + selected.unsupported_files
    for key, item in target.items():
        evidence[MigrationKind.CROSS_APP].update(ref for ref in (*item.dependencies, *item.replaces)
                                                 if ref.app != app)
        evidence[MigrationKind.SYMBOLIC].update(ref for ref in item.dependencies if ref.name in _SYMBOLIC)
        old = previous.get(key)
        if old is not None and set(old.dependencies) != set(item.dependencies):
            evidence[MigrationKind.CHANGED].add(key)
        new_operations = set(item.data_operations) - set(old.data_operations if old else ())
        evidence[MigrationKind.DATA].update(f'{key} ({marker})' for marker in new_operations)
    if unsupported:
        return (MigrationFinding(MigrationKind.DYNAMIC, unsupported),
                *(_finding(kind, values) for kind, values in evidence.items() if values))

    replacements = defaultdict(set)
    squash = {}
    for key, item in target.items():
        if not item.replaces:
            continue
        originals = set(item.replaces)
        if key in originals or any(ref.app != app or ref.name in _SYMBOLIC for ref in originals):
            evidence[MigrationKind.CONFLICT].add(key)
            continue
        squash[key] = originals
        for original in originals:
            replacements[original].add(key)
    ambiguous = {key for key, candidates in replacements.items()
                 if len(candidates) != 1 or key in squash}
    invalid_squashes = set().union(*(replacements[key] for key in ambiguous))
    invalid_squashes.update(ambiguous.intersection(squash))
    evidence[MigrationKind.CONFLICT].update(ambiguous)

    states = {}
    for key, originals in squash.items():
        if key not in invalid_squashes:
            state = _replacement_state(originals, target.keys(), applied)
            states[key] = state
            evidence[state].add(key)

    # A missing original may be covered by one unambiguous squash. Whether
    # Django can use it depends on actual applied state and runtime context.
    usable = {ref: next(iter(candidates)) for ref, candidates in replacements.items()
              if ref not in ambiguous and len(candidates) == 1
              and next(iter(candidates)) in states
              and states[next(iter(candidates))] != MigrationKind.PARTIAL_MISSING}
    evidence[MigrationKind.REMOVED].update(previous.keys() - target.keys() - replacements.keys())
    edges = {}
    for key, item in target.items():
        edges[key] = set()
        for ref in item.dependencies:
            if ref.app != app or ref.name in _SYMBOLIC:
                continue
            if ref in target:
                edges[key].add(ref)
            elif ref in usable:
                edges[key].add(usable[ref])
            else:
                evidence[MigrationKind.MISSING].add(ref)
    try:
        TopologicalSorter(edges).prepare()
    except CycleError as exc:
        evidence[MigrationKind.CYCLE].update(exc.args[1])
    findings = tuple(_finding(kind, evidence[kind]) for kind in MigrationKind if evidence[kind])
    return findings or (MigrationFinding(MigrationKind.INTACT, len(target)),)


class PluginMigrationReview:
    """Cache only successfully inspected immutable release artifacts in this inventory."""

    def __init__(self, opener, clock):
        self.open = opener
        self.clock = clock
        self.cache = OrderedDict()

    def budget(self, cancelled):
        return ScanBudget(self.open, cancelled, self.clock)

    def _graph(self, budget, package, version, module, metadata):
        key = package, version, module
        cached = self.cache.get(key)
        if cached and self.clock() - cached[0] < _CACHE_SECONDS:
            self.cache.move_to_end(key)
            return cached[1]
        graph = scan_wheel(budget, package, version, module, metadata)
        self.cache[key] = self.clock(), graph
        self.cache.move_to_end(key)
        if len(self.cache) > _CACHE_SIZE:
            self.cache.popitem(last=False)
        return graph

    def assess(self, transition, budget, metadata):
        if len(transition.modules) != 1:
            return MigrationAdvisory(MigrationCoverage.UNKNOWN, limitation='app_identity')
        package, module = transition.package, transition.modules[0]
        installed, selected = None, None
        try:
            old, new = _release_key(transition.installed), _release_key(transition.target)
            if old is None or new is None or old >= new:
                raise EvidenceLimit('identity')
            installed = self._graph(budget, package, transition.installed, module, metadata)
            selected = self._graph(budget, package, transition.target, module, metadata)
            budget.reader.checkpoint()
            findings = compare_migrations(installed, selected)
            budget.reader.checkpoint()
        except EvidenceLimit as exc:
            observed = tuple(item for item in (installed, selected) if item is not None)
            return MigrationAdvisory(MigrationCoverage.PARTIAL if observed else MigrationCoverage.UNKNOWN,
                                     sources=tuple(item.source for item in observed),
                                     apps=tuple(dict.fromkeys(item.app for item in observed)),
                                     limitation=exc.args[0])
        unresolved = (MigrationKind.CROSS_APP, MigrationKind.SYMBOLIC, MigrationKind.DYNAMIC, MigrationKind.CONFLICT)
        coverage = MigrationCoverage.PARTIAL if any(item.kind in unresolved for item in findings) else MigrationCoverage.STATIC
        return MigrationAdvisory(coverage, findings, (installed.source, selected.source),
                                 tuple(dict.fromkeys((installed.app, selected.app))))


def migration_lines(advisory, t, *, details):
    lines = [t('migration_summary', coverage=t('migration_coverage_' + advisory.coverage)),
             t('migration_db_unverified')]
    if advisory.apps:
        lines.append(t('migration_apps', apps=' → '.join(advisory.apps)))
    if advisory.limitation:
        lines.append(t('migration_limit_' + advisory.limitation))
    for finding in advisory.findings:
        lines.append(t('migration_finding', finding=t('migration_kind_' + finding.kind), count=finding.count))
        if details and finding.examples:
            lines.append(t('migration_examples', examples=', '.join(finding.examples)))
    if advisory.headline in ('gap', 'review'):
        lines.append(t('migration_review_next'))
    for source in advisory.sources:
        lines.append(t('migration_source', version=source.version, url=source.url, sha256=source.sha256))
    return lines
