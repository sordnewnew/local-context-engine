"""Source safety regressions: scope, DOCX semantics and exact version provenance."""
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from app.importer import import_source, preview
from app.store import Store


def conversation(text='中文正文', updated=2000000000):
    return {'id': 'source-test', 'title': '来源测试', 'update_time': updated, 'mapping': {
        'first-node': {'message': {'id': 'first-message', 'author': {'role': 'user'}, 'content': {'content_type': 'text', 'parts': [text]}}},
        'second-node': {'parent': 'first-node', 'message': {'id': 'second-message', 'author': {'role': 'assistant'}, 'content': {'content_type': 'text', 'parts': ['保存原话']}}},
    }}


def docx_bytes(xml, extra=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('word/document.xml', xml)
        for name, value in (extra or {}).items():
            archive.writestr(name, value)
    return stream.getvalue()


class ImporterSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.store = Store(self.base / 'state')

    def tearDown(self):
        # Evidence deliberately has Windows read-only attributes.
        import os, stat
        for path in self.base.rglob('*'):
            if path.is_file():
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        self.temporary.cleanup()

    def test_unmatched_archive_scope_requires_explicit_global_disposition(self):
        path = self.base / 'export.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('conversations-000.json', json.dumps([conversation()]))
            archive.writestr('unmatched.dat', b'opaque binary evidence')
            archive.writestr('auxiliary.json', '{"unknown_scope":true}')
        report = import_source(self.store, path)
        issues = self.store.rows("SELECT * FROM issues WHERE kind='unprocessed_source_scope'")
        self.assertEqual(len(issues), 1)
        self.assertIsNone(issues[0]['conversation_id'])
        self.assertEqual(issues[0]['resolved'], 0)
        self.assertEqual(len(report['unprocessed_scope']), 2)
        self.assertIn('integrity_report.json', issues[0]['detail'])

    def test_abnormal_json_cannot_silently_replace_duplicate_fields(self):
        path = self.base / 'conversations.json'
        path.write_text('[{"id":"first","id":"silently-replaced","mapping":{}}]', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '重复对象键'):
            preview(self.store, path)
        path.write_text('[{"id":"invalid-number","mapping":{},"create_time":NaN}]', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '非标准数值'):
            preview(self.store, path)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM messages')['n'], 0)

    def test_docx_comments_and_deleted_history_remain_unresolved(self):
        xml = '''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>当前正文</w:t></w:r><w:del><w:r><w:delText>不再采用的旧观念</w:delText></w:r></w:del></w:p></w:body></w:document>'''
        path = self.base / 'note.docx'
        path.write_bytes(docx_bytes(xml, {'word/comments.xml': '<comments>尚未提取的批注</comments>'}))
        report = import_source(self.store, path, family='memo')
        message = self.store.one('SELECT * FROM messages')
        self.assertEqual(message['parse_status'], 'partial')
        self.assertIn('不再采用的旧观念', message['body'])
        self.assertIn('历史内容', message['body'])
        self.assertTrue(self.store.one("SELECT id FROM attachments WHERE path LIKE '%comments.xml'"))
        self.assertTrue(self.store.one("SELECT id FROM issues WHERE kind='attachment_unreviewed'"))
        self.assertEqual(report['counts']['conversations'], 1)

    def test_embedded_docx_change_invalidates_previous_snapshot(self):
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>同一正文</w:t></w:r></w:p></w:body></w:document>'
        path = self.base / 'note.docx'
        path.write_bytes(docx_bytes(xml, {'word/media/image1.png': b'first'}))
        import_source(self.store, path, family='memo')
        first = self.store.one('SELECT content_hash FROM messages')['content_hash']
        path.write_bytes(docx_bytes(xml, {'word/media/image1.png': b'changed'}))
        report = import_source(self.store, path, family='memo')
        second = self.store.one('SELECT content_hash FROM messages')['content_hash']
        self.assertNotEqual(first, second)
        self.assertEqual(report['updated_messages'], 1)

    def test_parent_node_keys_and_conflicting_original_ids_are_preserved(self):
        raw = conversation()
        raw['mapping']['third-node'] = {'parent': 'second-node', 'message': {'id': 'second-message', 'author': {'role': 'user'}, 'content': {'content_type': 'text', 'parts': ['冲突的另一条消息']}}}
        path = self.base / 'conversations.json'
        path.write_text(json.dumps([raw, raw]), encoding='utf-8')
        import_source(self.store, path)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM messages')['n'], 6)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM conversations')['n'], 2)
        for row in self.store.rows('SELECT parent_id FROM messages WHERE parent_id IS NOT NULL'):
            self.assertTrue(self.store.one('SELECT id FROM messages WHERE id=?', (row['parent_id'],)))

    def test_older_export_keeps_current_and_records_exact_historical_batch(self):
        path = self.base / 'conversations.json'
        path.write_text(json.dumps([conversation('新采纳意见', 2000000000)]), encoding='utf-8')
        newer = import_source(self.store, path)
        path.write_text(json.dumps([conversation('旧版意见', 1000000000)]), encoding='utf-8')
        older = import_source(self.store, path)
        message = self.store.one("SELECT * FROM messages WHERE original_id='first-message'")
        self.assertEqual(message['body'], '新采纳意见')
        version = self.store.one('SELECT * FROM message_versions WHERE message_id=?', (message['id'],))
        self.assertEqual(version['body'], '旧版意见')
        self.assertEqual(version['batch_id'], older['batch_id'])
        self.assertNotEqual(version['batch_id'], newer['batch_id'])
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM message_sources WHERE message_id=?', (message['id'],))['n'], 2)


if __name__ == '__main__':
    unittest.main()
