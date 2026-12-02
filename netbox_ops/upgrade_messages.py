"""Presentation metadata for diagnostics with an existing English text contract."""
from __future__ import annotations

from .i18n import Translator


class UpgradeMessage(str):
    """Keep the original string for CLI output, comparisons and fingerprints.

    Producers attach catalogue keys to application-owned messages. Values
    from upstream are interpolation parameters, never translation keys.
    """

    def __new__(cls, template: str, key: str | None = None, **params):
        value = super().__new__(cls, template.format(**params) if key else template)
        value.key = key
        value.template = template
        value.params = tuple(params.items())
        return value

    def __getnewargs_ex__(self):
        return (self.template, self.key), dict(self.params)


def render_upgrade_message(value: str, t: Translator) -> str:
    if isinstance(value, UpgradeMessage) and value.key == 'diagnostic_list':
        return '; '.join(render_upgrade_message(item, t) for item in dict(value.params)['items'])
    if isinstance(value, UpgradeMessage) and value.key:
        params = {name: render_upgrade_message(item, t) if isinstance(item, str) else item
                  for name, item in value.params}
        return t('upgrade_msg_' + value.key, **params)
    return value


def diagnostic_prefix(prefix: str, message: str) -> UpgradeMessage:
    return UpgradeMessage('{prefix}: {message}', 'prefix', prefix=prefix, message=message)


def diagnostic_error_message(error: Exception) -> str:
    if error.args and isinstance(error.args[0], UpgradeMessage):
        return error.args[0]
    return str(error)


def render_upgrade_evidence(source: str, detail: str, t: Translator, *, include_source=True) -> str:
    message = render_upgrade_message(detail, t)
    if not include_source:
        return message
    label = render_upgrade_message(source, t)
    if isinstance(detail, UpgradeMessage):
        return f'{label}: {message}'
    return t('upgrade_msg_technical_detail', source=label, detail=message)


def join_diagnostics(items: tuple[str, ...]) -> UpgradeMessage:
    return UpgradeMessage('{joined}', 'diagnostic_list', joined='; '.join(items), items=items)
