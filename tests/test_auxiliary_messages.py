"""Hide proven export scaffolding without deleting evidence or judging real content."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import backup, importer, knowledge, review
from app.main import create_app
from scripts.demo import conversation, message


class AuxiliaryMessageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.app = create_app(self.base / 'home')
        self.store = self.app.state.store
        raw = conversation('auxiliary-fixture', '合成辅助节点测试', ['用户决定保留原始出处。', '助手回答应继续可读并能归档。'])
        raw['mapping']['root'] = {'id': 'root', 'message': None, 'parent': None}
        raw['mapping']['recap'] = message('recap', 'unused', 1760000300, 'assistant')
        raw['mapping']['recap']['message']['content'] = {'content_type': 'reasoning_recap', 'content': '思考了 1m 8s'}
        raw['mapping']['empty-thoughts'] = message('empty-thoughts', '', 1760000400, 'assistant')
        raw['mapping']['empty-thoughts']['message']['content'] = {'content_type': 'thoughts', 'thoughts': [], 'source_analysis_msg_id': 'analysis-original'}
        raw['mapping']['thought-record'] = message('thought-record', '', 1760000500, 'assistant')
        raw['mapping']['thought-record']['message']['content'] = {
            'content_type': 'thoughts', 'source_analysis_msg_id': 'analysis-with-content',
            'thoughts': [{'summary': '合成助手思考摘要。', 'content': '内部思考应保留原件但退出默认阅读。' * 30,
                          'chunks': ['合成思考分段。'], 'finished': True}]}
        source = self.base / 'source.json'
        source.write_text(json.dumps([raw], ensure_ascii=False), encoding='utf-8')
        importer.import_source(self.store, source)
        self.cid = self.store.one('SELECT id FROM conversations')['id']
        self.before = self.store.rows('SELECT * FROM messages ORDER BY id')
        self.client = TestClient(self.app, base_url='http://127.0.0.1')
        self.headers = {'X-CSRF-Token': self.client.get('/api/session').json()['csrf']}

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def chat(self):
        response = self.client.get('/api/chats/' + self.cid)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_auxiliary_records_leave_reading_counts_but_keep_stable_raw_evidence(self):
        chat = self.chat()
        self.assertEqual(len(chat['messages']), 6)
        visible = [m for m in chat['messages'] if m['reviewable']]
        auxiliary = [m for m in chat['messages'] if not m['reviewable']]
        self.assertEqual(len(visible), 2)
        self.assertEqual({m['auxiliary_kind'] for m in auxiliary}, {'empty_structure', 'thinking_status', 'empty_thoughts', 'thinking_record'})
        report = chat['report']
        self.assertEqual((report['message_count'], report['raw_message_count'], report['auxiliary_count']), (2, 6, 4))
        self.assertEqual(report['uncovered_count'], 2)
        self.assertFalse(chat['issues'])
        self.assertEqual(len(report['auxiliary_issues']), 2)
        self.assertEqual(len(report['inventory_issues']), 2)
        self.assertFalse(self.store.rows('SELECT * FROM review_items'))
        self.assertFalse(self.store.rows('SELECT * FROM reviews'))
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM issues WHERE resolved=0')['n'], 2)
        for item in auxiliary:
            evidence = self.client.get('/api/messages/' + item['id'] + '/evidence').json()
            self.assertEqual(evidence['id'], item['id'])
            self.assertIn('message', evidence['raw'])
            self.assertFalse(evidence['reviewable'])
        self.assertEqual(self.store.rows('SELECT * FROM messages ORDER BY id'), self.before)

    def test_search_and_light_reports_exclude_only_auxiliary_records(self):
        search = self.client.get('/api/search', params={'q': '合成辅助节点测试'}).json()
        self.assertEqual(len(search['messages']), 2)
        self.assertTrue(all(m['reviewable'] for m in search['messages']))
        self.assertFalse(self.client.get('/api/search', params={'q': '思考了 1m'}).json()['messages'])
        listed = self.client.get('/api/chats').json()['chats'][0]
        self.assertEqual((listed['message_count'], listed['raw_message_count']), (2, 6))
        report = self.client.get('/api/reports').json()['reports'][0]
        self.assertEqual((report['message_count'], report['uncovered_count'], report['auxiliary_count']), (2, 2, 4))
        self.assertFalse(any('导入问题' in risk for risk in report['risks']))

    def test_analysis_export_keeps_inventory_and_existing_auxiliary_suggestions_do_not_lock_cleanup(self):
        package = review.export_analysis_package(self.store, [self.cid])
        messages = package['payload']['conversations'][0]['messages']
        self.assertEqual(len(messages), 6)
        self.assertEqual(len(package['payload']['conversations'][0]['issues']), 2)
        visible = [m['id'] for m in messages if m['reviewable']]
        payload = {'schema_version': 1, 'batch_id': 'legacy_aux_batch', 'package_id': package['package_id'],
                   'candidates': [], 'relations': [], 'conflicts': [], 'unresolved_questions': [],
                   'message_reviews': [{'message_id': m['id'], 'disposition': 'no_archive' if m['reviewable'] else 'pending',
                                        'rationale': '合成用户已检查普通往返，无长期独特信息。' if m['reviewable'] else '旧批次的辅助节点建议，原件保留。'}
                                       for m in messages]}
        review.stage_candidates(self.store, payload)
        review.review_selected(self.store, payload['batch_id'], 'approve', message_ids=visible)
        state = review.batch_review_state(self.store, payload['batch_id'])
        self.assertEqual((state['status'], state['remaining_count']), ('partial', 4))
        self.assertEqual(state['visible_remaining_count'], 0)
        self.assertEqual(state['visible_counts']['message']['total'], 2)
        self.assertEqual(state['counts']['message']['total'], 6)
        listed_state = self.client.get('/api/candidates').json()['batches'][0]['review_state']
        detail_state = self.client.get('/api/candidates/legacy_aux_batch/state').json()
        self.assertEqual(listed_state['visible_counts'], state['visible_counts'])
        self.assertEqual(detail_state['visible_remaining_count'], 0)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM review_items')['n'], 2)
        self.assertFalse(review.conversation_report(self.store, self.cid)['pending_candidate_batches'])
        context = self.client.get('/api/candidates/legacy_aux_batch/context').json()['messages']
        self.assertEqual(sum(not item['reviewable'] for item in context.values()), 4)
        coverage = self.client.get('/api/candidates/legacy_aux_batch/coverage').json()
        self.assertEqual((coverage['total'], coverage['proposed'], coverage['raw_total'], coverage['auxiliary_proposed_count']), (2, 2, 6, 4))
        self.assertFalse(coverage['pending'])
        review.set_review(self.store, self.cid, semantic_reviewed=True, reverse_reviewed=True,
                          reason='合成用户完成实际原文和归档去向的语义及反向核验。')
        backup.create_backup(self.store)
        self.assertEqual(review.conversation_report(self.store, self.cid)['recommendation'], '可清理候选')
        self.assertEqual(self.store.rows('SELECT * FROM messages ORDER BY id'), self.before)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM candidate_item_reviews')['n'], 2)
        self.assertEqual(self.store.one('SELECT payload_json FROM candidate_batches')['payload_json'], json.dumps(payload, ensure_ascii=False))

    def test_classifier_retains_mixed_unknown_partial_empty_and_attachments(self):
        recap = next(m for m in self.before if m['original_id'] == 'recap')
        def changed(content=None, **updates):
            row = copy.deepcopy(recap)
            raw = json.loads(row['raw_json'])
            if content is not None:
                raw['message']['content'] = content
            row['raw_json'] = json.dumps(raw)
            row.update(updates)
            return row
        cases = [changed({'content_type': 'text', 'parts': ['思考了 1m 8s']}),
                 changed({'content_type': 'thoughts', 'thoughts': [{'summary': '保留理由与反例。'}]}),
                 changed({'content_type': 'reasoning_recap', 'content': '思考了 1m 8s\n还有一条真实观点。'}),
                 changed(parse_status='partial'), changed(role='user'),
                 changed(raw_json='not-json'), changed(body=''),
                 changed({'content_type': 'reasoning_recap', 'content': '思考了 1m 8s', 'unparsed_value': '应保留'})]
        for case in cases:
            with self.subTest(case=case.get('parse_status')):
                self.assertTrue(importer.message_presentation(case)['reviewable'])
        self.assertTrue(importer.message_presentation(recap, [{'path': 'unread-attachment'}])['reviewable'])
        empty = next(m for m in self.before if m['parse_status'] == 'empty_node')
        node = json.loads(empty['raw_json'])
        node['unknown_payload'] = '原节点中的未知内容不能隐藏。'
        empty = {**empty, 'raw_json': json.dumps(node)}
        self.assertTrue(importer.message_presentation(empty)['reviewable'])

    def test_duration_labels_are_exact_and_recognize_known_localized_export_forms(self):
        recap = next(m for m in self.before if m['original_id'] == 'recap')
        for label in ('思考了 2s', '思考了两秒', '思考了几秒', '已思考若干秒', '已思考 4 秒',
                      'Thought for 1m 2s', 'Thought for a few seconds', 'Worked for 12s',
                      'Stopped thinking', '已停止思考'):
            with self.subTest(label=label):
                node = json.loads(recap['raw_json'])
                node['message']['content']['content'] = label
                row = {**recap, 'body': label, 'raw_json': json.dumps(node)}
                self.assertFalse(importer.message_presentation(row)['reviewable'])

    def test_nonempty_long_thoughts_are_hidden_consistently_in_index_search_and_review(self):
        thought = next(m for m in self.before if m['original_id'] == 'thought-record')
        self.assertGreater(len(thought['body']), 160)
        self.assertEqual(importer.message_presentation(thought), {'reviewable': False, 'auxiliary_kind': 'thinking_record'})
        indexed = importer.auxiliary_messages(self.store, self.cid)
        self.assertEqual(indexed[thought['id']]['auxiliary_kind'], 'thinking_record')
        result = self.client.get('/api/search', params={'q': '内部思考应保留原件但退出默认阅读。'}).json()
        self.assertFalse(result['messages'])
        report = review.conversation_report(self.store, self.cid)
        self.assertNotIn(thought['id'], {m['id'] for m in report['uncovered']})
        self.assertEqual(report['semantic_coverage']['total'], 2)
        self.assertFalse(self.store.rows('SELECT * FROM review_items'))
        self.assertEqual(self.store.rows('SELECT * FROM messages ORDER BY id'), self.before)

    def test_thoughts_policy_preserves_confirmed_citations_and_exports(self):
        thought = next(m for m in self.before if m['original_id'] == 'thought-record')
        entry = knowledge.save_entry(self.store, {
            'id': 'confirmed_thought_citation', 'type': 'knowledge', 'status': 'confirmed',
            'title': '合成用户曾明确确认的引用', 'related_ids': [],
            'sources': [{'message_id': thought['id'], 'quote': '内部思考应保留原件但退出默认阅读。'}]},
            '已经人工核验的长期条目，仍然可以返回原始思考记录。')
        before = (self.store.vault / entry['path']).read_bytes()
        chat = self.chat()
        hidden = next(m for m in chat['messages'] if m['id'] == thought['id'])
        self.assertFalse(hidden['reviewable'])
        self.assertEqual(hidden['entries'][0]['id'], entry['id'])
        self.assertIn(entry['id'], {e['id'] for e in chat['report']['entries']})
        evidence = self.client.get('/api/messages/' + thought['id'] + '/evidence').json()
        self.assertEqual(evidence['body'], thought['body'])
        self.assertEqual(evidence['content_hash'], thought['content_hash'])
        self.assertEqual(evidence['raw']['message']['content']['content_type'], 'thoughts')
        package = review.export_analysis_package(self.store, [self.cid])['payload']
        self.assertIn(thought['id'], {m['id'] for m in package['conversations'][0]['messages']})
        self.assertIn(entry['id'], {e['id'] for e in package['entries']})
        self.assertEqual((self.store.vault / entry['path']).read_bytes(), before)
        self.assertEqual(self.store.rows('SELECT * FROM messages ORDER BY id'), self.before)

    def test_thoughts_classifier_keeps_mixed_unknown_invalid_and_attachment_content(self):
        thought = next(m for m in self.before if m['original_id'] == 'thought-record')
        node = json.loads(thought['raw_json'])
        content = node['message']['content']
        cases = []
        def add(content_value=None, raw_updates=None, node_updates=None, **row_updates):
            changed = copy.deepcopy(node)
            if content_value is not None:
                changed['message']['content'] = content_value
            changed['message'].update(raw_updates or {})
            changed.update(node_updates or {})
            body, status, attachments, _ = importer._content(changed['message'])
            cases.append({**thought, 'body': body, 'parse_status': status, 'attachments': attachments,
                          'raw_json': json.dumps(changed), **row_updates})
        add({'content_type': 'text', 'parts': [thought['body']]})
        add(raw_updates={'author': {'role': 'user'}}, role='user')
        add({**content, 'parts': ['此处混有实际助手答复。']})
        add({**content, 'thoughts': [*content['thoughts'], '未知字符串块，不能自动省略。']})
        add({**content, 'thoughts': [{**content['thoughts'][0], 'unparsed_block': {'value': '未知内容'}}]})
        add({**content, 'thoughts': [{**content['thoughts'][0], 'chunks': [{'asset_pointer': 'missing-file'}]}]})
        add({**content, 'thoughts': [{**content['thoughts'][0], 'finished': 'unknown'}]})
        add(raw_updates={'extra_answer': '原导出还保存了未适配正文。'})
        add(node_updates={'unknown_payload': '节点中的未知信息不能隐藏。'})
        add(parse_status='partial')
        add(raw_updates={'metadata': {'attachments': [{'id': 'unread-file'}]}})
        add(raw_updates={'metadata': {'content_references': [{'type': 'unknown-reference'}]}})
        add({**content, 'thoughts': [{**content['thoughts'][0], 'content': '附件 sandbox:/mnt/data/undecoded.pdf'}]})
        for index, row in enumerate(cases):
            with self.subTest(case=index):
                self.assertTrue(importer.message_presentation(row)['reviewable'])
        self.assertTrue(importer.message_presentation(thought, [{'path': 'attached-only-in-index'}])['reviewable'])

    def test_search_fills_limit_after_more_than_one_page_of_auxiliary_hits(self):
        raw = conversation('aux-pagination', 'pagination-fixture', ['真实原话仍必须被检索到。'], start=1700000000)
        for index in range(140):
            node = message('recap-' + str(index), '', 1760000500 + index, 'assistant')
            node['message']['content'] = {'content_type': 'reasoning_recap', 'content': '思考了 2s'}
            raw['mapping']['recap-' + str(index)] = node
        source = self.base / 'pagination.json'
        source.write_text(json.dumps([raw], ensure_ascii=False), encoding='utf-8')
        importer.import_source(self.store, source)
        result = importer.search(self.store, 'pagination-fixture', limit=1)
        self.assertEqual(len(result['messages']), 1)
        self.assertEqual(result['messages'][0]['role'], 'user')

    def test_auxiliary_only_chat_cannot_pass_reverse_check_without_real_messages(self):
        raw = {'id': 'only-aux', 'title': '只有结构节点', 'mapping': {'root': {'message': None, 'parent': None}}}
        source = self.base / 'only-aux.json'
        source.write_text(json.dumps([raw]), encoding='utf-8')
        importer.import_source(self.store, source)
        cid = self.store.one('SELECT id FROM conversations WHERE original_id=?', ('only-aux',))['id']
        with self.assertRaisesRegex(ValueError, '反向遗漏'):
            review.set_review(self.store, cid, semantic_reviewed=True, reverse_reviewed=True, reason='不能用空结构完成检查。')


if __name__ == '__main__':
    unittest.main()
