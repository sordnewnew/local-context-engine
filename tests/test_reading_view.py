"""Clean reading and search without changing imported evidence."""

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import importer
from app.main import create_app
from scripts.demo import conversation


class ReadingViewTests(unittest.TestCase):
    def test_export_citations_are_hidden_and_explicit_web_sources_stay_available(self):
        user_body = '我看到 <Cite ref="turn2search3" /> 这种符号。'
        display = '读这段正文。[原链接](https://example.org/link)'
        raw_body = '读这段<Cite refs={["turn1search2"]}/>正文。[原链接](https://example.org/link)'
        chat = conversation('reading', '阅读样例', [user_body, raw_body])
        source = {'title': '已记录的网页', 'url': 'https://example.org/source'}
        chat['mapping']['reading-m2']['message']['metadata']['content_references'] = [
            {'type': 'grouped_webpages', 'items': [source, {'url': 'javascript:alert(1)'}]},
            {'type': 'sources_footnote', 'sources': [source]},
            {'type': 'search_result', 'items': [{'url': 'https://example.org/uncited'}]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / 'chat.json'
            path.write_text(json.dumps([chat], ensure_ascii=False), encoding='utf-8')
            app = create_app(folder / 'home')
            store = app.state.store
            importer.import_source(store, path)
            cid = store.one('SELECT id FROM conversations')['id']
            before = store.rows('SELECT * FROM messages ORDER BY id')
            with TestClient(app, base_url='http://127.0.0.1') as client:
                messages = client.get(f'/api/chats/{cid}').json()['messages']
                user, answer = messages
                self.assertNotIn('display_body', user)
                self.assertEqual(user['body'], user_body)
                self.assertEqual(answer['display_body'], display)
                self.assertEqual(answer['body'], raw_body)
                self.assertEqual(answer['web_sources'], [source])
                evidence = client.get(f'/api/messages/{answer["id"]}/evidence').json()
                self.assertEqual(evidence['raw'], chat['mapping']['reading-m2'])
                self.assertEqual(evidence['display_body'], display)
                self.assertEqual(evidence['web_sources'], [source])
                hits = client.get('/api/search', params={'q': '正文'}).json()['messages']
                self.assertEqual([m['display_body'] for m in hits], [display])
                self.assertFalse(client.get('/api/search', params={'q': 'turn1search2'}).json()['messages'])
                hits = client.get('/api/search', params={'q': 'turn2search3'}).json()['messages']
                self.assertEqual([m['body'] for m in hits], [user_body])
            self.assertEqual(store.rows('SELECT * FROM messages ORDER BY id'), before)
            self.assertFalse(store.rows('SELECT * FROM review_items'))
