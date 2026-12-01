"""Backup compatibility and per-conversation candidate decision evidence."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from app.backup import (backup_coverage, coverage_state, create_backup,
                        restore_backup, verify_backup)
from app.importer import import_source
from app.store import Store, atomic_write, file_hash, now, uid
from scripts.demo import conversation


class CandidateAuditBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.store = Store(self.base / 'home')
        path = self.base / 'two-chats.json'
        path.write_text(json.dumps([
            conversation('affected', '候选来源会话', ['决定保存本地证据。']),
            conversation('unaffected', '无关会话', ['普通历史资料。'])
        ], ensure_ascii=False), encoding='utf-8')
        import_source(self.store, path)
        self.cids = {r['original_id']: r['id'] for r in self.store.rows('SELECT id,original_id FROM conversations')}

    def tearDown(self):
        self.temp.cleanup()

    def seed_candidate(self):
        message = self.store.one('SELECT * FROM messages WHERE conversation_id=?', (self.cids['affected'],))
        payload = {'candidates': [{'id': 'candidate-one', 'sources': [{'message_id': message['id'], 'quote': message['body']}]}], 'relations': []}
        self.store.execute('INSERT INTO candidate_batches VALUES(?,?,?,?,?)',
            ('review-batch', 'synthetic-digest', json.dumps(payload), 'pending', now()))

    def reject_item(self):
        stamp = now()
        result = {'candidate_batch': 'review-batch', 'kind': 'candidate', 'item_id': 'candidate-one',
                  'status': 'rejected', 'reason': '合成测试明确拒绝此候选。', 'result': {}}
        self.store.execute('INSERT INTO candidate_item_reviews VALUES(?,?,?,?,?,?,?)',
            ('review-batch', 'candidate', 'candidate-one', 'rejected', result['reason'], stamp, '{}'))
        self.store.execute('INSERT INTO review_history VALUES(?,?,?,?,?)',
            (uid('audit_'), self.cids['affected'], '{"status":"pending"}', json.dumps(result, ensure_ascii=False), stamp))

    def test_per_item_decision_expires_only_affected_chat_backup(self):
        self.seed_candidate()
        before = {cid: coverage_state(self.store, cid) for cid in self.cids.values()}
        create_backup(self.store)
        self.assertTrue(backup_coverage(self.store, self.cids['affected'])['ok'])
        self.assertTrue(backup_coverage(self.store, self.cids['unaffected'])['ok'])
        self.reject_item()
        self.assertNotEqual(coverage_state(self.store, self.cids['affected']), before[self.cids['affected']])
        self.assertEqual(coverage_state(self.store, self.cids['unaffected']), before[self.cids['unaffected']])
        self.assertFalse(backup_coverage(self.store, self.cids['affected'])['ok'])
        self.assertTrue(backup_coverage(self.store, self.cids['unaffected'])['ok'])

    def test_new_backup_counts_and_restores_candidate_decisions(self):
        self.seed_candidate()
        self.reject_item()
        backup = create_backup(self.store)
        self.assertEqual(backup['manifest']['row_counts']['candidate_batches'], 1)
        self.assertEqual(backup['manifest']['row_counts']['candidate_item_reviews'], 1)
        target = self.base / 'restored'
        restore_backup(self.store, backup['id'], target)
        restored = Store(target)
        self.assertEqual(restored.rows('SELECT * FROM candidate_batches'), self.store.rows('SELECT * FROM candidate_batches'))
        self.assertEqual(restored.rows('SELECT * FROM candidate_item_reviews'), self.store.rows('SELECT * FROM candidate_item_reviews'))
        self.assertEqual(coverage_state(restored, self.cids['affected']), coverage_state(self.store, self.cids['affected']))

    def test_legacy_manifest_without_new_counts_or_table_still_restores(self):
        backup = create_backup(self.store)
        directory = Path(backup['path'])
        manifest = backup['manifest']
        # Reproduce a pre-granular snapshot: old manifests did not list these counts,
        # and the per-item table did not exist yet. This is synthetic evidence only.
        manifest['row_counts'].pop('candidate_batches')
        manifest['row_counts'].pop('candidate_item_reviews')
        database = directory / 'data' / 'app.sqlite3'
        with closing(sqlite3.connect(database)) as db:
            db.execute('DROP TABLE candidate_item_reviews')
            db.commit()
        manifest['files']['data/app.sqlite3'] = {'sha256': file_hash(database), 'size': database.stat().st_size}
        atomic_write(directory / 'manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        self.store.execute('UPDATE backups SET manifest_json=? WHERE id=?',
                           (json.dumps(manifest, ensure_ascii=False), backup['id']))
        self.assertTrue(verify_backup(self.store, backup['id'])['ok'])
        self.assertTrue(backup_coverage(self.store, self.cids['unaffected'])['ok'])
        target = self.base / 'legacy-restored'
        self.assertTrue(restore_backup(self.store, backup['id'], target)['ok'])
        restored = Store(target)
        self.assertEqual(restored.one('SELECT COUNT(*) n FROM candidate_item_reviews')['n'], 0)
        self.assertEqual(coverage_state(restored, self.cids['unaffected']), coverage_state(self.store, self.cids['unaffected']))


if __name__ == '__main__':
    unittest.main()
