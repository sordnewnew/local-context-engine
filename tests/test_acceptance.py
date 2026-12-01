"""P0 contract checks. Human decisions below are explicit test actions, not AI analysis."""
from __future__ import annotations

import copy
import csv
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from app.store import Store, digest, file_hash, safe_path
from app.importer import import_source, preview, search
from app.knowledge import get_entry, reindex, save_entry
from app.review import (approve_candidates, conversation_report, export_analysis_package,
                        export_cleanup_csv, set_message_review, set_review, stage_candidates)
from app.backup import create_backup, restore_backup, verify_backup
from scripts.demo import conversation, fixture_conversations, message, write_fixture


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.store = Store(self.base / 'home')
        self.fixture = write_fixture(self.base / 'inputs')
        self.imported = import_source(self.store, self.fixture)

    def tearDown(self):
        self.temp.cleanup()

    def cid(self, original_id):
        row = self.store.one('SELECT id FROM conversations WHERE original_id=?', (original_id,))
        self.assertIsNotNone(row, original_id)
        return row['id']

    def messages(self, original_id):
        return self.store.rows('SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at,id', (self.cid(original_id),))

    def entry(self, message, entry_id='verified-entry', title='已核验的测试条目'):
        return save_entry(self.store, {'id': entry_id, 'type': 'knowledge', 'status': 'confirmed',
            'title': title, 'sources': [{'message_id': message['id'], 'quote': message['body']}],
            'related_ids': []}, '用户确认的测试归档。\n\n' + message['body'])

    def test_01_import_preview_counts_branches_and_chinese_search(self):
        info = preview(self.store, self.fixture)
        self.assertEqual(len(info['conversations']), len(fixture_conversations()))
        rows = self.store.rows('SELECT * FROM conversations')
        self.assertEqual(len(rows), len(fixture_conversations()))
        expected = sum(len(c['mapping']) for c in fixture_conversations())
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM messages')['n'], expected)
        branch = self.messages('branch')
        self.assertEqual(len(branch), 3, 'Both edited branches must survive.')
        self.assertTrue(any(row['parent_id'] for row in branch))
        self.assertGreater(self.store.one('SELECT COUNT(*) n FROM issues')['n'], 0)
        for keyword in ['雨声书签', '中文', '暂停', '不上传']:
            result = search(self.store, keyword)
            self.assertTrue(result['messages'], keyword)
        original = fixture_conversations()[4]['mapping']['near-b-m1']['message']['content']['parts'][0]
        self.assertEqual(self.messages('near-b')[0]['body'], original)

    def test_02_idempotent_and_incremental_no_source_deletion(self):
        before = self.store.one('SELECT COUNT(*) n FROM messages')['n']
        import_source(self.store, self.fixture)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM messages')['n'], before)
        original_cid = self.cid('ordinary')
        set_review(self.store, original_cid, decision='keep', reason='测试用户明确决定保留')
        data = fixture_conversations()
        data[0]['mapping']['ordinary-m1']['message']['content']['parts'] = ['更新：一公里等于多少米？仅查单位。']
        data = [c for c in data if c['id'] != 'duplicate-b']
        incoming = self.base / 'increment.json'
        incoming.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        result = import_source(self.store, incoming)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM messages')['n'], before)
        self.assertIsNotNone(self.store.one('SELECT id FROM conversations WHERE original_id=?', ('duplicate-b',)))
        self.assertGreater(self.store.one('SELECT COUNT(*) n FROM message_versions')['n'], 0)
        self.assertIn('更新', self.messages('ordinary')[0]['body'])
        self.assertEqual(self.store.one('SELECT decision FROM reviews WHERE conversation_id=?', (original_cid,))['decision'], 'keep')
        self.assertTrue(result.get('missing_conversations') or result.get('missing_messages') or 'missing' in json.dumps(result))
        self.assertNotEqual(conversation_report(self.store, original_cid)['recommendation'], '可清理候选')

    def test_03_exact_duplicates_keep_independent_evidence_and_gate(self):
        left, right = self.messages('duplicate-a'), self.messages('duplicate-b')
        self.assertEqual([m['body'] for m in left], [m['body'] for m in right])
        self.assertNotEqual(left[0]['id'], right[0]['id'])
        self.assertNotEqual(left[0]['conversation_id'], right[0]['conversation_id'])
        for original in ['duplicate-a', 'duplicate-b']:
            report = conversation_report(self.store, self.cid(original))
            self.assertNotEqual(report['recommendation'], '可清理候选')
            self.assertTrue(report.get('duplicates') or report.get('duplicate_conversations') or 'duplicate' in json.dumps(report))

    def test_04_near_duplicate_unique_idea_is_searchable_and_unreviewed(self):
        result = search(self.store, '雨声书签')['messages']
        self.assertEqual({r['conversation_id'] for r in result}, {self.cid('near-b')})
        self.assertNotEqual(conversation_report(self.store, self.cid('near-b'))['recommendation'], '可清理候选')

    def test_05_short_important_decision_is_not_discarded(self):
        rows = self.messages('short-decision')
        self.assertEqual(len(rows), 1)
        self.assertIn('不上传私人聊天', rows[0]['body'])
        self.assertNotEqual(conversation_report(self.store, self.cid('short-decision'))['recommendation'], '可清理候选')

    def test_06_evolution_and_old_views_remain_separate_evidence(self):
        rows = self.messages('evolution')
        self.assertEqual(len(rows), 5)
        for fragment in ['方案 A', '方案 B', '改良 A', '暂停', '没有决定重新采用 A']:
            self.assertTrue(any(fragment in row['body'] for row in rows), fragment)
        times = [row['created_at'] for row in rows]
        self.assertEqual(times, sorted(times))
        # Retaining the dated evidence is programmatic; adoption semantics need review.
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM relations')['n'], 0)
        self.assertNotEqual(conversation_report(self.store, self.cid('evolution'))['recommendation'], '可清理候选')

    def test_07_abnormal_sources_and_injected_text_stay_visible(self):
        self.assertTrue(self.store.rows('SELECT * FROM issues'))
        self.assertTrue(self.messages('missing-fields'))
        self.assertIn('<script>', self.messages('injection')[0]['body'])
        self.assertNotEqual(conversation_report(self.store, self.cid('attachment'))['recommendation'], '可清理候选')
        malicious = self.base / 'traversal.zip'
        with zipfile.ZipFile(malicious, 'w') as z:
            z.writestr('../escaped.txt', 'must never escape')
            z.writestr('conversations.json', json.dumps(fixture_conversations()[:1]))
        rejected = False
        try:
            result = preview(self.store, malicious)
            rejected = bool(result.get('issues') or result.get('errors'))
        except (ValueError, OSError, RuntimeError, zipfile.BadZipFile):
            rejected = True
        self.assertTrue(rejected)
        self.assertFalse((self.base / 'escaped.txt').exists())
        malformed = self.base / 'malformed.json'
        malformed.write_text('[{"mapping":', encoding='utf-8')
        with self.assertRaises((ValueError, OSError, RuntimeError)):
            import_source(self.store, malformed)
        with self.assertRaises(ValueError):
            safe_path(self.store.vault, '../outside.md')

    def test_08_ordinary_query_can_pass_after_explicit_human_review(self):
        # Isolated ordinary query avoids unrelated attachment issues in the mixed fixture.
        store = Store(self.base / 'ordinary-home')
        path = self.base / 'ordinary.json'
        path.write_text(json.dumps(fixture_conversations()[:1], ensure_ascii=False), encoding='utf-8')
        import_source(store, path)
        cid = store.one('SELECT id FROM conversations')['id']
        for msg in store.rows('SELECT * FROM messages'):
            set_message_review(store, msg['id'], 'no_archive', '测试模拟用户逐条检查：一次性单位换算，无长期独特信息。')
        set_review(store, cid, semantic_reviewed=True, reverse_reviewed=True,
                   decision='undecided', reason='测试模拟用户完成语义及反向检查，未发现遗漏。')
        create_backup(store)
        report = conversation_report(store, cid)
        self.assertEqual(report['recommendation'], '可清理候选', json.dumps(report, ensure_ascii=False, default=str))

    def test_09_bidirectional_sources_survive_reimport(self):
        msg = self.messages('short-decision')[0]
        entry = self.entry(msg)
        stored = get_entry(self.store, 'verified-entry')
        self.assertIn(msg['id'], json.dumps(stored, ensure_ascii=False))
        self.assertTrue(self.store.one('SELECT * FROM entry_sources WHERE message_id=? AND entry_id=?', (msg['id'], 'verified-entry')))
        import_source(self.store, self.fixture)
        self.assertTrue(self.store.one('SELECT * FROM entry_sources WHERE message_id=?', (msg['id'],)))
        self.assertIn('不上传私人聊天', get_entry(self.store, 'verified-entry')['body'])

    def test_10_reverse_audit_exposes_uncovered_message(self):
        msgs = self.messages('omission')
        self.entry(msgs[0], 'partial-archive')
        set_message_review(self.store, msgs[0]['id'], 'archived', '测试用户核验第一条归档与来源。')
        try:
            set_review(self.store, self.cid('omission'), semantic_reviewed=True, reverse_reviewed=True,
                       reason='测试故意要求通过有遗漏的范围，应被阻断或报告风险。')
        except ValueError:
            pass
        report = conversation_report(self.store, self.cid('omission'))
        self.assertNotEqual(report['recommendation'], '可清理候选')
        self.assertIn(msgs[1]['id'], json.dumps(report, ensure_ascii=False, default=str))
        self.assertIn('否决理由', msgs[1]['body'])

    def test_11_external_markdown_conflict_reindex_and_versions(self):
        self.entry(self.messages('short-decision')[0])
        before = get_entry(self.store, 'verified-entry')
        path = safe_path(self.store.vault, before['path'])
        original_hash = before['hash']
        path.write_text(path.read_text(encoding='utf-8') + '\n编辑器的外部补充。\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            save_entry(self.store, before['metadata'], '不能覆盖的旧内容', expected_hash=original_hash)
        reindex(self.store)
        updated = get_entry(self.store, 'verified-entry')
        self.assertIn('外部补充', updated['body'])
        save_entry(self.store, updated['metadata'], updated['body'] + '\n用户再编辑。', expected_hash=updated['hash'])
        self.assertTrue(self.store.rows('SELECT * FROM versions WHERE entry_id=?', ('verified-entry',)))

    def test_12_backup_restore_preserves_source_entries_and_reviews(self):
        msg = self.messages('short-decision')[0]
        self.entry(msg)
        set_message_review(self.store, msg['id'], 'archived', '测试人工核验来源。')
        set_review(self.store, self.cid('short-decision'), decision='keep', reason='测试保留。')
        backup = create_backup(self.store)
        result = verify_backup(self.store, backup['id'])
        self.assertTrue(result)
        target = self.base / 'restored-home'
        restore_backup(self.store, backup['id'], target)
        restored = Store(target)
        for table in ['messages', 'entries', 'entry_sources', 'review_items', 'reviews']:
            self.assertEqual(restored.one(f'SELECT COUNT(*) n FROM {table}')['n'], self.store.one(f'SELECT COUNT(*) n FROM {table}')['n'])
        self.assertEqual(get_entry(restored, 'verified-entry')['hash'], get_entry(self.store, 'verified-entry')['hash'])
        source = self.store.one('SELECT source_path FROM batches')
        relative = Path(source['source_path'])
        original = relative if relative.is_absolute() else self.store.vault / relative
        if not original.exists():
            original = self.store.root / relative
        # All source bytes are in the backed-up vault; restored archive hash matches.
        candidates = [p for p in restored.vault.rglob('*.zip') if p.is_file()]
        self.assertTrue(candidates)
        self.assertIn(file_hash(self.fixture), {file_hash(p) for p in candidates})
        with self.assertRaises((ValueError, FileExistsError)):
            restore_backup(self.store, backup['id'], target)

    def test_13_offline_import_search_archive_review_export(self):
        with patch.dict(os.environ, {'OPENAI_API_KEY': ''}), patch.object(socket, 'create_connection', side_effect=AssertionError('No network allowed')):
            import_source(self.store, self.fixture)
            msg = search(self.store, '不上传')['messages'][0]
            self.entry(self.store.one('SELECT * FROM messages WHERE id=?', (msg['id'],)), 'offline-entry')
            set_message_review(self.store, msg['id'], 'archived', '离线人工核验。')
            self.assertIn('不上传', get_entry(self.store, 'offline-entry')['body'])
            self.assertTrue(export_cleanup_csv(self.store))

    def test_14_csv_and_candidate_import_require_review(self):
        cid = self.cid('short-decision')
        package = export_analysis_package(self.store, [cid], questions='检查短决定及旧观念有效性')
        msg = self.messages('short-decision')[0]
        payload = {'schema_version': 1, 'batch_id': 'fictional-review-batch', 'package_id': package['package_id'],
          'candidates': [{'id': 'candidate-private-rule', 'type': 'knowledge', 'title': '隐私决定', 'status': 'pending',
           'evidence_type': 'decision', 'body': '用户明确决定：不上传私人聊天。',
           'sources': [{'message_id': msg['id'], 'quote': msg['body']}], 'related_ids': [], 'conflicts': [], 'unresolved_questions': []}],
          'relations': [], 'conflicts': [], 'unresolved_questions': []}
        bad = copy.deepcopy(payload)
        bad['batch_id'] = 'bad-batch'
        bad['candidates'][0]['sources'][0]['message_id'] = 'does-not-exist'
        with self.assertRaises(ValueError):
            stage_candidates(self.store, bad)
        stage_candidates(self.store, payload)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM entries')['n'], 0)
        self.assertNotEqual(conversation_report(self.store, cid)['recommendation'], '可清理候选')
        approve_candidates(self.store, payload['batch_id'])
        self.assertIsNotNone(get_entry(self.store, 'candidate-private-rule'))
        self.assertNotEqual(conversation_report(self.store, cid)['recommendation'], '可清理候选')
        rows = list(csv.DictReader(io.StringIO(export_cleanup_csv(self.store).lstrip('\ufeff'))))
        self.assertEqual(len(rows), len(fixture_conversations()))
        self.assertIn('short-decision', json.dumps(rows, ensure_ascii=False))
        self.assertIn('尚未检查', json.dumps(rows, ensure_ascii=False))

    def test_15_partial_selection_resumes_without_hidden_scope(self):
        store = Store(self.base / 'partial-home')
        info = preview(store, self.fixture)
        selected = [info['conversations'][0]['id']]
        first = import_source(store, self.fixture, selected_ids=selected)
        self.assertEqual(store.one('SELECT COUNT(*) n FROM conversations')['n'], 1)
        self.assertEqual(len(first['unprocessed_conversation_ids']), len(fixture_conversations()) - 1)
        full = import_source(store, self.fixture)
        self.assertEqual(store.one('SELECT COUNT(*) n FROM conversations')['n'], len(fixture_conversations()))
        self.assertEqual(full['unprocessed_conversation_ids'], [])
        self.assertEqual(store.one('SELECT COUNT(*) n FROM batches')['n'], 1)
        self.assertEqual(store.one('SELECT COUNT(*) n FROM messages')['n'], sum(len(c['mapping']) for c in fixture_conversations()))

    def test_16_branch_node_keys_collisions_and_exact_batch_sources(self):
        store = Store(self.base / 'collision-home')
        original = conversation('same-conversation-id', '原始节点键与消息ID不同', ['父消息', '子消息'])
        parent, child = list(original['mapping'].values())
        parent['message']['id'] = 'original-parent-id'
        child['message']['id'] = 'original-child-id'
        parent['children'] = ['child-node-key', 'collision-node-key']
        child['parent'] = 'parent-node-key'
        original['mapping'] = {'parent-node-key': parent, 'child-node-key': child,
            'collision-node-key': message('original-child-id', '重复原消息ID也不能覆盖子消息', parent='parent-node-key')}
        original['current_node'] = 'child-node-key'
        path = self.base / 'collisions.json'
        path.write_text(json.dumps([original, copy.deepcopy(original)], ensure_ascii=False), encoding='utf-8')
        result = import_source(store, path)
        self.assertEqual(store.one('SELECT COUNT(*) n FROM conversations')['n'], 2)
        self.assertEqual(store.one('SELECT COUNT(*) n FROM messages')['n'], 6)
        self.assertTrue(store.rows("SELECT * FROM issues WHERE kind IN ('duplicate_message_id','duplicate_conversation_id')"))
        for conv in store.rows('SELECT id FROM conversations'):
            msgs = store.rows('SELECT * FROM messages WHERE conversation_id=?', (conv['id'],))
            parent_row = next(m for m in msgs if m['original_id'] == 'original-parent-id')
            children = [m for m in msgs if m['original_id'] == 'original-child-id']
            self.assertEqual(len(children), 2)
            self.assertTrue(all(m['parent_id'] == parent_row['id'] for m in children))
        for row in store.rows('SELECT * FROM messages'):
            source = store.one('SELECT * FROM message_sources WHERE message_id=? AND batch_id=?', (row['id'], result['batch_id']))
            self.assertEqual(source['raw_hash'], digest(row['raw_json']))
            self.assertEqual(source['content_hash'], row['content_hash'])
            self.assertTrue(json.loads(source['source_location'])['node_id'])

    def test_17_older_export_is_preserved_without_overwriting_current(self):
        old = fixture_conversations()[:1]
        old[0]['update_time'] -= 10000
        node = old[0]['mapping']['ordinary-m1']['message']
        node['content']['parts'] = ['这是较早导出的不同内容，不能倒灌为最新正文。']
        path = self.base / 'older.json'
        path.write_text(json.dumps(old, ensure_ascii=False), encoding='utf-8')
        before = self.messages('ordinary')[0]['body']
        result = import_source(self.store, path)
        self.assertEqual(self.messages('ordinary')[0]['body'], before)
        self.assertGreater(result['historical_messages'], 0)
        historical = self.store.rows('SELECT * FROM message_versions WHERE batch_id=?', (result['batch_id'],))
        self.assertTrue(any('较早导出' in v['body'] for v in historical))

    def test_18_source_metadata_change_invalidates_old_analysis_package(self):
        cid = self.cid('short-decision')
        package = export_analysis_package(self.store, [cid])
        msg = self.messages('short-decision')[0]
        data = fixture_conversations()
        changed = next(c for c in data if c['id'] == 'short-decision')
        changed['update_time'] += 1000
        changed['mapping']['short-decision-m1']['message']['create_time'] += 1000
        path = self.base / 'timestamp-update.json'
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        import_source(self.store, path)
        payload = {'schema_version': 1, 'batch_id': 'stale-package-result', 'package_id': package['package_id'],
          'candidates': [{'id': 'stale-time-candidate', 'type': 'knowledge', 'title': '旧分析包候选', 'status': 'pending',
           'evidence_type': 'decision', 'body': '旧时间可能影响演变判断。',
           'sources': [{'message_id': msg['id'], 'quote': msg['body']}], 'related_ids': [], 'conflicts': [], 'unresolved_questions': []}],
          'relations': [], 'conflicts': [], 'unresolved_questions': []}
        with self.assertRaises(ValueError):
            stage_candidates(self.store, payload)

    def test_19_candidate_schema_quote_and_external_conflict(self):
        msg = self.messages('short-decision')[0]
        entry = self.entry(msg, 'target-for-update')
        package = export_analysis_package(self.store, [self.cid('short-decision')])
        payload = {'schema_version': 1, 'batch_id': 'update-result', 'package_id': package['package_id'],
          'candidates': [{'id': 'update-candidate', 'target_entry_id': 'target-for-update', 'expected_hash': entry['hash'],
           'type': 'knowledge', 'title': '隐私决定的修订草稿', 'status': 'pending', 'evidence_type': 'decision',
           'body': '建议的修订正文。', 'sources': [{'message_id': msg['id'], 'quote': msg['body']}],
           'related_ids': [], 'conflicts': [], 'unresolved_questions': []}],
          'relations': [], 'conflicts': [], 'unresolved_questions': []}
        wrong_quote = copy.deepcopy(payload)
        wrong_quote['candidates'][0]['sources'][0]['quote'] = '这句话并不存在于原始消息'
        with self.assertRaises(ValueError):
            stage_candidates(self.store, wrong_quote)
        wrong_status = copy.deepcopy(payload)
        wrong_status['candidates'][0]['status'] = 'confirmed'
        with self.assertRaises(ValueError):
            stage_candidates(self.store, wrong_status)
        extra = copy.deepcopy(payload)
        extra['semantic_reviewed'] = True
        with self.assertRaises(ValueError):
            stage_candidates(self.store, extra)
        stage_candidates(self.store, payload)
        duplicate = stage_candidates(self.store, payload)
        self.assertTrue(duplicate.get('duplicate'))
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM candidate_batches')['n'], 1)
        path = safe_path(self.store.vault, entry['path'])
        path.write_text(path.read_text(encoding='utf-8') + '\n外部编辑器的新内容。\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            approve_candidates(self.store, payload['batch_id'])
        self.assertIn('外部编辑器的新内容', path.read_text(encoding='utf-8'))
        self.assertNotIn('建议的修订正文', path.read_text(encoding='utf-8'))
        self.assertEqual(self.store.one('SELECT status FROM candidate_batches WHERE id=?', (payload['batch_id'],))['status'], 'pending')

    def test_20_zip_bomb_and_size_limits_reject_before_reading(self):
        bomb = self.base / 'bomb.zip'
        with zipfile.ZipFile(bomb, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('bomb.txt', b'A' * (2 * 1024 * 1024))
        with self.assertRaises(ValueError):
            preview(self.store, bomb)
        with patch('app.importer.MAX_ARCHIVE_BYTES', 1):
            with self.assertRaises(ValueError):
                preview(self.store, self.fixture)


if __name__ == '__main__':
    unittest.main()
