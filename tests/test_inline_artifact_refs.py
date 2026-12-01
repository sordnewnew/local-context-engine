"""Literal artifact references are evidence to inventory, never files to open."""
import io
import json
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app import importer, review
from app.store import Store


def conversation(text, *, parts=None, attachments=None):
    return {'id': 'inline-reference-test', 'title': 'Inline artifact evidence', 'mapping': {
        'node': {'message': {
            'id': 'message', 'author': {'role': 'assistant'},
            'content': {'content_type': 'text', 'parts': [text] if parts is None else parts},
            'metadata': {'attachments': [] if attachments is None else attachments},
        }},
    }}


class InlineArtifactReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.store = Store(self.base / 'state')

    def tearDown(self):
        for path in self.base.rglob('*'):
            if path.is_file():
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        self.temporary.cleanup()

    def export(self, raw):
        path = self.base / 'conversations.json'
        path.write_text(json.dumps([raw], ensure_ascii=False), encoding='utf-8')
        return path

    def test_inline_markdown_without_metadata_is_unreviewed_evidence(self):
        reference = 'sandbox:/mnt/data/decision_history.md'
        text = '[Download history](' + reference + ')'
        path = self.export(conversation(text))
        preview = importer.preview(self.store, path)
        self.assertEqual(preview['counts']['attachments'], 1)
        self.assertEqual([i['kind'] for i in preview['issues']], ['attachment_unreviewed'])
        importer.import_source(self.store, path)
        attachment = self.store.one('SELECT * FROM attachments')
        self.assertEqual(attachment['path'], reference)
        self.assertEqual(attachment['status'], 'preserved_unparsed')
        self.assertEqual(json.loads(attachment['detail'])['archive_members'], [])
        message = self.store.one('SELECT * FROM messages')
        self.assertEqual(message['body'], text)
        self.assertEqual(json.loads(message['raw_json'])['message']['metadata']['attachments'], [])
        issue = self.store.one("SELECT * FROM issues WHERE kind='attachment_unreviewed'")
        self.assertEqual(issue['message_id'], message['id'])
        self.assertEqual(issue['resolved'], 0)

    def test_formats_and_structured_metadata_refs_are_exactly_deduplicated(self):
        first = 'sandbox:/mnt/data/history(draft).md'
        second = 'sandbox:/mnt/data/space%20literal.md'
        text = '\n'.join([
            '[Markdown](' + first + ')',
            '<a href="' + first + '">HTML</a>',
            '<Link url="' + second + '" title="GenUI"/>',
            '`' + second + '`',
        ])
        raw = conversation(text, parts=[text, {'asset_pointer': first, 'asset_marker': 'structured'}],
                           attachments=[{'id': first, 'metadata_marker': 'metadata'}, {'name': second}])
        path = self.export(raw)
        self.assertEqual(importer.preview(self.store, path)['counts']['attachments'], 2)
        importer.import_source(self.store, path)
        attachments = self.store.rows('SELECT * FROM attachments ORDER BY path')
        self.assertEqual({a['path'] for a in attachments}, {first, second})
        self.assertEqual(len(attachments), 2)
        self.assertTrue(all(a['status'] == 'preserved_unparsed' for a in attachments))
        first_detail = next(a['detail'] for a in attachments if a['path'] == first)
        self.assertIn('structured', first_detail)
        self.assertIn('metadata', first_detail)
        self.assertIn('sandbox', first_detail)
        self.assertEqual(self.store.one("SELECT COUNT(*) n FROM issues WHERE kind='attachment_unreviewed'")['n'], 2)

    def test_non_sandbox_paths_are_not_attachments_and_no_reference_is_opened(self):
        private_path = self.base / 'private.md'
        private_path.write_text('This file must not be read.', encoding='utf-8')
        text = '\n'.join([
            str(private_path), 'C:\\Notes\\history.md', '/mnt/data/history.md',
            'file:///mnt/data/history.md', 'https://example.invalid/history.md',
            'sandbox-not-a-uri', '[ordinary](./history.md)',
        ])
        path = self.export(conversation(text))
        original_open = Path.open

        def guarded_open(target, *args, **kwargs):
            if target == private_path:
                self.fail('Importer opened a path merely mentioned in source text.')
            return original_open(target, *args, **kwargs)

        with mock.patch.object(Path, 'open', guarded_open), \
                mock.patch('urllib.request.urlopen', side_effect=AssertionError('Network access')), \
                mock.patch('socket.create_connection', side_effect=AssertionError('Network access')):
            report = importer.import_source(self.store, path)
        self.assertEqual(report['counts']['attachments'], 0)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM attachments')['n'], 0)
        self.assertEqual(self.store.one("SELECT COUNT(*) n FROM issues WHERE kind='attachment_unreviewed'")['n'], 0)

    def test_quoted_reference_keeps_literal_trailing_parenthesis(self):
        reference = 'sandbox:/mnt/data/literal)'
        path = self.export(conversation('<Link url="' + reference + '"/>'))
        importer.import_source(self.store, path)
        self.assertEqual(self.store.one('SELECT path FROM attachments')['path'], reference)

    def test_zip_mapping_uses_actual_member_path_and_remains_unreviewed(self):
        mapped = 'sandbox:/mnt/data/history.md'
        unmatched = 'sandbox:/mnt/data/name_only.md'
        path = self.base / 'export.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('conversations.json', json.dumps([conversation(
                '[mapped](' + mapped + ') [unmapped](' + unmatched + ')')]))
            archive.writestr('mnt/data/history.md', 'Preserved but not semantically reviewed.')
            archive.writestr('name_only.md', 'A matching basename alone is insufficient.')
        with mock.patch('urllib.request.urlopen', side_effect=AssertionError('Network access')):
            importer.import_source(self.store, path)
        attachments = {a['path']: a for a in self.store.rows('SELECT * FROM attachments')}
        self.assertEqual(json.loads(attachments[mapped]['detail'])['archive_members'], ['mnt/data/history.md'])
        self.assertEqual(json.loads(attachments[unmatched]['detail'])['archive_members'], [])
        self.assertEqual({a['status'] for a in attachments.values()}, {'preserved_unparsed'})
        issues = self.store.rows("SELECT * FROM issues WHERE kind='attachment_unreviewed'")
        self.assertEqual(len(issues), 2)
        self.assertTrue(all(not i['resolved'] for i in issues))
        self.assertTrue(any('找到原件成员' in i['detail'] for i in issues))
        cid = self.store.one('SELECT id FROM conversations')['id']
        self.assertNotEqual(review.conversation_report(self.store, cid)['recommendation'], '可清理候选')

    def test_repeat_import_does_not_duplicate_or_resolve_attachment_issues(self):
        path = self.export(conversation('[artifact](sandbox:/mnt/data/history.md)'))
        first = importer.import_source(self.store, path)
        original_hash = self.store.one('SELECT content_hash FROM messages')['content_hash']
        second = importer.import_source(self.store, path)
        self.assertEqual(first['batch_id'], second['batch_id'])
        self.assertEqual(second['new_messages'], 0)
        self.assertEqual(second['updated_messages'], 0)
        self.assertEqual(second['unchanged_messages'], 1)
        self.assertEqual(self.store.one('SELECT content_hash FROM messages')['content_hash'], original_hash)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM attachments')['n'], 1)
        self.assertEqual(self.store.one('SELECT COUNT(*) n FROM message_sources')['n'], 1)
        issues = self.store.rows("SELECT * FROM issues WHERE kind='attachment_unreviewed'")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]['resolved'], 0)

    def test_newly_discovered_refs_stale_old_attestations_without_changing_raw_hash(self):
        path = self.export(conversation('[artifact](sandbox:/mnt/data/history.md)'))
        # Model a source imported by the older adapter, which retained the full
        # raw node but did not inventory inline download references.
        with mock.patch.object(importer, '_attachment_references', side_effect=lambda text, attachments: list(attachments)):
            importer.import_source(self.store, path)
        message = self.store.one('SELECT * FROM messages')
        cid = message['conversation_id']
        review.set_message_review(self.store, message['id'], 'no_archive', 'Synthetic test simulates an older user coverage decision.')
        review.set_review(self.store, cid, semantic_reviewed=True, reverse_reviewed=True,
                          reason='Synthetic test simulates prior human attestations.')
        report = importer.import_source(self.store, path)
        self.assertEqual(report['unchanged_messages'], 1)
        self.assertEqual(self.store.one('SELECT content_hash FROM messages')['content_hash'], message['content_hash'])
        self.assertEqual(report['requires_re_review'], [cid])
        human = self.store.one('SELECT * FROM reviews WHERE conversation_id=?', (cid,))
        self.assertFalse(human['semantic_reviewed'])
        self.assertFalse(human['reverse_reviewed'])
        # Re-importing a known reference must neither undo a later human review
        # nor automatically clear the attachment uncertainty.
        review.set_review(self.store, cid, semantic_reviewed=True, reverse_reviewed=True,
                          reason='Synthetic test simulates a later human check, with the issue still open.')
        repeated = importer.import_source(self.store, path)
        self.assertEqual(repeated['requires_re_review'], [])
        result = review.conversation_report(self.store, cid)
        self.assertEqual(result['recommendation'], '待人工确认')
        self.assertTrue(result['human_review']['semantic_reviewed'])
        self.assertEqual(self.store.one("SELECT resolved FROM issues WHERE kind='attachment_unreviewed'")['resolved'], 0)

    def test_html_attribute_refs_survive_plain_text_adaptation(self):
        reference = 'sandbox:/mnt/data/linked.md'
        path = self.base / 'note.html'
        path.write_text('<p><a href="' + reference + '">Download</a></p><Link url="' + reference + '"/>', encoding='utf-8')
        report = importer.import_source(self.store, path, family='memo')
        self.assertEqual(report['counts']['attachments'], 1)
        self.assertNotIn(reference, self.store.one('SELECT body FROM messages')['body'])
        attachment = self.store.one('SELECT * FROM attachments')
        self.assertEqual(attachment['path'], reference)
        self.assertEqual(attachment['status'], 'preserved_unparsed')
        self.assertEqual(self.store.one("SELECT resolved FROM issues WHERE kind='attachment_unreviewed'")['resolved'], 0)

    def test_docx_paragraph_text_refs_are_inventoried_across_runs(self):
        xml = '''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>[artifact](sandbox:/mnt/</w:t></w:r><w:r><w:t>data/history.md)</w:t></w:r></w:p><w:p><w:r><w:t>C:\\Notes\\ordinary.md</w:t></w:r></w:p></w:body></w:document>'''
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            archive.writestr('word/document.xml', xml)
        path = self.base / 'note.docx'
        path.write_bytes(stream.getvalue())
        report = importer.import_source(self.store, path, family='memo')
        self.assertEqual(report['counts']['attachments'], 1)
        attachment = self.store.one('SELECT * FROM attachments')
        self.assertEqual(attachment['path'], 'sandbox:/mnt/data/history.md')
        self.assertEqual(attachment['status'], 'preserved_unparsed')
        self.assertEqual(self.store.one("SELECT resolved FROM issues WHERE kind='attachment_unreviewed'")['resolved'], 0)


if __name__ == '__main__':
    unittest.main()
