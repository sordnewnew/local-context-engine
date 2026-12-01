"""Exercise the endpoints used by the reduced UI using disposable fictional data."""
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from scripts.demo import fixture_conversations


class ReviewPageApiWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.app = create_app(self.base / 'home')
        self.store = self.app.state.store
        self.store.set_setting('import_roots', [str(self.base / 'inputs')])
        self.source = self.base / 'inputs' / 'conversations.json'
        self.source.parent.mkdir()
        self.source.write_text(json.dumps(fixture_conversations()[:2], ensure_ascii=False), encoding='utf-8')
        self.client = TestClient(self.app, base_url='http://127.0.0.1')
        self.headers = {'X-CSRF-Token': self.client.get('/api/session').json()['csrf']}
        preview = self.post('import-preview', {'path': str(self.source)}).json()
        self.cid = next(c['id'] for c in preview['conversations'] if c['original_id'] == 'ordinary')
        self.post('import', {'path': str(self.source), 'source_sha': preview['source_sha'], 'selected_ids': [self.cid]})
        self.messages = self.client.get('/api/chats/' + self.cid).json()['messages']

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def post(self, path, payload, expected=200):
        response = self.client.post('/api/' + path, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.text)
        return response

    def candidate_payload(self):
        package = self.post('analysis-package', {'conversation_ids': [self.cid]}).json()
        return {'schema_version': 1, 'batch_id': 'page_test_batch', 'package_id': package['package_id'],
                'candidates': [], 'relations': [], 'conflicts': [], 'unresolved_questions': []}

    def test_message_note_changes_only_explanation_and_never_refreshes_stale_coverage(self):
        url = 'review/' + self.cid
        first, second = self.messages

        def note(mid, text, expected=200):
            return self.post(url, {'action': 'message_note', 'message_id': mid, 'note': text}, expected)

        def row(mid):
            return self.store.one('SELECT * FROM review_items WHERE message_id=?', (mid,))

        self.assertIsNone(note(first['id'], '').json())
        self.assertIsNone(row(first['id']))
        pending = note(first['id'], '先记下需要回看的内容。').json()
        self.assertEqual(pending['disposition'], 'pending')
        cleared = note(first['id'], '').json()
        self.assertEqual(cleared, {**pending, 'rationale': ''})

        for message in self.messages:
            self.post(url, {'action': 'message', 'message_id': message['id'],
                           'disposition': 'no_archive', 'rationale': '合成用户已检查：无需长期保留。'})
        self.post(url, {'semantic_reviewed': True, 'reverse_reviewed': True,
                        'reason': '合成用户明确完成两次审阅。'})
        before = row(first['id'])
        human = self.store.one('SELECT * FROM reviews WHERE conversation_id=?', (self.cid,))
        original = self.store.one('SELECT * FROM messages WHERE id=?', (first['id'],))
        updated = note(first['id'], '更新说明，但不再次确认消息处理状态。').json()
        self.assertEqual(updated, {**before, 'rationale': '更新说明，但不再次确认消息处理状态。'})
        self.assertEqual(self.store.one('SELECT * FROM reviews WHERE conversation_id=?', (self.cid,)), human)
        self.assertEqual(self.store.one('SELECT * FROM messages WHERE id=?', (first['id'],)), original)
        history = self.store.rows('SELECT * FROM review_history WHERE conversation_id=?', (self.cid,))
        audit = next(h for h in history if json.loads(h['next_json']).get('action') == 'message_note'
                     and json.loads(h['next_json'])['rationale'] == updated['rationale'])
        self.assertEqual(json.loads(audit['previous_json']), before)
        self.assertEqual(json.loads(audit['next_json']), {**updated, 'action': 'message_note'})

        saved = self.post('entries', {'metadata': {'id': 'note_test_entry', 'type': 'knowledge',
                          'status': 'confirmed', 'title': '合成备注测试', 'related_ids': [],
                          'sources': [{'message_id': second['id'], 'quote': second['body']}]},
                          'body': '仅用于验证备注不会改写笔记。'}).json()
        canonical = self.store.vault / saved['path']
        canonical_bytes = canonical.read_bytes()
        self.post(url, {'action': 'message', 'message_id': second['id'],
                       'disposition': 'archived', 'rationale': '已检查合成笔记和来源。'})
        archived = row(second['id'])
        self.assertEqual(note(second['id'], '补充合成笔记的处理依据。').json(),
                         {**archived, 'rationale': '补充合成笔记的处理依据。'})
        for message in self.messages:
            before = row(message['id'])
            note(message['id'], '  ', expected=400)
            self.assertEqual(row(message['id']), before)
        note(first['id'], False, expected=400)
        self.post('review/not-this-chat', {'action': 'message_note', 'message_id': first['id'],
                                         'note': '不得写入其他聊天。'}, expected=400)

        changed = fixture_conversations()[:2]
        changed[0]['mapping']['ordinary-m1']['message']['content']['parts'][0] += ' 这是后来补充的新内容。'
        self.source.write_text(json.dumps(changed, ensure_ascii=False), encoding='utf-8')
        preview = self.post('import-preview', {'path': str(self.source)}).json()
        self.post('import', {'path': str(self.source), 'source_sha': preview['source_sha'], 'selected_ids': [self.cid]})
        stale = row(first['id'])
        human = self.store.one('SELECT * FROM reviews WHERE conversation_id=?', (self.cid,))
        imported = self.store.one('SELECT * FROM messages WHERE id=?', (first['id'],))
        note(first['id'], '只修改旧判断的备注；新原文仍须重新处理。')
        after = row(first['id'])
        self.assertEqual({k: v for k, v in after.items() if k != 'rationale'},
                         {k: v for k, v in stale.items() if k != 'rationale'})
        self.assertEqual(self.store.one('SELECT * FROM reviews WHERE conversation_id=?', (self.cid,)), human)
        self.assertEqual(self.store.one('SELECT * FROM messages WHERE id=?', (first['id'],)), imported)
        self.assertEqual(canonical.read_bytes(), canonical_bytes)
        actual = next(m for m in self.client.get('/api/chats/' + self.cid).json()['report']['messages'] if m['id'] == first['id'])
        self.assertFalse(actual['review_current'])
        self.assertFalse(actual['covered'])

    def test_quick_decision_preserves_optional_notes_until_explicitly_cleared(self):
        url = 'review/' + self.cid
        self.post(url, {'reason': '只用于查看上下文', 'exemption': '原有风险说明'})
        saved = self.post(url, {'decision': 'keep'}).json()
        self.assertEqual((saved['decision'], saved['reason'], saved['exemption']),
                         ('keep', '只用于查看上下文', '原有风险说明'))
        cleared = self.post(url, {'reason': '', 'exemption': ''}).json()
        self.assertEqual((cleared['decision'], cleared['reason'], cleared['exemption']), ('keep', '', ''))
        self.post(url, {'semantic_reviewed': True}, expected=400)
        report = self.client.get('/api/chats/' + self.cid).json()['report']
        self.assertFalse(report['human_review']['semantic_reviewed'])

    def test_search_archive_source_links_and_external_conflict_are_actionable(self):
        result = self.client.get('/api/search', params={'q': '公里'}).json()
        message = next(m for m in result['messages'] if m['role'] == 'user')
        metadata = {'id': 'page_entry', 'type': 'knowledge', 'status': 'confirmed', 'title': '合成测试归档',
                    'sources': [{'message_id': message['id'], 'quote': message['body']}], 'related_ids': []}
        saved = self.post('entries', {'metadata': metadata, 'body': '合成测试：一公里等于一千米。'}).json()
        entry = self.client.get('/api/entries/' + saved['id']).json()
        self.assertEqual(entry['sources'][0]['message_id'], message['id'])
        self.assertEqual(entry['sources'][0]['conversation_id'], self.cid)
        refreshed = self.client.get('/api/chats/' + self.cid).json()
        linked = next(m for m in refreshed['messages'] if m['id'] == message['id'])
        self.assertEqual(linked['entries'][0]['id'], saved['id'])
        self.post('review/' + self.cid, {'action': 'message', 'message_id': message['id'],
                  'disposition': 'archived', 'rationale': '合成测试用户核验来源及归档。'})
        path = self.store.vault / saved['path']
        changed = path.read_text(encoding='utf-8') + '\n编辑器外部修改，不得被静默覆盖。\n'
        path.write_text(changed, encoding='utf-8')
        self.post('entries', {'metadata': metadata, 'body': '旧页面的过期正文', 'expected_hash': saved['hash']}, expected=409)
        self.assertEqual(path.read_text(encoding='utf-8'), changed)

    def test_bulk_candidate_proposals_do_not_silently_pass_review_gates(self):
        self.post('review-batch', {'ids': [self.cid], 'decision': 'cleanup_approved'}, expected=400)
        payload = self.candidate_payload()
        payload['message_reviews'] = [{'message_id': m['id'], 'disposition': 'no_archive',
            'rationale': '合成候选：普通单位换算，无需长期归档；待用户复核。'} for m in self.messages]
        staged = self.post('candidates', payload).json()
        self.assertEqual(staged['coverage_audit']['omitted_message_ids'], [])
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM review_items')['n'], 0)
        diffs = self.client.get('/api/candidates/' + payload['batch_id'] + '/diffs').json()['diffs']
        self.assertEqual({d['message_id'] for d in diffs if d.get('kind') == 'message_review'},
                         {m['id'] for m in self.messages})
        self.assertTrue(all(d['proposed']['rationale'] for d in diffs if d.get('kind') == 'message_review'))
        self.post('candidates/' + payload['batch_id'] + '/approve', {})
        report = self.client.get('/api/chats/' + self.cid).json()['report']
        self.assertEqual(report['recommendation'], '尚未检查')
        self.assertFalse(report['human_review']['semantic_reviewed'])
        self.assertFalse(report['human_review']['reverse_reviewed'])
        self.post('review/' + self.cid, {'semantic_reviewed': True, 'reverse_reviewed': True,
                  'reason': '合成测试用户另行逐条审阅及反向核验。'})
        self.post('backups', {})
        self.post('review-batch', {'ids': [self.cid], 'decision': 'cleanup_approved', 'reason': '合成测试用户最终确认。'})
        report = self.client.get('/api/chats/' + self.cid).json()['report']
        self.assertEqual(report['recommendation'], '可清理候选')
        self.assertEqual(report['human_review']['decision'], 'cleanup_approved')

    def test_missing_source_and_archive_destination_refuse_without_mutation(self):
        message = self.messages[0]
        self.post('review/' + self.cid, {'action': 'message', 'message_id': message['id'],
                  'disposition': 'archived', 'rationale': '合成测试错误：没有实际档案。'}, expected=400)
        payload = self.candidate_payload()
        payload['message_reviews'] = [{'message_id': 'not-a-source', 'disposition': 'no_archive', 'rationale': '不能批准未知来源。'}]
        self.post('candidates', payload, expected=400)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM review_items')['n'], 0)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM candidate_batches')['n'], 0)

    def test_rejected_candidates_remain_recoverable_and_do_not_change_archive(self):
        payload = self.candidate_payload()
        payload['message_reviews'] = [{'message_id': self.messages[0]['id'], 'disposition': 'no_archive', 'rationale': '仅为候选。'}]
        staged = self.post('candidates', payload).json()
        self.assertEqual(len(staged['coverage_audit']['omitted_message_ids']), len(self.messages) - 1)
        self.post('candidates/' + payload['batch_id'] + '/reject', {'reason': '合成测试用户拒绝，证据不足。'})
        batch = self.client.get('/api/candidates').json()['batches'][0]
        self.assertEqual(batch['status'], 'rejected')
        self.assertIn('仅为候选', batch['payload_json'])
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM entries')['n'], 0)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM review_items')['n'], 0)

    def test_candidate_omissions_keep_exact_source_locations_after_approval(self):
        payload = self.candidate_payload()
        payload['message_reviews'] = [{'message_id': self.messages[0]['id'], 'disposition': 'no_archive',
                                      'rationale': '仅对第一条提出无需归档建议。'}]
        self.post('candidates', payload)
        endpoint = '/api/candidates/' + payload['batch_id'] + '/coverage'
        coverage = self.client.get(endpoint).json()
        self.assertEqual(coverage['total'], len(self.messages))
        self.assertEqual(coverage['proposed'], 1)
        omitted = coverage['omitted']
        self.assertEqual({m['id'] for m in omitted}, {m['id'] for m in self.messages[1:]})
        for message in omitted:
            self.assertEqual(message['conversation_id'], self.cid)
            source = self.client.get('/api/messages/' + message['id'] + '/evidence').json()
            self.assertEqual(source['conversation_id'], message['conversation_id'])
            self.assertTrue(source['body'].startswith(message['body']))
        self.post('candidates/' + payload['batch_id'] + '/approve', {})
        self.assertEqual(self.client.get(endpoint).json()['omitted'], omitted)
        report = self.client.get('/api/chats/' + self.cid).json()['report']
        self.assertEqual(report['uncovered_count'], len(omitted))
        self.assertEqual(report['recommendation'], '尚未检查')

    def test_candidate_coverage_rejects_an_analysis_snapshot_after_source_changes(self):
        payload = self.candidate_payload()
        self.post('candidates', payload)
        changed = fixture_conversations()[:2]
        changed[0]['mapping']['ordinary-m1']['message']['content']['parts'][0] += ' 补充：这条原文已变化。'
        self.source.write_text(json.dumps(changed, ensure_ascii=False), encoding='utf-8')
        preview = self.post('import-preview', {'path': str(self.source)}).json()
        self.post('import', {'path': str(self.source), 'source_sha': preview['source_sha'], 'selected_ids': [self.cid]})
        coverage = self.client.get('/api/candidates/' + payload['batch_id'] + '/coverage')
        self.assertEqual(coverage.status_code, 400)
        self.assertIn('已更新', coverage.json()['error'])
        self.post('candidates/' + payload['batch_id'] + '/approve', {}, expected=400)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM review_items')['n'], 0)


    def test_listed_pending_suggestions_are_not_reported_as_completed_coverage(self):
        payload = self.candidate_payload()
        payload['message_reviews'] = [
            {'message_id': message['id'], 'disposition': 'pending' if index == 0 else 'no_archive',
             'rationale': '第一条尚有未决价值；其余仅是待用户批准的无需归档建议。'}
            for index, message in enumerate(self.messages)]
        staged = self.post('candidates', payload).json()
        self.assertEqual(staged['coverage_audit']['omitted_message_ids'], [])
        self.assertEqual(staged['coverage_audit']['suggestion_counts']['pending'], 1)
        coverage = self.client.get('/api/candidates/' + payload['batch_id'] + '/coverage').json()
        self.assertEqual(coverage['proposed'], len(self.messages))
        self.assertEqual(coverage['omitted'], [])
        self.assertEqual(coverage['suggestion_counts']['pending'], 1)
        self.assertEqual(coverage['pending'][0]['id'], self.messages[0]['id'])
        self.assertEqual(coverage['pending'][0]['conversation_id'], self.cid)
        before = self.client.get('/api/chats/' + self.cid).json()['report']
        self.assertEqual(before['uncovered_count'], len(self.messages))
        self.post('candidates/' + payload['batch_id'] + '/approve', {})
        after = self.client.get('/api/chats/' + self.cid).json()['report']
        self.assertEqual(after['uncovered_count'], 1)
        self.assertEqual(after['recommendation'], '尚未检查')


if __name__ == '__main__':
    unittest.main()
