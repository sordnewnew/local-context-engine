"""Small human selections must not silently approve the rest of a batch."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import backup, importer, knowledge, review
from app.candidate_review import withdraw_relation
from app.store import Store, digest, safe_path
from scripts.demo import fixture_conversations


class GranularReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.store = Store(self.base / 'home')
        source = self.base / 'source.json'
        source.write_text(json.dumps(fixture_conversations()[:1], ensure_ascii=False), encoding='utf-8')
        importer.import_source(self.store, source)
        self.cid = self.store.one('SELECT id FROM conversations')['id']
        self.messages = self.store.rows('SELECT * FROM messages ORDER BY id')
        package = review.export_analysis_package(self.store, [self.cid])
        drafts = []
        for index, message in enumerate(self.messages):
            drafts.append({'id': 'draft_' + str(index), 'type': 'knowledge', 'title': '合成草稿' + str(index),
                           'status': 'pending', 'evidence_type': 'observation', 'body': '供人工核对的合成归档。',
                           'sources': [{'message_id': message['id'], 'quote': message['body']}],
                           'related_ids': ['draft_' + str(1 - index)], 'conflicts': [], 'unresolved_questions': []})
        self.payload = {'schema_version': 1, 'batch_id': 'granular_batch', 'package_id': package['package_id'],
                        'candidates': drafts, 'conflicts': [], 'unresolved_questions': [],
                        'relations': [{'id': 'related_drafts', 'from_id': 'draft_0', 'to_id': 'draft_1',
                                       'relation': 'related_to', 'sources': [self.messages[0]['id']], 'status': 'pending'}],
                        'message_reviews': [{'message_id': m['id'], 'disposition': 'archived' if i == 0 else 'no_archive',
                                             'rationale': '合成测试中的用户待核验依据。'} for i, m in enumerate(self.messages)]}
        review.stage_candidates(self.store, self.payload)
        self.original = self.store.one('SELECT * FROM candidate_batches')

    def tearDown(self):
        self.temp.cleanup()

    def state(self):
        return review.batch_review_state(self.store, 'granular_batch')

    def decide(self, action='approve', candidates=None, messages=None, relations=None, reason=''):
        return review.review_selected(self.store, 'granular_batch', action,
                                      candidates, messages, relations, reason)

    def count(self, table):
        return self.store.one('SELECT COUNT(*) n FROM ' + table)['n']

    def test_one_draft_does_not_approve_messages_relations_or_human_review(self):
        result = self.decide(candidates=['draft_0'])
        state = self.state()
        self.assertEqual(state['status'], 'partial')
        self.assertEqual(state['remaining_count'], 4)
        self.assertEqual(state['counts']['candidate'], {'total': 2, 'pending': 1, 'approved': 1, 'rejected': 0})
        self.assertEqual(self.count('entries'), 1)
        for table in ('relations', 'review_items', 'reviews'):
            self.assertEqual(self.count(table), 0)
        entry = knowledge.get_entry(self.store, 'draft_0')
        self.assertEqual(entry['metadata']['related_ids'], [])
        self.assertEqual(entry['metadata']['pending_related_ids'], ['draft_1'])
        self.assertEqual(result['unresolved_references'], [{'candidate_id': 'draft_0', 'related_ids': ['draft_1']}])
        self.assertIn('granular_batch', review.conversation_report(self.store, self.cid)['pending_candidate_batches'])
        self.assertEqual(self.store.one('SELECT payload_json,digest FROM candidate_batches'),
                         {k: self.original[k] for k in ('payload_json', 'digest')})

    def test_reject_one_requires_reason_and_survives_reload_without_coverage(self):
        with self.assertRaisesRegex(ValueError, '拒绝'):
            self.decide('reject', candidates=['draft_0'])
        self.decide('reject', candidates=['draft_0'], reason='历史依据不足，保留原文待查。')
        self.store = Store(self.store.root)
        item = self.state()['items']['candidate']['draft_0']
        self.assertEqual(item['status'], 'rejected')
        self.assertIn('历史依据不足', item['reason'])
        self.assertEqual(self.state()['remaining_count'], 4)
        self.assertEqual(self.count('entries'), 0)
        self.assertEqual(self.count('review_items'), 0)
        self.assertEqual(review.conversation_report(self.store, self.cid)['uncovered_count'], 2)
        self.assertTrue(self.count('review_history'))

    def test_remainder_approval_does_not_rewrite_previously_approved_files(self):
        self.decide(candidates=['draft_0'])
        path = safe_path(self.store.vault, knowledge.get_entry(self.store, 'draft_0')['path'])
        before = path.read_bytes()
        result = review.approve_candidates(self.store, 'granular_batch')
        self.assertEqual(result['status'], 'approved')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.count('entries'), 2)
        self.assertEqual(self.count('relations'), 1)
        self.assertEqual(self.count('review_items'), 2)
        self.assertEqual(self.count('candidate_item_reviews'), 5)
        self.assertEqual(self.state()['items']['candidate']['draft_0']['result']['unresolved_related_ids'], [])
        with self.assertRaisesRegex(ValueError, '已处理'):
            review.approve_candidates(self.store, 'granular_batch')
        with self.assertRaisesRegex(ValueError, '已审核'):
            self.decide(candidates=['draft_0'])
        self.assertEqual(self.count('candidate_item_reviews'), 5)

    def test_dependencies_cannot_cascade_and_any_failed_selection_rolls_back(self):
        with self.assertRaisesRegex(ValueError, '归档'):
            self.decide(messages=[self.messages[0]['id']])
        with self.assertRaisesRegex(ValueError, '关系端点'):
            self.decide(candidates=['draft_0'], relations=['related_drafts'])
        self.assertEqual(self.count('entries'), 0)
        self.assertEqual(self.count('candidate_item_reviews'), 0)
        # This failure happens after a different selected draft was already written.
        with self.assertRaisesRegex(ValueError, '归档'):
            self.decide(candidates=['draft_1'], messages=[self.messages[0]['id']])
        self.assertFalse((self.store.vault / 'knowledge' / 'draft_1.md').exists())
        self.assertEqual(self.count('entries'), 0)
        self.assertEqual(self.count('review_history'), 0)
        self.assertEqual(self.state()['status'], 'pending')
        with patch.object(knowledge, 'save_relation', side_effect=RuntimeError('injected')):
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                self.decide(candidates=['draft_0', 'draft_1'], relations=['related_drafts'])
        self.assertEqual(self.count('entries'), 0)
        self.assertEqual(self.count('candidate_item_reviews'), 0)
        self.assertFalse((self.store.vault / 'knowledge' / 'draft_0.md').exists())

    def test_message_approval_is_independent_and_old_baselines_are_not_replayed(self):
        self.decide(messages=[self.messages[1]['id']])
        first = self.store.one('SELECT * FROM review_items')
        self.assertEqual(first['message_id'], self.messages[1]['id'])
        self.assertEqual(self.count('entries'), 0)
        review.approve_candidates(self.store, 'granular_batch')
        self.assertEqual(self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.messages[1]['id'],)), first)
        self.assertEqual(self.state()['status'], 'approved')

    def test_new_manual_baseline_blocks_only_selected_message_not_independent_draft(self):
        review.set_message_review(self.store, self.messages[1]['id'], 'pending', '用户另作判断，旧建议不能覆盖。')
        self.decide(candidates=['draft_0'])
        with self.assertRaisesRegex(ValueError, '版本冲突'):
            self.decide(messages=[self.messages[1]['id']])
        self.assertEqual(self.count('entries'), 1)
        self.assertEqual(self.state()['items']['message'][self.messages[1]['id']]['status'], 'pending')
        self.assertEqual(self.store.one('SELECT rationale FROM review_items')['rationale'], '用户另作判断，旧建议不能覆盖。')

    def test_source_changes_and_conflicts_are_limited_to_selected_items(self):
        # The full immutable batch was valid when staged. A later change to an
        # unrelated source cannot block a user's independent source-preserving draft.
        body = self.messages[1]['body'] + '后来补充了这条消息。'
        self.store.execute('UPDATE messages SET body=?,content_hash=? WHERE id=?', (body, digest(body), self.messages[1]['id']))
        self.decide(candidates=['draft_0'])
        with self.assertRaisesRegex(ValueError, '来源已更新'):
            self.decide(candidates=['draft_1'])
        self.assertEqual(self.state()['status'], 'partial')

    def test_mixed_completed_rejection_is_not_coverage_and_dangling_reference_blocks_cleanup(self):
        self.decide(candidates=['draft_0'])
        self.decide('reject', candidates=['draft_1'], relations=['related_drafts'], reason='无法确认另一草稿及其关系。')
        self.decide(messages=[m['id'] for m in self.messages])
        self.assertEqual(self.state()['status'], 'completed')
        self.assertEqual(self.state()['remaining_count'], 0)
        self.assertEqual(self.state()['items']['candidate']['draft_0']['result']['unresolved_related_ids'], ['draft_1'])
        review.set_review(self.store, self.cid, semantic_reviewed=True, reverse_reviewed=True, reason='合成用户完成逐消息审查。')
        backup.create_backup(self.store)
        report = review.conversation_report(self.store, self.cid)
        self.assertEqual(report['recommendation'], '待人工确认')
        self.assertTrue(any('问题没解决' in risk for risk in report['risks']))

    def test_deferred_reference_releases_only_after_approval_and_valid_current_file(self):
        self.decide(candidates=['draft_0'])
        self.decide(candidates=['draft_1'])
        self.assertEqual(self.state()['items']['candidate']['draft_0']['result']['unresolved_related_ids'], [])
        entry = knowledge.get_entry(self.store, 'draft_1')
        path = safe_path(self.store.vault, entry['path'])
        path.write_bytes(path.read_bytes() + b'\nexternal change')
        self.assertEqual(self.state()['items']['candidate']['draft_0']['result']['unresolved_related_ids'], ['draft_1'])
        knowledge.reindex(self.store)
        self.assertEqual(self.state()['items']['candidate']['draft_0']['result']['unresolved_related_ids'], [])

    def test_relation_can_be_approved_separately_after_its_endpoints(self):
        self.decide(candidates=['draft_0', 'draft_1'])
        self.decide(relations=['related_drafts'])
        self.assertEqual(self.count('relations'), 1)
        self.assertEqual(self.count('review_items'), 0)
        self.assertEqual(self.state()['counts']['message']['pending'], 2)

    def test_relation_evidence_preserves_exact_quote_and_optional_rationale(self):
        payload = copy.deepcopy(self.payload)
        payload['batch_id'] = 'quoted_relation_batch'
        relation = payload['relations'][0]
        first, second = self.messages
        quote = first['body'][:8]
        relation['sources'] = [{'message_id': first['id'], 'quote': quote}, second['id']]
        relation['rationale'] = '两条合成消息共同说明这项关系。'
        review.stage_candidates(self.store, payload)

        review.review_selected(self.store, payload['batch_id'], 'approve',
                               candidate_ids=['draft_0', 'draft_1'], relation_ids=[relation['id']])
        staged = self.store.one('SELECT payload_json FROM candidate_batches WHERE id=?', (payload['batch_id'],))
        self.assertEqual(json.loads(staged['payload_json'])['relations'], [relation])
        saved = self.store.one('SELECT source_json FROM relations WHERE id=?', (relation['id'],))
        self.assertEqual([(s['message_id'], s['quote']) for s in json.loads(saved['source_json'])],
                         [(first['id'], quote), (second['id'], '')])

    def test_relation_evidence_rejects_mismatched_quote_and_invalid_rationale(self):
        payload = copy.deepcopy(self.payload)
        payload['batch_id'] = 'invalid_relation_batch'
        relation = payload['relations'][0]
        message = self.messages[0]
        relation['sources'] = [{'message_id': message['id'], 'quote': '此摘录不在合成来源内'}]
        with self.assertRaisesRegex(ValueError, '来源摘录与原消息不一致'):
            review.stage_candidates(self.store, payload)

        relation['sources'][0]['quote'] = message['body']
        for invalid in ('   ', '据' * 301):
            with self.subTest(length=len(invalid)):
                relation['rationale'] = invalid
                with self.assertRaisesRegex(ValueError, 'rationale'):
                    review.stage_candidates(self.store, payload)
        self.assertEqual(self.count('candidate_batches'), 1)

    def test_withdrawn_relation_and_both_draft_links_are_excluded_from_approval(self):
        reason = '两份资料没有支持关系的证据。'
        state = withdraw_relation(self.store, 'granular_batch', 'related_drafts', reason)
        item = state['items']['relation']['related_drafts']
        self.assertEqual((item['status'], item['reason'], item['reviewed_at']), ('withdrawn', reason, None))
        self.assertEqual(state['counts']['relation'], {'total': 1, 'pending': 0, 'approved': 0, 'rejected': 0, 'withdrawn': 1})
        self.assertEqual(state['remaining_count'], 4)
        self.assertEqual(self.count('candidate_item_reviews'), 0)
        self.assertEqual(self.store.one('SELECT * FROM candidate_batches'), self.original)
        self.store = Store(self.store.root)
        self.assertEqual(self.state()['items']['candidate']['draft_0']['withdrawn_related_ids'], ['draft_1'])
        self.assertEqual(self.state()['items']['candidate']['draft_1']['withdrawn_related_ids'], ['draft_0'])
        with self.assertRaisesRegex(ValueError, '已撤回'):
            self.decide(candidates=['draft_0', 'draft_1'], relations=['related_drafts'])
        self.assertEqual(self.count('entries'), 0)
        self.assertEqual(review.approve_candidates(self.store, 'granular_batch')['status'], 'approved')
        self.assertEqual(self.count('relations'), 0)
        for draft_id in ('draft_0', 'draft_1'):
            metadata = knowledge.get_entry(self.store, draft_id)['metadata']
            self.assertEqual(metadata['related_ids'], [])
            self.assertNotIn('pending_related_ids', metadata)

    def test_withdrawal_does_not_overwrite_author_decision_or_persisted_reference(self):
        self.decide(candidates=['draft_0'])
        entry = knowledge.get_entry(self.store, 'draft_0')
        with self.assertRaisesRegex(ValueError, '获批档案'):
            withdraw_relation(self.store, 'granular_batch', 'related_drafts', '需要重新核对。')
        self.assertEqual(knowledge.get_entry(self.store, 'draft_0'), entry)
        self.decide('reject', relations=['related_drafts'], reason='作者拒绝该关系。')
        with self.assertRaisesRegex(ValueError, '已有决定'):
            withdraw_relation(self.store, 'granular_batch', 'related_drafts', '需要重新核对。')
        self.assertEqual(self.state()['items']['relation']['related_drafts']['reason'], '作者拒绝该关系。')
        self.assertEqual(self.count('candidate_relation_withdrawals'), 0)
        self.assertEqual(self.state()['status'], 'partial')

    def test_failure_after_atomic_file_write_reverts_file_and_index(self):
        with patch.object(knowledge, '_index', side_effect=RuntimeError('index failure after write')):
            with self.assertRaisesRegex(RuntimeError, 'index failure'):
                self.decide(candidates=['draft_0'])
        self.assertFalse((self.store.vault / 'knowledge' / 'draft_0.md').exists())
        self.assertEqual(self.count('entries'), 0)
        self.assertEqual(self.count('candidate_item_reviews'), 0)

    def test_single_selection_does_not_block_on_another_drafts_conflict(self):
        payload = copy.deepcopy(self.payload)
        payload.update(batch_id='conflicting_batch', relations=[], message_reviews=[])
        for index, draft in enumerate(payload['candidates']):
            draft['id'] = 'conflicting_' + str(index)
            draft['related_ids'] = []
        payload['candidates'][1]['conflicts'] = ['此草稿的断言与历史来源尚未核清。']
        review.stage_candidates(self.store, payload)
        review.review_selected(self.store, 'conflicting_batch', 'approve', ['conflicting_0'])
        with self.assertRaisesRegex(ValueError, '冲突'):
            review.review_selected(self.store, 'conflicting_batch', 'approve', ['conflicting_1'])
        self.assertEqual(self.count('entries'), 1)

    def test_empty_batch_can_be_explicitly_rejected_and_cannot_block_forever(self):
        payload = copy.deepcopy(self.payload)
        payload.update(batch_id='empty_batch', candidates=[], relations=[], message_reviews=[])
        review.stage_candidates(self.store, payload)
        result = review.reject_candidates(self.store, 'empty_batch', '没有可用建议，保留原文另行处理。')
        self.assertEqual(result['status'], 'rejected')
        with self.assertRaises(ValueError):
            review.approve_candidates(self.store, 'empty_batch')

    def test_exact_batch_reimport_remains_idempotent_after_partial_decisions(self):
        self.decide(candidates=['draft_0'])
        self.decide(messages=[self.messages[1]['id']])
        result = review.stage_candidates(self.store, copy.deepcopy(self.payload))
        self.assertTrue(result['duplicate'])
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(self.count('candidate_batches'), 1)
        self.assertEqual(self.count('entries'), 1)
        self.assertEqual(self.count('candidate_item_reviews'), 2)


if __name__ == '__main__':
    unittest.main()
