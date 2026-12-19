import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from expman import common, worker_files, worker_service
from expman.workspace_move import copy_workspace
from tests.support import temporary_directory


class InstallLayoutTests(unittest.TestCase):
    def setUp(self):
        context = temporary_directory()
        path = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.root = Path(path)

    def install(self, version, before):
        entries = [(Path('same.py'), b'unchanged'), (Path('worker_service.py'), version.encode())]
        marker = {'role': 'ubuntu-worker-x64', 'version': version}
        digest = worker_files.identity(entries, marker)
        current = worker_files.switch(self.root, entries, marker, digest, before)
        settings = dict(package_dir=str(current), package_digest=digest, version=version)
        common.atomic_json(self.root / 'service.json', settings)
        return settings

    def test_worker_rollback_then_checked_retirement(self):
        first = self.install('0.6.25', {})
        second = self.install('0.6.26', first)
        self.assertEqual(first['package_dir'], second['package_dir'])
        old = self.root / 'software' / first['package_digest']
        active = Path(second['package_dir'])
        self.assertEqual((old / 'expman/same.py').read_bytes(), (active / 'expman/same.py').read_bytes())
        if os.name != 'nt':
            self.assertTrue((old / 'expman/same.py').samefile(active / 'expman/same.py'))
        worker_files.restore(self.root, first, second)
        self.assertEqual((active / 'expman/worker_service.py').read_text(), '0.6.25')
        common.atomic_json(self.root / 'service.json', first)
        common.atomic_json(self.root / 'updates/state.json', {'before_settings': first})
        self.assertFalse(worker_files.retire(self.root))
        failed = self.root / 'software' / second['package_digest']
        (failed / 'notes.txt').write_text('keep')
        common.atomic_json(self.root / 'updates/state.json', {})
        self.assertTrue(worker_files.retire(self.root))
        self.assertTrue((failed / 'notes.txt').exists())
        (failed / 'notes.txt').unlink()
        self.assertTrue(worker_files.retire(self.root))
        self.assertFalse(failed.exists())
        self.assertTrue(active.exists())

    def test_worker_rejects_local_changes_and_keeps_data(self):
        first = self.install('0.6.25', {})
        modified = Path(first['package_dir']) / 'expman/worker_service.py'
        modified.write_text('changed')
        with self.assertRaises(ValueError):
            self.install('0.6.26', first)
        self.assertEqual(modified.read_text(), 'changed')

    def test_new_service_keeps_data_beside_software(self):
        path = self.root / 'credentials.json'
        common.atomic_json(path, {'schema': 1, 'node_id': 'new', 'token': 'a' * 30, 'hub_url': 'http://127.0.0.1:8765'})
        with patch.object(worker_service, 'discover_configs', return_value=[]):
            settings = worker_service.select_configuration(self.root, pairing=path)
        self.assertEqual(Path(settings['worker_root']), self.root / 'data')

    def test_center_copy_blocks_training_and_preserves_identity(self):
        source, target = self.root / 'old', self.root / 'new'
        common.atomic_json(source / 'hub.json', {'workspace_id': 'original'})
        common.atomic_json(source / 'projects/project.json', {'value': 'test'})
        db = sqlite3.connect(source / 'hub.sqlite3')
        db.execute('create table jobs(state text)')
        db.execute("insert into jobs values ('running')")
        db.commit()
        db.close()
        with patch.dict(os.environ, {'LOCALAPPDATA': str(self.root)}):
            with self.assertRaises(ValueError):
                copy_workspace(source, target)
            self.assertFalse(target.exists())
            db = sqlite3.connect(source / 'hub.sqlite3')
            db.execute("update jobs set state='succeeded'")
            db.commit()
            db.close()
            with self.assertRaises(ValueError):
                copy_workspace(source, source / 'nested')
            with patch('expman.workspace_move.sha256_file', side_effect=['a', 'b']), self.assertRaises(ValueError):
                copy_workspace(source, target)
            self.assertFalse(target.exists())
            self.assertEqual(copy_workspace(source, target)['workspace_id'], 'original')
            with self.assertRaises(ValueError):
                copy_workspace(source, target)
        self.assertEqual((source / 'projects/project.json').read_bytes(), (target / 'projects/project.json').read_bytes())
