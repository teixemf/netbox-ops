"""Bounded, reviewed diagnostics for upgrade subprocesses.

Never include command arguments, environment, exception text or raw output.
The label and hint are selected from local constants, not subprocess data.
"""
from __future__ import annotations

import re
import subprocess
from enum import Enum
from typing import Callable

from .i18n import Translator
from .upgrade_discovery import GitWorktreeBlocker, UpgradeDiscoveryError
from .upgrade_execution import UpgradeExecutionError
from .upgrade_messages import UpgradeMessage, diagnostic_error_message, render_upgrade_message
from .upgrade_plan import NetBoxPathFinding, NetBoxPathReason
from .upgrade_process import ManagedOutputError, ManagedProcessError, UpgradeInterrupted


_COMMANDS = {
    'netbox.upgrade script': ('NetBox upgrade script', 'review the target release notes and Python/PostgreSQL prerequisites'),
    'netbox.Django system check': ('NetBox Django system check', 'check configuration and configured plugin compatibility'),
    'netbox.migration check': ('NetBox migration check', 'inspect database migration state before restarting services'),
    'plugin.installation': ('Plugin installation', 'verify approved package pins and wheel availability'),
    'plugin.dependency check': ('Plugin dependency check', 'review installed package versions and dependency constraints'),
    'plugin.Django system check': ('Plugin Django system check', 'check plugin configuration and compatibility'),
    'plugin.migration': ('Plugin migration', 'inspect database migration state and the recovery point'),
    'plugin.static collection': ('Plugin static collection', 'check static-file directory permissions and free space'),
    'plugin.migration check': ('Plugin migration check', 'inspect pending migrations before restarting services'),
    'plugin.loading check': ('Plugin loading check', 'check configured plugin imports and runtime versions'),
    'git.fetch': ('NetBox Git fetch', 'check official release availability and network access'),
    'git.checkout': ('NetBox Git checkout', 'check local tracked files and the approved commit'),
    'git.status': ('NetBox Git status', 'check Git worktree access and ownership'),
    'git.rev-parse': ('NetBox Git revision lookup', 'check that the approved Git object exists'),
    'git.show': ('NetBox Git requirements lookup', 'check the approved release requirements'),
    'git.init': ('NetBox Git scratch initialization', 'check temporary storage and permissions'),
    'git.release_lookup': ('Official release lookup', 'check network access to the official NetBox remote'),
    'wheel.prepare': ('Upgrade wheel preparation', 'check package availability, Python compatibility and free space'),
    'wheel.psycopg': ('Upgrade wheel preparation', 'check Python headers, C compiler and PostgreSQL client development files'),
    'wheel.ldap': ('Isolated python-ldap wheel build', 'check Python headers, C compiler, OpenLDAP and SASL development files and systemd sandbox availability'),
}
_UNKNOWN = ('Upgrade command', 'check the operation phase and recovery evidence')


class ReleaseCatalogueReason(Enum):
    TIMEOUT = 'timeout'
    COMMAND_FAILED = 'command_failed'
    UNAVAILABLE = 'unavailable'
    EMPTY = 'empty'
    INVALID = 'invalid'


class ReleaseCatalogueError(UpgradeExecutionError):
    """Reading the official tag catalogue did not establish release availability."""

    def __init__(self, reason: ReleaseCatalogueReason):
        self.reason = reason
        super().__init__('Official NetBox release discovery failed')


def release_catalogue_lines(reason: ReleaseCatalogueReason, t: Translator, *,
                            action: str = 'refresh') -> list[str]:
    if reason in (ReleaseCatalogueReason.TIMEOUT, ReleaseCatalogueReason.COMMAND_FAILED,
                  ReleaseCatalogueReason.UNAVAILABLE):
        action += '_access'
    return [t('upgrade_catalogue_' + reason.value), t('upgrade_catalogue_' + action)]


def netbox_path_lines(finding: NetBoxPathFinding, t: Translator, *, cli: bool = False) -> list[str]:
    action = {
        NetBoxPathReason.TARGET_MISSING: 'review_target_cli' if cli else 'review_target',
        NetBoxPathReason.INTERMEDIATE_MISSING: 'review_intermediate',
        NetBoxPathReason.MAJOR_UNREVIEWED: 'review_path',
        NetBoxPathReason.MAJOR_BOUNDARY: 'review_path',
    }[finding.reason]
    return [t('upgrade_path_' + finding.reason.value, version=finding.version),
            t('upgrade_path_' + action)]


def inventory_diagnostic_rows(t: Translator, *, blockers: tuple[GitWorktreeBlocker, ...] = (),
                              reasons: tuple[str, ...] = (), cli: bool = False,
                              guidance: bool = True) -> list[tuple[str, str]]:
    rows = []
    for blocker in blockers:
        key = 'upgrade_worktree_' + blocker.kind + ('_one' if blocker.count == 1 else '')
        rows.append((t(key, count=blocker.count), 'failure'))
        rows.extend((f'  {path}', '') for path in blocker.paths)
        if blocker.count > len(blocker.paths):
            rows.append((t('upgrade_worktree_omitted', count=blocker.count - len(blocker.paths)), 'muted'))
        if guidance:
            rows.append((t('upgrade_worktree_' + blocker.kind + '_action'), ''))
    if blockers and guidance:
        rows.append((t('upgrade_worktree_refresh_cli' if cli else 'upgrade_worktree_refresh'), ''))
    rows.extend((t('upgrade_plugin_selection_warning' if reason == 'plugin_mapping'
                   else 'upgrade_inventory_' + reason), 'warning') for reason in reasons)
    return rows


def discovery_error_rows(error: UpgradeDiscoveryError, t: Translator, *, cli: bool = False) -> list[tuple[str, str]]:
    rows = []
    if error.version is not None:
        rows.append((t('upgrade_inventory_observed_netbox', version=error.version), ''))
        rows.append((t('upgrade_inventory_partial'), 'warning'))
    rows.extend(inventory_diagnostic_rows(t, blockers=error.blockers, cli=cli))
    if error.reason != 'worktree':
        rows.append((t('upgrade_plugin_selection_warning' if error.reason == 'plugin_mapping'
                       else 'upgrade_inventory_' + error.reason), 'failure'))
    return rows


def discovery_error_lines(error: UpgradeDiscoveryError, t: Translator) -> list[str]:
    return [line for line, _ in discovery_error_rows(error, t, cli=True)]


def execution_error_rows(error: UpgradeExecutionError, t: Translator, *, cli: bool = False) -> list[tuple[str, str]]:
    message = str(error) if cli else render_upgrade_message(diagnostic_error_message(error), t)
    rows = [(t('upgrade_error', message=message), 'failure')]
    if isinstance(error.__cause__, UpgradeDiscoveryError):
        rows.extend(discovery_error_rows(error.__cause__, t, cli=cli))
    return rows


def execution_error_lines(error: UpgradeExecutionError, t: Translator, *, localized=False) -> list[str]:
    return [line for line, _ in execution_error_rows(error, t, cli=not localized)]


class CommandFailure(UpgradeExecutionError):
    """Only structured, locally reviewed fields may leave a failed command."""

    def __init__(self, command_id: str, reason: str, *, code: int | None = None,
                 timeout: int | None = None):
        self.command_id = command_id if command_id in _COMMANDS else ''
        self.reason = reason if reason in (
            'exit', 'timeout', 'unavailable', 'interrupted', 'descendants', 'output', 'artifacts',
        ) else 'unavailable'
        self.code = code if type(code) is int and -255 <= code <= 255 else None
        self.timeout = timeout if type(timeout) is int and 0 < timeout <= 86400 else None
        super().__init__(self.safe_message())

    def safe_message(self) -> str:
        label, hint = _COMMANDS.get(self.command_id, _UNKNOWN)
        key = re.sub(r'[^a-z0-9]+', '_', self.command_id.lower()) or 'unknown'
        if self.reason == 'exit':
            if type(self.code) is int and -255 <= self.code < 0:
                outcome = UpgradeMessage('failed (terminated by signal {signal})', 'command_signal', signal=-self.code)
            elif type(self.code) is int and 0 <= self.code <= 255:
                outcome = UpgradeMessage('failed (exit status {code})', 'command_exit', code=self.code)
            else:
                outcome = UpgradeMessage('failed (exit status unavailable)', 'command_exit_unknown')
        elif self.reason == 'timeout' and type(self.timeout) is int and 0 < self.timeout <= 86400:
            outcome = UpgradeMessage('timed out after {seconds}s', 'command_timeout_duration', seconds=self.timeout)
        else:
            outcomes = {
                'timeout': 'timed out',
                'interrupted': 'interruption requested',
                'descendants': 'left active descendants; managed group stopped',
                'output': 'failed (captured output exceeded safety limits or was invalid)',
                'artifacts': 'failed (no usable wheel artifacts)',
                'unavailable': 'unavailable',
            }
            reason = self.reason if self.reason in outcomes else 'unavailable'
            outcome = UpgradeMessage(outcomes[reason], 'command_' + reason)
        return UpgradeMessage('{label} {outcome}; {hint}', 'command_message', outcome=outcome,
                              label=UpgradeMessage(label, f'command_{key}_label'),
                              hint=UpgradeMessage(hint, f'command_{key}_hint'))


def run_checked(command_id: str, command, *, runner: Callable, timeout: int, **kwargs):
    """Run a command and translate failures without copying arbitrary text."""
    try:
        result = runner(command, timeout=timeout, check=False, **kwargs)
    except subprocess.TimeoutExpired:
        raise CommandFailure(command_id, 'timeout', timeout=timeout) from None
    except UpgradeInterrupted:
        raise CommandFailure(command_id, 'interrupted') from None
    except ManagedProcessError:
        raise CommandFailure(command_id, 'descendants') from None
    except (ManagedOutputError, UnicodeError):
        raise CommandFailure(command_id, 'output') from None
    except OSError:
        raise CommandFailure(command_id, 'unavailable') from None
    if result.returncode:
        raise CommandFailure(command_id, 'exit', code=result.returncode) from None
    return result
