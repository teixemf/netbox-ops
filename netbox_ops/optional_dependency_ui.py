"""CLI and terminal presentation of the shared Git dependency operation."""
from __future__ import annotations

import os
import sys

from . import optional_dependencies as backend


def status_lines(snapshot, t):
    return [
        (t('optional_git'), 'section'),
        (t('optional_installed', value=snapshot.version or t('optional_missing')),
         'success' if snapshot.version and snapshot.importable else 'warning'),
        (t('optional_persisted', value=snapshot.declaration or t('optional_missing')),
         'success' if snapshot.declaration else 'warning'),
        (t('optional_importable', value=t('optional_yes' if snapshot.importable else 'optional_no')), 'normal'),
    ]


def plan_lines(review, t, *, fingerprint=False):
    lines = status_lines(review.snapshot, t)
    lines.append((t('optional_plan_action', action=t('optional_' + review.action)), 'section'))
    if not review.changed:
        return lines + [(t('optional_no_change'), 'success')]
    for name, version, _ in review.wheels:
        lines.append((f'+ {name}=={version}', 'normal'))
    if review.action == 'remove' and review.snapshot.version:
        lines.append((f'- dulwich=={review.snapshot.version}', 'normal'))
    if review.requirements != review.snapshot.local:
        lines.append((t('optional_change_requirements'), 'normal'))
    if review.action == 'remove':
        lines.append((t('optional_custom_code'), 'warning'))
    lines.append((t('optional_stop_writers'), 'warning'))
    if fingerprint:
        lines.append((t('optional_fingerprint', fingerprint=review.fingerprint), 'normal'))
    return lines


def _error(exc, t):
    if isinstance(exc, backend.OptionalDependencyError):
        return t(str(exc))
    return t('optional_inspection_failed')


def run_cli(action, cfg, t, approval=None):
    if os.geteuid() != 0:
        print(t('root_required_actions'), file=sys.stderr)
        return 2
    try:
        if action == 'status':
            lines = status_lines(backend.inspect(), t)
        else:
            review = backend.plan(action, cfg)
            lines = plan_lines(review, t, fingerprint=True)
        for line, _ in lines:
            print(line)
        if action != 'status' and review.changed:
            if approval is None:
                print(t('optional_cli_approve', action=action, fingerprint=review.fingerprint))
                return 0
            changed = backend.execute(review, cfg, approval, progress=lambda stage: print(t(stage), flush=True))
            print(t('optional_success' if changed else 'optional_no_change'))
        elif action != 'status' and approval is not None and approval != review.fingerprint:
            raise backend.OptionalDependencyError('optional_stale')
        return 0
    except Exception as exc:
        print(_error(exc, t), file=sys.stderr)
        return 1


def text_menu(cfg, t):
    if run_cli('status', cfg, t):
        return
    print('1) ' + t('optional_install'))
    print('2) ' + t('optional_remove'))
    try:
        action = {'1': 'install', '2': 'remove'}.get(input(t('prompt')).strip())
        if action is None:
            return
        review = backend.plan(action, cfg)
        for line, _ in plan_lines(review, t):
            print(line)
        if review.changed:
            token = t('optional_confirm_token')
            if input(t('tui_confirm_token', token=token) + ' ').strip() == token:
                changed = backend.execute(review, cfg, review.fingerprint,
                                          progress=lambda stage: print(t(stage), flush=True))
                print(t('optional_success' if changed else 'optional_no_change'))
    except (EOFError, KeyboardInterrupt):
        return
    except Exception as exc:
        print(_error(exc, t), file=sys.stderr)


def run_tui(menu, cfg):
    t = menu.t
    title = t('optional_title')
    if os.geteuid() != 0:
        menu._show_lines(title, [(t('root_required_actions'), 'failure')])
        return
    while True:
        try:
            snapshot = menu._progress_job(title, lambda _: backend.inspect(),
                                          waiting=t('optional_loading_status'))
            selection = menu._choose(
                title, [(t('optional_install'), 'action'), (t('optional_remove'), 'action')],
                t('tui_back_hint'), overview=status_lines(snapshot, t), numeric_shortcuts=True)
            if selection not in (0, 1):
                return
            action = ('install', 'remove')[selection]
            review = menu._progress_job(title, lambda _: backend.plan(action, cfg),
                                        waiting=t('optional_loading_plan', action=t('optional_' + action)))
            lines = plan_lines(review, t)
            if not review.changed:
                menu._show_lines(title, lines)
                continue
            if not menu._confirm_token(title, t('optional_confirm'), t('optional_confirm_token'),
                                       summary=[(t('optional_confirm'), 'warning'), *lines]):
                continue
            try:
                def progress(stage):
                    frame = menu._frame(title, t('tui_quit_blocked'))
                    if frame:
                        for row, line in enumerate(menu._confirmation_wrap(t(stage), frame[1] - 6), 3):
                            menu._put(row, 3, line, 'section')
                        menu.stdscr.refresh()

                changed = backend.execute(review, cfg, review.fingerprint, progress=progress)
            finally:
                menu._flush_input()
                menu._invalidate_upgrade_session()
            menu._show_lines(title, [(t('optional_success' if changed else 'optional_no_change'), 'success')])
        except Exception as exc:
            menu._show_lines(title, [(_error(exc, t), 'failure')])
            return
