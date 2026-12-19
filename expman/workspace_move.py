"""Offline copy and verification for the Windows Center settings dialog."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile

from .common import read_json, sha256_file
from .controller_paths import validate_controller_workspace
from .launcher import InstanceLock


def _direct(path):
    for parent in (path, *path.parents):
        if parent.is_symlink() or (parent.exists() and
                getattr(parent.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('数据目录包含链接，请选择普通目录。')


def copy_workspace(source, destination):
    source = Path(source).absolute()
    if not destination or not Path(destination).is_absolute():
        raise ValueError('请选择完整的目标目录。')
    target = Path(destination)
    _direct(source)
    _direct(target)
    source, target = source.resolve(), target.resolve()
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError('源目录和目标目录不能相同或互相包含。')
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError('请选择新目录或空目录。')
    validate_controller_workspace(source)
    if not (source / 'hub.sqlite3').is_file() or not (source / 'hub.json').is_file():
        raise ValueError('当前工作空间缺少数据库或配置。')
    with InstanceLock(source / 'desktop-start.lock'), InstanceLock(source / 'controller.lock'):
        workspace = read_json(source / 'hub.json').get('workspace_id')
        if not workspace:
            raise ValueError('无法核实工作空间身份。')
        with closing(sqlite3.connect((source / 'hub.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM jobs WHERE state='running' LIMIT 1").fetchone():
                raise ValueError('有运行中的实验，请等任务结束后再迁移。')
        ignored = {'desktop-start.lock', 'controller.lock', 'desktop-process.json', 'desktop-stop.json',
                   'desktop-pending.json', 'desktop-update-request.json', 'desktop-update-result.json',
                   'hub.sqlite3-shm', 'agent-manager.lock'}
        files, required = [], 0
        for item in source.rglob('*'):
            _direct(item)
            relative = item.relative_to(source)
            if relative.as_posix() in ignored:
                continue
            if not item.is_dir() and not item.is_file():
                raise ValueError('工作空间包含特殊文件，已取消迁移。')
            files.append(relative)
            if item.is_file():
                required += item.stat().st_size
        target.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(target.parent).free < required + 64 * 1024**2:
            raise ValueError('目标磁盘空间不足，请选择其他磁盘。')
        with tempfile.TemporaryDirectory(prefix='.exlab-move-', dir=target.parent) as temporary:
            staged = Path(temporary) / 'Data'
            staged.mkdir()
            for relative in files:
                src, dst = source / relative, staged / relative
                if src.is_dir():
                    dst.mkdir(parents=True, exist_ok=True)
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                if sha256_file(src) != sha256_file(dst):
                    raise ValueError('文件校验失败，原目录已保留。')
            with closing(sqlite3.connect((staged / 'hub.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
                if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
                    raise ValueError('数据库完整性校验失败。')
            if read_json(staged / 'hub.json').get('workspace_id') != workspace:
                raise ValueError('目标工作空间身份不匹配。')
            if target.exists():
                target.rmdir()
            staged.rename(target)
    return {'status': 'verified', 'workspace_id': workspace, 'bytes': required, 'data_root': str(target)}
