import json
import stat
import tempfile
import unittest
from pathlib import Path

from app.store import Store
from app.importer import import_source
from app.integrity import check_integrity
from scripts.demo import write_fixture


class IntegrityReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.store = Store(self.base / 'home')
        import_source(self.store, write_fixture(self.base / 'inputs'))

    def tearDown(self):
        self.temp.cleanup()

    def test_data_integrity_is_distinct_from_semantic_issues(self):
        report = check_integrity(self.store)
        self.assertTrue(report['program_integrity_ok'])
        self.assertGreater(report['unresolved_parsing_or_scope_issues'], 0)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM reviews')['n'], 0)

    def test_current_source_tampering_is_detected(self):
        batch = self.store.one('SELECT * FROM batches LIMIT 1')
        source = self.store.root / batch['source_path']
        source.chmod(stat.S_IWRITE | stat.S_IREAD)
        with source.open('ab') as stream:
            stream.write(b'changed')
        report = check_integrity(self.store)
        self.assertFalse(report['program_integrity_ok'])
        self.assertFalse(report['sources'][0]['ok'])

    def test_missing_current_batch_link_is_detected(self):
        self.store.execute('DELETE FROM message_sources WHERE message_id=(SELECT id FROM messages LIMIT 1)')
        report = check_integrity(self.store)
        self.assertFalse(report['program_integrity_ok'])
        self.assertTrue(any('message_id' in e for e in report['errors']))
