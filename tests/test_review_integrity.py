"""Adversarial checks for evidence gates and reversible human operations."""
import copy
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import backup, importer, knowledge, review
from app.store import Store, file_hash, safe_path
from scripts.demo import fixture_conversations


class ReviewIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.store = Store(self.base / 'home')
        source = self.base / 'ordinary.json'
        source.write_text(json.dumps(fixture_conversations()[:1], ensure_ascii=False), encoding='utf-8')
        importer.import_source(self.store, source)
        self.cid = self.store.one('SELECT id FROM conversations')['id']
        self.messages = self.store.rows('SELECT * FROM messages ORDER BY id')

    def tearDown(self):
        self.temp.cleanup()

    def mark_complete(self, store=None):
        store = store or self.store
        cid = store.one('SELECT id FROM conversations')['id']
        for message in store.rows('SELECT * FROM messages'):
            review.set_message_review(store, message['id'], 'no_archive', '测试用户确认：无长期独特信息。')
        review.set_review(store, cid, semantic_reviewed=True, reverse_reviewed=True, reason='测试用户已逐条检查及反向核验。')
        return cid

    def candidate_payload(self):
        package = review.export_analysis_package(self.store, [self.cid])
        message = self.messages[0]
        candidate = {'id': 'candidate_one', 'type': 'knowledge', 'title': '待审观点', 'status': 'pending', 'evidence_type': 'observation', 'body': '这是由用户核验的测试草稿。', 'sources': [{'message_id': message['id'], 'quote': message['body']}], 'related_ids': [], 'conflicts': [], 'unresolved_questions': []}
        return {'schema_version': 1, 'batch_id': 'candidate_batch', 'package_id': package['package_id'], 'candidates': [candidate], 'relations': [], 'conflicts': [], 'unresolved_questions': []}

    def test_human_decision_is_independent_of_candidate_evidence(self):
        self.mark_complete()
        backup.create_backup(self.store)
        self.assertEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')
        review.set_review(self.store, self.cid, decision='cleanup_approved', reason='测试用户确认清理候选。')
        report = review.conversation_report(self.store, self.cid)
        self.assertEqual(report['recommendation'], '可清理候选')
        self.assertEqual(report['human_review']['decision'], 'cleanup_approved')
        review.set_review(self.store, self.cid, decision='keep', reason='测试用户决定仍保留。')
        self.assertEqual(review.conversation_report(self.store, self.cid)['human_review']['decision'], 'keep')

    def test_source_and_backup_hashes_are_rechecked_live(self):
        self.mark_complete()
        created = backup.create_backup(self.store)
        self.assertEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')
        batch = self.store.one('SELECT * FROM batches')
        source = safe_path(self.store.root, batch['source_path'])
        previous = source.read_bytes()
        source.chmod(stat.S_IREAD | stat.S_IWRITE)
        source.write_bytes(previous + b' ')
        self.assertNotEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')
        source.write_bytes(previous)
        self.assertEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')
        copied = safe_path(Path(created['path']), batch['source_path'])
        copied.chmod(stat.S_IREAD | stat.S_IWRITE)
        copied.write_bytes(previous + b'broken')
        self.assertNotEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')
        with self.assertRaises(ValueError):
            backup.verify_backup(self.store, created['id'])

    def test_directory_snapshot_is_recoverable_and_can_reach_candidate(self):
        directory = self.base / 'documents'
        directory.mkdir()
        (directory / 'old.md').write_text('旧方案尚未决定采用，只作为历史。', encoding='utf-8')
        store = Store(self.base / 'directory-home')
        importer.import_source(store, directory, family='codex')
        cid = self.mark_complete(store)
        created = backup.create_backup(store)
        report = review.conversation_report(store, cid)
        self.assertEqual(report['recommendation'], '可清理候选', report['risks'])
        batch = store.one('SELECT * FROM batches')
        snapshot = safe_path(store.root, batch['source_path']) / 'snapshot.json'
        original = snapshot.read_bytes()
        snapshot.chmod(stat.S_IREAD | stat.S_IWRITE)
        data = json.loads(original)
        data['excluded'].append({'path': 'forged', 'reason': 'not real'})
        snapshot.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        self.assertNotEqual(review.conversation_report(store, cid)['recommendation'], '可清理候选')

    def test_failed_multi_candidate_approval_rolls_back_files_and_database(self):
        payload = self.candidate_payload()
        second = copy.deepcopy(payload['candidates'][0])
        second.update(id='candidate_two', title='第二条草稿')
        payload['candidates'].append(second)
        payload['relations'].append({'id': 'relation_one', 'from_id': 'candidate_one', 'to_id': 'candidate_two', 'relation': 'related_to', 'sources': [self.messages[0]['id']], 'status': 'pending'})
        review.stage_candidates(self.store, payload)
        with patch.object(knowledge, 'save_relation', side_effect=RuntimeError('injected write failure')):
            with self.assertRaises(RuntimeError):
                review.approve_candidates(self.store, payload['batch_id'])
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM entries')['n'], 0)
        self.assertFalse((self.store.vault / 'knowledge' / 'candidate_one.md').exists())
        self.assertFalse((self.store.vault / 'knowledge' / 'candidate_two.md').exists())
        self.assertEqual(self.store.one('SELECT status FROM candidate_batches')['status'], 'pending')
        review.approve_candidates(self.store, payload['batch_id'])
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM entries')['n'], 2)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM relations')['n'], 1)
        self.assertNotEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')

    def test_bad_external_yaml_keeps_source_links_and_blocks_coverage(self):
        message = self.messages[0]
        entry = knowledge.save_entry(self.store, {'id': 'entry', 'type': 'knowledge', 'status': 'confirmed', 'sources': [{'message_id': message['id'], 'quote': message['body']}], 'related_ids': []}, '测试归档')
        review.set_message_review(self.store, message['id'], 'archived', '测试用户核验归档。')
        path = safe_path(self.store.vault, entry['path'])
        path.write_text('---\nid: [broken\n---\ninvalid external file', encoding='utf-8')
        result = knowledge.reindex(self.store)
        self.assertTrue(result['errors'])
        self.assertIsNotNone(self.store.one('SELECT * FROM entry_sources WHERE message_id=?', (message['id'],)))
        report = review.conversation_report(self.store, self.cid)
        self.assertIn(message['id'], {m['id'] for m in report['uncovered']})

    def test_topic_split_is_transactional_and_merge_is_reversible(self):
        topic_a = knowledge.create_topic(self.store, '项目方案', ['方案'])
        topic_b = knowledge.create_topic(self.store, '项目感受')
        knowledge.assign_topic(self.store, topic_a['id'], [self.cid])
        before = self.store.rows('SELECT * FROM topics ORDER BY id')
        with self.assertRaises(ValueError):
            knowledge.split_topic(self.store, topic_a['id'], '无效拆分', ['not-a-conversation'])
        self.assertEqual(self.store.rows('SELECT * FROM topics ORDER BY id'), before)
        knowledge.merge_topics(self.store, topic_a['id'], topic_b['id'])
        self.assertIsNone(self.store.one('SELECT * FROM topics WHERE id=?', (topic_a['id'],)))
        knowledge.undo_topic_operation(self.store)
        self.assertEqual(self.store.rows('SELECT * FROM topics ORDER BY id'), before)
        self.assertTrue(self.store.one('SELECT * FROM conversation_topics WHERE conversation_id=? AND topic_id=?', (self.cid, topic_a['id'])))

    def test_approved_top_level_unresolved_questions_remain_visible(self):
        payload = self.candidate_payload()
        payload['unresolved_questions'] = ['这条旧观念是否已不再有效？']
        review.stage_candidates(self.store, payload)
        review.approve_candidates(self.store, payload['batch_id'])
        entry = knowledge.get_entry(self.store, payload['candidates'][0]['id'])
        self.assertIn('这条旧观念是否已不再有效？', entry['metadata']['unresolved_questions'])
        report = review.conversation_report(self.store, self.cid)
        self.assertIn(payload['batch_id'], report['pending_candidate_batches'])

    def test_coded_message_suggestions_need_user_approval_and_separate_semantic_review(self):
        payload = self.candidate_payload()
        payload['candidates'] = []
        payload['message_reviews'] = [{'message_id': m['id'], 'disposition': 'no_archive', 'rationale': '合成测试模拟Codex候选：单位换算，无长期独特信息，供用户核验。'} for m in self.messages]
        staged = review.stage_candidates(self.store, payload)
        self.assertEqual(staged['coverage_audit']['omitted_message_ids'], [])
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM review_items')['n'], 0)
        review.approve_candidates(self.store, payload['batch_id'])
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM review_items')['n'], len(self.messages))
        report = review.conversation_report(self.store, self.cid)
        self.assertEqual(report['recommendation'], '尚未检查')
        self.assertFalse(report['human_review']['semantic_reviewed'])
        self.assertFalse(report['human_review']['reverse_reviewed'])
        review.set_review(self.store, self.cid, semantic_reviewed=True, reverse_reviewed=True, reason='合成测试模拟用户另行核验候选及所有原文。')
        backup.create_backup(self.store)
        self.assertEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')

    def test_archive_message_suggestion_is_applied_only_with_verified_actual_entry(self):
        payload = self.candidate_payload()
        payload['message_reviews'] = [{'message_id': self.messages[0]['id'], 'disposition': 'archived', 'rationale': '测试用户批准候选条目，核验了这条原文中的全部独特信息。'}]
        staged = review.stage_candidates(self.store, payload)
        self.assertEqual(staged['coverage_audit']['omitted_message_ids'], sorted(m['id'] for m in self.messages[1:]))
        review.approve_candidates(self.store, payload['batch_id'])
        item = self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.messages[0]['id'],))
        self.assertEqual(item['disposition'], 'archived')
        self.assertEqual(item['snapshot_hash'], self.messages[0]['content_hash'])
        report = review.conversation_report(self.store, self.cid)
        self.assertTrue(next(m for m in report['messages'] if m['id'] == self.messages[0]['id'])['covered'])
        self.assertEqual(report['uncovered_count'], len(self.messages) - 1)

    def test_message_suggestion_cannot_archive_without_destination_or_unknown_source(self):
        payload = self.candidate_payload()
        payload['candidates'] = []
        payload['message_reviews'] = [{'message_id': self.messages[0]['id'], 'disposition': 'archived', 'rationale': '没有去向的错误建议。'}]
        with self.assertRaises(ValueError):
            review.stage_candidates(self.store, payload)
        payload['message_reviews'][0].update(message_id='unknown-source', disposition='no_archive')
        with self.assertRaises(ValueError):
            review.stage_candidates(self.store, payload)


if __name__ == '__main__':
    unittest.main()
