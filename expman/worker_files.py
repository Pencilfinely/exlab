"""Switch the managed Linux code tree without touching node data or Docker."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

from . import common
from .launcher import InstanceLock

DIGEST = re.compile('[0-9a-f]{64}')
ROLES = {'windows-worker-x64', 'ubuntu-worker-x64'}


def identity(entries, marker):
    digest = hashlib.sha256(json.dumps(marker, sort_keys=True).encode('utf-8') + b'\0')
    for relative, data in entries:
        digest.update(relative.as_posix().encode() + b'\0' + hashlib.sha256(data).digest())
    return digest.hexdigest()


def _files(folder):
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError('Invalid software directory')
    for path in sorted(folder.rglob('*')):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError('Unmanaged file in software directory')
        if path.is_file():
            yield path.relative_to(folder)


def _code_id(folder):
    files = list(_files(folder))
    marker = common.read_json(folder / 'release-role.json')
    if not isinstance(marker, dict) or marker.get('role') not in ROLES or Path('expman/worker_service.py') not in files:
        raise ValueError('Unrecognized worker release')
    entries = []
    for name in files:
        if name == Path('release-role.json'):
            continue
        if name.parts[0] != 'expman':
            raise ValueError('Additional files in software directory')
        if name.parent.name == '__pycache__' and name.suffix == '.pyc':
            continue
        entries.append((name.relative_to('expman'), (folder / name).read_bytes()))
    return identity(entries, marker)


def switch(root, entries, marker, digest, settings):
    base = root / 'software'
    if base.is_symlink():
        raise ValueError('Linked software directory')
    base.mkdir(exist_ok=True)
    current = base / 'current'
    previous = None
    if current.exists() or current.is_symlink():
        actual = _code_id(current)
        if actual == digest:
            return current
        if actual != settings.get('package_digest') or settings.get('package_dir') != str(current):
            raise ValueError('Installed worker files changed. Check software/current before updating.')
        previous = base / actual
        if previous.exists() or previous.is_symlink():
            raise ValueError('Previous update recovery directory is occupied')
    # Preserve the previous tree for restart verification. Unchanged bytes
    # share the same inode until the old tree can be retired.
    with tempfile.TemporaryDirectory(prefix='.install-', dir=base) as tmp:
        staged = Path(tmp) / 'package'
        for relative, data in entries:
            output = staged / 'expman' / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            original = current / 'expman' / relative
            if previous and original.is_file() and original.read_bytes() == data:
                try:
                    os.link(original, output)
                    continue
                except OSError:
                    pass
            output.write_bytes(data)
        common.atomic_json(staged / 'release-role.json', marker)
        if previous:
            current.rename(previous)
        try:
            staged.rename(current)
        except OSError:
            if previous:
                previous.rename(current)
            raise
    return current


def restore(root, before, settings):
    base = root / 'software'
    current = base / 'current'
    if before.get('package_dir') != str(current):
        return
    digest = before.get('package_digest', '')
    if not DIGEST.fullmatch(digest) or base.is_symlink():
        raise ValueError('Invalid rollback location')
    actual = _code_id(current)
    if actual == digest:
        return
    previous = base / digest
    failed = base / actual
    if (actual != settings.get('package_digest') or _code_id(previous) != digest
            or failed.exists() or failed.is_symlink()):
        raise ValueError('Cannot verify rollback files')
    current.rename(failed)
    try:
        previous.rename(current)
    except OSError:
        failed.rename(current)
        raise


def _retire_cache(root):
    updates = root / 'updates'
    releases = updates / 'releases'
    downloads = updates / 'downloads'
    if any(path.is_symlink() for path in (updates, releases, downloads)):
        return
    for archive in downloads.glob('ExLab-*-ubuntu-worker-x64.zip'):
        if archive.is_symlink() or not archive.is_file():
            continue
        try:
            folder = releases / common.sha256_file(archive)
            names = set(_files(folder))
            marker = common.read_json(folder / 'release-role.json')
            if marker.get('role') != 'ubuntu-worker-x64' or archive.name != 'ExLab-' + marker['version'] + '-ubuntu-worker-x64.zip':
                continue
            with zipfile.ZipFile(archive) as package:
                if {p.as_posix() for p in names} != set(package.namelist()):
                    continue
                if not all(package.read(p.as_posix()) == (folder / p).read_bytes() for p in names):
                    continue
            shutil.rmtree(folder)
            archive.unlink()
        except (ValueError, OSError, KeyError, TypeError, AttributeError, zipfile.BadZipFile):
            continue


def retire(root):
    """Only run after successful startup and outside a live updater's rollback window."""
    with InstanceLock(root / 'update.lock'), InstanceLock(root / 'control.lock'):
        settings = common.read_json(root / 'service.json', {})
        base = root / 'software'
        current = base / 'current'
        if (base.is_symlink() or settings.get('package_dir') != str(current)
                or settings.get('package_digest') != _code_id(current)):
            return False
        state = common.read_json(root / 'updates/state.json', {})
        if state.get('before_settings') or state.get('release'):
            return False
        for folder in base.iterdir():
            if not DIGEST.fullmatch(folder.name):
                continue
            try:
                if _code_id(folder) == folder.name:
                    shutil.rmtree(folder)
            except (OSError, ValueError, TypeError):
                continue
        _retire_cache(root)
        return True
