"""Granular human decisions use disposable fictional sources, never the real vault."""
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from scripts.demo import fixture_conversations


class GranularCandidateApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = self.base / 'home'
        self.app = create_app(self.home)
        self.store = self.app.state.store
        inputs = self.base / 'inputs'
        inputs.mkdir()
        self.store.set_setting('import_roots', [str(inputs)])
        source = inputs / 'conversations.json'
        source.write_text(json.dumps(fixture_conversations()[:2], ensure_ascii=False), encoding='utf-8')
        self.client = TestClient(self.app, base_url='http://127.0.0.1')
        self.headers = {'X-CSRF-Token': self.client.get('/api/session').json()['csrf']}
        preview = self.post('import-preview', {'path': str(source)}).json()
        self.cid = next(c['id'] for c in preview['conversations'] if c['original_id'] == 'ordinary')
        self.post('import', {'path': str(source), 'source_sha': preview['source_sha'], 'selected_ids': [self.cid]})
        self.messages = self.client.get('/api/chats/' + self.cid).json()['messages']
        self.mid0, self.mid1 = (m['id'] for m in self.messages)
        package = self.post('analysis-package', {'conversation_ids': [self.cid]}).json()
        self.bid = 'granular_synthetic_batch'
        candidates = []
        for index, name in enumerate(('draft_a', 'draft_b')):
            message = self.messages[index]
            candidates.append({'id': name, 'type': 'knowledge', 'title': '合成草稿' + name,
                               'status': 'pending', 'evidence_type': 'observation',
                               'body': '仅用于临时测试的虚构归档。',
                               'sources': [{'message_id': message['id'], 'quote': message['body']}],
                               'related_ids': ['draft_b'] if index == 0 else [],
                               'conflicts': [], 'unresolved_questions': []})
        self.payload = {'schema_version': 1, 'batch_id': self.bid, 'package_id': package['package_id'],
                        'candidates': candidates, 'conflicts': [], 'unresolved_questions': [],
                        'relations': [{'id': 'relation_ab', 'from_id': 'draft_a', 'to_id': 'draft_b',
                                       'relation': 'related_to', 'sources': [self.mid0], 'status': 'pending'}],
                        'message_reviews': [
                            {'message_id': self.mid0, 'disposition': 'archived', 'rationale': '合成测试内容应有实际归档。'},
                            {'message_id': self.mid1, 'disposition': 'no_archive', 'rationale': '合成测试判断：无需长期保存。'}]}
        self.post('candidates', self.payload)
        self.original_batch = self.store.one('SELECT payload_json,digest FROM candidate_batches WHERE id=?', (self.bid,))

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def post(self, path, payload, expected=200):
        response = self.client.post('/api/' + path, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.text)
        return response

    def choose(self, action='approve', candidates=None, messages=None, relations=None, reason='', expected=200):
        return self.post('candidates/' + self.bid + '/items',
                         {'action': action, 'candidate_ids': candidates or [], 'message_ids': messages or [],
                          'relation_ids': relations or [], 'reason': reason}, expected)

    def state(self):
        response = self.client.get('/api/candidates/' + self.bid + '/state')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def counts(self):
        return {table: self.store.one('SELECT COUNT(*) n FROM ' + table)['n']
                for table in ('entries', 'relations', 'review_items', 'candidate_item_reviews', 'versions')}

    def assert_batch_unchanged(self):
        self.assertEqual(self.original_batch,
                         self.store.one('SELECT payload_json,digest FROM candidate_batches WHERE id=?', (self.bid,)))

    def test_approve_one_draft_does_not_approve_linked_items(self):
        self.choose(candidates=['draft_a'])
        state = self.state()
        self.assertEqual(state['status'], 'partial')
        self.assertEqual(state['remaining_count'], 4)
        self.assertEqual(state['counts']['candidate'], {'total': 2, 'pending': 1, 'approved': 1, 'rejected': 0})
        self.assertEqual(state['items']['candidate']['draft_b']['status'], 'pending')
        self.assertTrue(all(item['status'] == 'pending' for item in state['items']['message'].values()))
        self.assertEqual(state['items']['relation']['relation_ab']['status'], 'pending')
        self.assertEqual(self.counts(), {'entries': 1, 'relations': 0, 'review_items': 0,
                                        'candidate_item_reviews': 1, 'versions': 0})
        entry = self.client.get('/api/entries/draft_a').json()
        self.assertEqual(entry['metadata']['related_ids'], [])
        self.assertEqual(entry['metadata']['pending_related_ids'], ['draft_b'])
        self.assertEqual(state['items']['candidate']['draft_a']['result']['unresolved_related_ids'], ['draft_b'])
        self.assert_batch_unchanged()

    def test_single_no_archive_suggestion_does_not_pass_semantic_gates(self):
        self.choose(messages=[self.mid1])
        row = self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.mid1,))
        self.assertEqual(row['disposition'], 'no_archive')
        self.assertEqual(self.counts()['review_items'], 1)
        self.assertEqual(self.counts()['entries'], 0)
        state = self.state()
        self.assertEqual(state['items']['message'][self.mid0]['status'], 'pending')
        report = self.client.get('/api/chats/' + self.cid).json()['report']
        self.assertFalse(report['human_review']['semantic_reviewed'])
        self.assertFalse(report['human_review']['reverse_reviewed'])
        self.assertEqual(report['recommendation'], '尚未检查')

    def test_missing_archive_and_relation_dependencies_refuse_without_mutation(self):
        before = self.counts()
        response = self.choose(messages=[self.mid0], expected=400)
        self.assertIn('归档', response.json()['error'])
        response = self.choose(relations=['relation_ab'], expected=400)
        self.assertIn('关系端点', response.json()['error'])
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.state()['status'], 'pending')
        self.choose(candidates=['draft_a'])
        before = self.counts()
        self.choose(relations=['relation_ab'], expected=400)
        self.assertEqual(self.counts(), before)
        self.assert_batch_unchanged()

    def test_failed_selection_rolls_back_written_markdown_and_item_decisions(self):
        before = self.counts()
        # B references the second message; it cannot be a destination for the first.
        self.choose(candidates=['draft_b'], messages=[self.mid0], expected=400)
        self.assertEqual(self.counts(), before)
        self.assertFalse((self.store.vault / 'knowledge' / 'draft_b.md').exists())
        self.assertEqual(self.state()['status'], 'pending')
        self.assert_batch_unchanged()

    def test_rejection_requires_reason_and_persists_across_app_reload(self):
        self.choose('reject', candidates=['draft_b'], reason='  ', expected=400)
        self.assertEqual(self.state()['items']['candidate']['draft_b']['status'], 'pending')
        reason = '合成测试：证据不足，暂不收录。'
        self.choose('reject', candidates=['draft_b'], reason=reason)
        with TestClient(create_app(self.home), base_url='http://127.0.0.1') as reloaded:
            state = reloaded.get('/api/candidates/' + self.bid + '/state').json()
        item = state['items']['candidate']['draft_b']
        self.assertEqual(item['status'], 'rejected')
        self.assertEqual(item['reason'], reason)
        self.assertTrue(item['reviewed_at'])
        self.assertEqual(state['items']['candidate']['draft_a']['status'], 'pending')
        self.assertEqual(self.counts()['entries'], 0)
        self.assert_batch_unchanged()

    def test_bulk_approval_processes_only_remaining_items_and_keeps_prior_decisions(self):
        self.choose(candidates=['draft_a'])
        saved = self.store.one('SELECT body_hash,updated_at FROM entries WHERE id=?', ('draft_a',))
        self.choose(messages=[self.mid1])
        message_review = self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.mid1,))
        self.choose('reject', candidates=['draft_b'], reason='合成测试：拒绝第二篇。')
        self.choose('reject', relations=['relation_ab'], reason='合成测试：缺少第二个归档端点。')
        result = self.post('candidates/' + self.bid + '/approve', {}).json()
        self.assertEqual(result['processed_count'], 1)
        self.assertEqual(self.store.one('SELECT body_hash,updated_at FROM entries WHERE id=?', ('draft_a',)), saved)
        self.assertEqual(self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.mid1,)), message_review)
        state = self.state()
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['remaining_count'], 0)
        self.assertEqual(state['items']['candidate']['draft_b']['status'], 'rejected')
        self.assertEqual(state['items']['candidate']['draft_a']['result']['unresolved_related_ids'], ['draft_b'])
        self.assertEqual(self.counts()['review_items'], 2)
        self.assertEqual(self.counts()['relations'], 0)
        before = self.counts()
        self.choose(candidates=['draft_a'], expected=400)
        self.assertEqual(self.counts(), before)
        with TestClient(create_app(self.home), base_url='http://127.0.0.1') as reloaded:
            self.assertEqual(reloaded.get('/api/candidates/' + self.bid + '/state').json(), state)
        self.assert_batch_unchanged()

    def test_manual_message_change_conflicts_only_with_selected_suggestion(self):
        self.choose(candidates=['draft_a'])
        self.post('review/' + self.cid, {'action': 'message', 'message_id': self.mid0,
                  'disposition': 'no_archive', 'rationale': '合成用户在候选暂存之后另作判断。'})
        manual = self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.mid0,))
        response = self.choose(messages=[self.mid0], expected=409)
        self.assertIn('冲突', response.json()['error'])
        self.assertEqual(self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.mid0,)), manual)
        self.assertEqual(self.state()['items']['message'][self.mid0]['status'], 'pending')
        self.choose(candidates=['draft_b'])
        self.assertEqual(self.counts()['entries'], 2)
        self.assertEqual(self.state()['items']['candidate']['draft_a']['result']['unresolved_related_ids'], [])
        self.assertEqual(self.store.one('SELECT * FROM review_items WHERE message_id=?', (self.mid0,)), manual)

    def test_relation_can_be_approved_after_both_endpoints_without_message_cascade(self):
        self.choose(candidates=['draft_a', 'draft_b'])
        self.choose(relations=['relation_ab'])
        self.assertEqual(self.counts()['relations'], 1)
        self.assertEqual(self.counts()['review_items'], 0)
        self.assertEqual(self.state()['items']['relation']['relation_ab']['status'], 'approved')
        self.assertTrue(all(i['status'] == 'pending' for i in self.state()['items']['message'].values()))


if __name__ == '__main__':
    unittest.main()
