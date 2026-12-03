"""Read inert migration declarations from an exact, digest-verified wheel."""
from __future__ import annotations

import ast
import hashlib
import io
import re
import stat
import struct
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from email.errors import MessageError
from email.parser import BytesHeaderParser

from .plugin_compatibility import _published_files
from .plugin_evidence import BoundedReader, EvidenceLimit, exact_release
from .plugin_inventory import normalize_name

MAX_WHEEL = 2 * 1024 * 1024
_MAX_ENTRIES = 1024
_MAX_ADVERTISED = 12 * 1024 * 1024
_MAX_PATH = 240
_MAX_FILE = 64 * 1024
_MAX_MIGRATIONS = 100
_MAX_AST_DEPTH = 40
_MAX_AST_NODES = 3200
_MAX_REFS = 100
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,62}')
_MIGRATION_ID = re.compile(r'[A-Za-z0-9_]{1,100}')
_NESTED = ('.zip', '.whl', '.tar', '.tgz', '.gz', '.bz2', '.xz', '.7z', '.rar', '.egg', '.zst', '.lzma', '.jar')
_EOCD = struct.Struct('<4s4H2LH')


@dataclass(frozen=True)
class ArtifactSource:
    version: str
    url: str
    sha256: str


@dataclass(frozen=True, order=True)
class MigrationKey:
    app: str
    name: str

    def __str__(self):
        return f'{self.app}.{self.name}'


@dataclass(frozen=True)
class Migration:
    name: str
    dependencies: tuple[MigrationKey, ...]
    replaces: tuple[MigrationKey, ...]
    data_operations: tuple[str, ...]


@dataclass(frozen=True)
class MigrationGraph:
    app: str
    source: ArtifactSource
    migrations: tuple[Migration, ...]
    unsupported_files: int = 0


class ScanBudget:
    """Bound transfer and local archive/AST work across a selection."""

    def __init__(self, opener, cancelled, clock):
        self.reader = BoundedReader(opener, cancelled, clock, requests=6, byte_limit=5 * 1024 * 1024,
                                    response_limit=MAX_WHEEL, window=9, timeout=3)
        self.files = 240
        self.bytes = 1024 * 1024
        self.nodes = 30000

    def read_source(self, archive, info):
        self.reader.checkpoint()
        if info.file_size > _MAX_FILE:
            raise EvidenceLimit('size')
        if self.files <= 0 or info.file_size > self.bytes:
            raise EvidenceLimit('budget')
        self.files -= 1
        self.bytes -= info.file_size
        with archive.open(info) as stream:
            data = stream.read(info.file_size + 1)
        if len(data) != info.file_size:
            raise EvidenceLimit('incomplete')
        self.reader.checkpoint()
        return data

    def parse(self, data):
        self.reader.checkpoint()
        try:
            tree = ast.parse(data.decode('utf-8-sig'))
        except (UnicodeError, ValueError, SyntaxError, RecursionError, MemoryError) as exc:
            raise EvidenceLimit('literal') from exc
        pending = [(tree, 1)]
        nodes = 0
        while pending:
            node, depth = pending.pop()
            nodes += 1
            if nodes > _MAX_AST_NODES or depth > _MAX_AST_DEPTH:
                raise EvidenceLimit('ast_limit')
            self.nodes -= 1
            if self.nodes < 0:
                raise EvidenceLimit('budget')
            pending.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
        self.reader.checkpoint()
        return tree


def _wheel_source(reader, package, version, metadata):
    release = exact_release(reader, package, version, metadata)
    stem = package.replace('-', '_') + '-' + version
    filename = stem + '-py3-none-any.whl'
    files = [entry for entry in _published_files(release['urls'])
             if entry['packagetype'] == 'bdist_wheel' and entry.get('yanked') is False]
    if not files:
        raise EvidenceLimit('wheel_missing')
    if len(files) != 1 or files[0].get('filename') != filename:
        raise EvidenceLimit('wheel_layout')
    entry = files[0]
    size = entry.get('size')
    url = entry.get('url')
    digests = entry.get('digests')
    digest = digests.get('sha256') if isinstance(digests, dict) else None
    if (type(size) is not int or size <= 0 or
            not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None or
            not isinstance(url, str) or re.fullmatch(
                r'https://files\.pythonhosted\.org/packages/[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*/' +
                re.escape(filename), url) is None):
        raise EvidenceLimit('identity')
    if size > MAX_WHEEL:
        raise EvidenceLimit('size')
    data = reader.read(url, limit=size, size=size)
    if hashlib.sha256(data).hexdigest() != digest:
        raise EvidenceLimit('digest')
    return data, stem, ArtifactSource(version, url, digest)


def _members(archive):
    result = {}
    seen = set()
    total = 0
    for info in archive.infolist():
        path = info.orig_filename
        parts = path.removesuffix('/').split('/')
        mode = stat.S_IFMT(info.external_attr >> 16)
        kind = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
        key = unicodedata.normalize('NFC', '/'.join(parts)).casefold()
        if (len(path) > _MAX_PATH or len(parts) > 24 or not path.isprintable()
                or '\\' in path or ':' in path or any(part in ('', '.', '..') for part in parts)
                or key in seen or key.endswith(_NESTED) or mode not in (0, kind)
                or info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or (info.is_dir() and info.file_size)):
            raise EvidenceLimit('archive')
        seen.add(key)
        total += info.file_size
        if total > _MAX_ADVERTISED:
            raise EvidenceLimit('size')
        if not info.is_dir():
            result[path] = info
    files = {unicodedata.normalize('NFC', path).casefold() for path in result}
    if any('/'.join(path.split('/')[:i]) in files for path in seen for i in range(1, path.count('/') + 1)):
        raise EvidenceLimit('archive')
    return result


def _zip_count(data):
    # A canonical single-disk wheel needs neither ZIP64 nor archive comments.
    # Limit the central directory before allocating a ZipInfo for each member.
    if len(data) < _EOCD.size:
        raise EvidenceLimit('archive')
    marker, disk, first_disk, count, total, length, offset, comment = _EOCD.unpack_from(data, len(data) - _EOCD.size)
    if (marker != b'PK\x05\x06' or disk or first_disk or comment
            or count != total or offset + length + _EOCD.size != len(data)):
        raise EvidenceLimit('archive')
    if not 0 < total <= _MAX_ENTRIES:
        raise EvidenceLimit('size')
    end = offset + length
    position = offset
    for _ in range(total):
        if position + 46 > end or data[position:position + 4] != b'PK\x01\x02':
            raise EvidenceLimit('archive')
        filename, extra, comment = struct.unpack_from('<3H', data, position + 28)
        position += 46 + filename + extra + comment
    if position != end:
        raise EvidenceLimit('archive')
    return total


def _fields(tree):
    fields = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            key, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            key, value = node.target.id, node.value
        elif (isinstance(node, ast.Pass) or isinstance(node, ast.Expr)
              and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
            continue
        else:
            raise EvidenceLimit('literal')
        if key in fields:
            raise EvidenceLimit('literal')
        fields[key] = value
    return fields


def _literal_string(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _plugin_label(tree, module):
    imports = [node for node in tree.body if isinstance(node, ast.ImportFrom)
               and node.level == 0 and node.module == 'netbox.plugins'
               and any(alias.name == 'PluginConfig' and alias.asname is None for alias in node.names)]
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    if len(imports) != 1 or len(classes) != 1:
        raise EvidenceLimit('app_identity')
    declaration = classes[0]
    fields = _fields(declaration)
    if (len(declaration.bases) != 1 or not isinstance(declaration.bases[0], ast.Name)
            or declaration.bases[0].id != 'PluginConfig' or declaration.decorator_list or declaration.keywords
            or _literal_string(fields.get('name')) != module):
        raise EvidenceLimit('app_identity')
    bindings = [node for node in tree.body if isinstance(node, ast.Assign)
                and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == 'config']
    if (len(bindings) != 1 or not isinstance(bindings[0].value, ast.Name) or
            bindings[0].value.id != declaration.name or
            not tree.body.index(imports[0]) < tree.body.index(declaration) < tree.body.index(bindings[0])):
        raise EvidenceLimit('app_identity')
    for node in tree.body:
        if node in (declaration, bindings[0], *imports):
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if all(alias.name != '*' and (alias.asname or alias.name.split('.')[0])
                   not in ('PluginConfig', 'config', declaration.name) for alias in node.names):
                continue
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            continue
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id not in ('PluginConfig', 'config', declaration.name)
                and isinstance(node.value, (ast.Constant, ast.Tuple, ast.List))):
            continue
        raise EvidenceLimit('app_identity')
    label = _literal_string(fields['label']) if 'label' in fields else module.rsplit('.', 1)[-1]
    if label is None or _IDENTIFIER.fullmatch(label) is None:
        raise EvidenceLimit('app_identity')
    return label


def _references(node):
    if not isinstance(node, (ast.List, ast.Tuple)) or len(node.elts) > _MAX_REFS:
        raise EvidenceLimit('literal')
    refs = []
    for item in node.elts:
        if not isinstance(item, (ast.Tuple, ast.List)) or len(item.elts) != 2:
            raise EvidenceLimit('literal')
        app, name = map(_literal_string, item.elts)
        if not app or not name or _IDENTIFIER.fullmatch(app) is None or _MIGRATION_ID.fullmatch(name) is None:
            raise EvidenceLimit('literal')
        refs.append(MigrationKey(app, name))
    if len(set(refs)) != len(refs):
        raise EvidenceLimit('literal')
    return tuple(refs)


def _django_aliases(tree):
    namespace = set()
    direct = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                name = alias.asname or alias.name
                if node.module == 'django.db' and alias.name == 'migrations':
                    namespace.add(name)
                if node.module == 'django.db.migrations' and alias.name in ('Migration', 'RunPython', 'RunSQL'):
                    direct[name] = alias.name
    return namespace, direct


def _django_symbol(node, namespaces, direct):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in namespaces:
        return node.attr
    return direct.get(node.id) if isinstance(node, ast.Name) else None


def _migration(tree, name):
    namespaces, direct = _django_aliases(tree)
    definitions = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'Migration']
    if len(definitions) != 1:
        raise EvidenceLimit('literal')
    declaration = definitions[0]
    if (len(declaration.bases) != 1 or _django_symbol(declaration.bases[0], namespaces, direct) != 'Migration'
            or declaration.decorator_list or declaration.keywords or tree.body[-1] is not declaration):
        raise EvidenceLimit('literal')
    protected = set(namespaces) | set(direct) | {'Migration'}
    for node in tree.body[:-1]:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name_bound = alias.asname or alias.name.split('.')[0]
                if alias.name == '*':
                    raise EvidenceLimit('literal')
                if name_bound not in protected:
                    continue
                if isinstance(node, ast.ImportFrom) and node.level == 0:
                    if node.module == 'django.db' and alias.name == 'migrations' and name_bound in namespaces:
                        continue
                    if node.module == 'django.db.migrations' and direct.get(name_bound) == alias.name:
                        continue
                raise EvidenceLimit('literal')
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name not in protected:
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id not in protected):
            continue
        raise EvidenceLimit('literal')
    fields = _fields(declaration)
    operations = fields.get('operations')
    if (not isinstance(operations, (ast.List, ast.Tuple))
            or 'run_before' in fields and _references(fields['run_before'])):
        # Reverse ordering directives are outside this same-app comparison.
        raise EvidenceLimit('literal')
    dependencies = _references(fields['dependencies']) if 'dependencies' in fields else ()
    replaces = _references(fields['replaces']) if 'replaces' in fields else ()
    markers = {_django_symbol(node.func, namespaces, direct)
               for node in ast.walk(operations) if isinstance(node, ast.Call)}
    return Migration(name, dependencies, replaces, tuple(sorted(markers.intersection(('RunPython', 'RunSQL')))))


def scan_wheel(budget, package, version, module, metadata):
    if not all(_IDENTIFIER.fullmatch(part) for part in module.split('.')):
        raise EvidenceLimit('app_identity')
    data, stem, source = _wheel_source(budget.reader, package, version, metadata)
    count = _zip_count(data)
    root = module.replace('.', '/')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if len(archive.infolist()) != count:
                raise EvidenceLimit('archive')
            members = _members(archive)
            info = members.get(f'{stem}.dist-info/METADATA')
            init = members.get(f'{root}/__init__.py')
            if info is None or init is None:
                raise EvidenceLimit('identity')
            headers = BytesHeaderParser().parsebytes(budget.read_source(archive, info))
            names, versions = headers.get_all('Name', []), headers.get_all('Version', [])
            if (headers.defects or len(names) != 1 or not isinstance(names[0], str)
                    or normalize_name(names[0]) != package or versions != [version]):
                raise EvidenceLimit('identity')
            label = _plugin_label(budget.parse(budget.read_source(archive, init)), module)
            prefix = f'{root}/migrations/'
            migration_files = [(path.removeprefix(prefix), member) for path, member in members.items()
                               if path.startswith(prefix) and path.endswith('.py') and path != prefix + '__init__.py']
            migration_init = members.get(prefix + '__init__.py')
            if migration_init is None:
                raise EvidenceLimit('migration_layout')
            initialization = budget.parse(budget.read_source(archive, migration_init))
            if any(not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)) for node in initialization.body):
                raise EvidenceLimit('migration_layout')
            if len(migration_files) > _MAX_MIGRATIONS:
                raise EvidenceLimit('size')
            migrations = []
            unsupported = 0
            for path, member in sorted(migration_files):
                name = path.removesuffix('.py')
                if _MIGRATION_ID.fullmatch(name) is None:
                    raise EvidenceLimit('migration_layout')
                try:
                    migrations.append(_migration(budget.parse(budget.read_source(archive, member)), name))
                except EvidenceLimit as exc:
                    if exc.args[0] != 'literal':
                        raise
                    unsupported += 1
            return MigrationGraph(label, source, tuple(migrations), unsupported)
    except (OSError, EOFError, ValueError, RuntimeError, OverflowError, zipfile.BadZipFile, zlib.error, MessageError) as exc:
        raise EvidenceLimit('archive') from exc
