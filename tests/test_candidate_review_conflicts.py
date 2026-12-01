"""Review candidates respect newer human work and the current authoritative resolution."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from app import backup, importer, knowledge, review
from app.store import Store, safe_path
from scripts.demo import fixture_conversations


class CandidateReviewConflictTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.store = Store(self.base / 'home')
        self.raw = fixture_conversations()[:1]
        source = self.base / 'source.json'
        source.write_text(json.dumps(self.raw, ensure_ascii=False), encoding='utf-8')
        importer.import_source(self.store, source)
        self.cid = self.store.one('SELECT id FROM conversations')['id']
        self.messages = self.store.rows('SELECT * FROM messages ORDER BY id')

    def tearDown(self):
        self.temp.cleanup()

    def payload(self, *, archive=True, question=False):
        package = review.export_analysis_package(self.store, [self.cid])
        message = self.messages[0]
        candidates = []
        if archive:
            candidates.append({'id': 'reviewed_entry', 'type': 'knowledge', 'title': '合成待审归档',
                               'status': 'pending', 'evidence_type': 'observation', 'body': '测试用户核对的合成归档。',
                               'sources': [{'message_id': message['id'], 'quote': message['body']}],
                               'related_ids': [], 'conflicts': [], 'unresolved_questions': []})
        return {'schema_version': 1, 'batch_id': 'review_batch', 'package_id': package['package_id'],
                'candidates': candidates, 'relations': [], 'conflicts': [],
                'unresolved_questions': ['旧问题是否仍然有效？'] if question else [],
                'message_reviews': [{'message_id': message['id'], 'disposition': 'no_archive',
                                     'rationale': '这是待测试用户批准的无需归档建议。'}]}

    def resolve_in_editor(self, entry_id, *, sources=None):
        entry = knowledge.get_entry(self.store, entry_id)
        metadata = entry['metadata']
        metadata['unresolved_questions'] = []
        if sources is not None:
            metadata['sources'] = sources
        path = safe_path(self.store.vault, entry['path'])
        path.write_text('---\n' + yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False)
                        + '---\n\n' + entry['body'] + '\n测试用户已经核对并关闭此问题。\n', encoding='utf-8')
        result = knowledge.reindex(self.store)
        self.assertFalse(result['errors'])
        return path

    def assert_pending_question(self, present=True):
        pending = review.conversation_report(self.store, self.cid)['pending_candidate_batches']
        self.assertEqual('review_batch' in pending, present)

    def test_stage_rejects_human_judgement_added_or_changed_since_export(self):
        payload = self.payload()
        review.set_message_review(self.store, self.messages[0]['id'], 'pending', '新人工决定：需要保留继续检查。')
        with self.assertRaisesRegex(ValueError, '版本冲突'):
            review.stage_candidates(self.store, payload)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM candidate_batches')['n'], 0)
        payload = self.payload()
        review.set_message_review(self.store, self.messages[0]['id'], 'pending', '同一状态下，人工已经更新了处理依据。')
        with self.assertRaisesRegex(ValueError, '版本冲突'):
            review.stage_candidates(self.store, payload)

    def test_approval_conflict_preserves_manual_state_before_any_markdown_write(self):
        payload = self.payload()
        review.stage_candidates(self.store, payload)
        review.set_message_review(self.store, self.messages[0]['id'], 'pending', '人工在暂存后明确要求继续核对。')
        with patch.object(knowledge, 'save_entry', wraps=knowledge.save_entry) as save:
            with self.assertRaisesRegex(ValueError, '版本冲突'):
                review.approve_candidates(self.store, payload['batch_id'])
            save.assert_not_called()
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM entries')['n'], 0)
        self.assertFalse((self.store.vault / 'knowledge' / 'reviewed_entry.md').exists())
        self.assertEqual(self.store.one('SELECT status FROM candidate_batches')['status'], 'pending')
        current = self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.messages[0]['id'],))
        self.assertEqual(current['rationale'], '人工在暂存后明确要求继续核对。')

    def test_unchanged_baseline_and_other_messages_do_not_block_approval(self):
        review.set_message_review(self.store, self.messages[0]['id'], 'pending', '已在分析包中的人工依据。')
        payload = self.payload(archive=False)
        self.assertGreater(len(self.messages), 1)
        review.set_message_review(self.store, self.messages[1]['id'], 'pending', '不在本批处理建议中的另一条人工判断。')
        review.stage_candidates(self.store, payload)
        review.approve_candidates(self.store, payload['batch_id'])
        proposed = self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.messages[0]['id'],))
        untouched = self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.messages[1]['id'],))
        self.assertEqual(proposed['disposition'], 'no_archive')
        self.assertEqual(untouched['rationale'], '不在本批处理建议中的另一条人工判断。')

    def test_approval_rechecks_baseline_under_transaction_before_writing_files(self):
        payload = self.payload()
        review.stage_candidates(self.store, payload)
        validate = review._validate_candidates

        def author_changes_after_preflight(store, value):
            package = validate(store, value)
            review.set_message_review(store, self.messages[0]['id'], 'pending', '预检查后发生的新人工判断。')
            return package

        with patch.object(review, '_validate_candidates', side_effect=author_changes_after_preflight):
            with patch.object(knowledge, 'save_entry', wraps=knowledge.save_entry) as save:
                with self.assertRaisesRegex(ValueError, '版本冲突'):
                    review.approve_candidates(self.store, payload['batch_id'])
                save.assert_not_called()
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM entries')['n'], 0)

    def test_explicit_resolution_in_current_markdown_releases_old_batch_question(self):
        payload = self.payload(question=True)
        review.stage_candidates(self.store, payload)
        review.approve_candidates(self.store, payload['batch_id'])
        self.assert_pending_question()
        self.resolve_in_editor('reviewed_entry')
        self.assert_pending_question(False)
        for message in self.messages:
            disposition = 'archived' if message['id'] == self.messages[0]['id'] else 'no_archive'
            review.set_message_review(self.store, message['id'], disposition, '测试用户核对了当前归档或无需归档的依据。')
        review.set_review(self.store, self.cid, semantic_reviewed=True, reverse_reviewed=True,
                          reason='测试用户核对问题已解决、原文覆盖和附件。')
        backup.create_backup(self.store)
        self.assertEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')

    def test_missing_corrupt_or_unmapped_authority_never_erases_unresolved_risk(self):
        payload = self.payload(question=True)
        review.stage_candidates(self.store, payload)
        review.approve_candidates(self.store, payload['batch_id'])
        path = self.resolve_in_editor('reviewed_entry')
        self.assert_pending_question(False)
        path.write_text(path.read_text(encoding='utf-8') + '\n未索引的外部改动。', encoding='utf-8')
        self.assert_pending_question()
        knowledge.reindex(self.store)
        self.assert_pending_question(False)
        self.resolve_in_editor('reviewed_entry', sources=[])
        self.assert_pending_question()
        path.write_text('---\nid: [broken\n---\n错误的外部文件', encoding='utf-8')
        self.assertTrue(knowledge.reindex(self.store)['errors'])
        self.assert_pending_question()
        path.unlink()
        knowledge.reindex(self.store)
        self.assert_pending_question()

    def test_all_authoritative_destinations_must_explicitly_resolve_question(self):
        payload = self.payload(question=True)
        other = copy.deepcopy(payload['candidates'][0])
        other.update(id='other_entry', title='另一份合成归档')
        payload['candidates'].append(other)
        review.stage_candidates(self.store, payload)
        review.approve_candidates(self.store, payload['batch_id'])
        self.resolve_in_editor('reviewed_entry')
        self.assert_pending_question()
        self.resolve_in_editor('other_entry')
        self.assert_pending_question(False)

    def test_question_without_archive_stays_scoped_after_source_update(self):
        payload = self.payload(archive=False, question=True)
        review.stage_candidates(self.store, payload)
        review.approve_candidates(self.store, payload['batch_id'])
        self.assert_pending_question()
        updated = copy.deepcopy(self.raw)
        node = next(n for n in updated[0]['mapping'].values() if n.get('message'))
        node['message']['content']['parts'][0] += '新增内容使旧分析包失效。'
        source = self.base / 'updated.json'
        source.write_text(json.dumps(updated, ensure_ascii=False), encoding='utf-8')
        importer.import_source(self.store, source)
        self.assert_pending_question()
        with self.assertRaisesRegex(ValueError, '来源已更新'):
            review._load_package(self.store, payload['package_id'])


if __name__ == '__main__':
    unittest.main()
