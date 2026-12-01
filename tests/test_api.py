import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


class LocalWebSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = create_app(self.temp.name)
        self.client = TestClient(self.app, base_url='http://127.0.0.1')
        self.token = self.client.get('/api/session').json()['csrf']
        self.headers = {'X-CSRF-Token': self.token}

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def test_local_application_and_csp(self):
        result = self.client.get('/')
        self.assertEqual(result.status_code, 200)
        self.assertIn("script-src 'self'", result.headers['Content-Security-Policy'])
        self.assertNotIn('https://', result.text)
        self.assertIn('no-store', result.headers['cache-control'])

    def test_dns_rebinding_host_is_rejected(self):
        self.assertEqual(self.client.get('/api/status', headers={'Host': 'evil.example:8765'}).status_code, 403)

    def test_mutation_requires_session_csrf(self):
        self.assertEqual(self.client.post('/api/topics', json={'name': '安全测试'}).status_code, 403)

    def test_cross_origin_is_rejected_even_with_token(self):
        headers = {**self.headers, 'Origin': 'https://evil.example'}
        self.assertEqual(self.client.post('/api/topics', json={'name': '安全测试'}, headers=headers).status_code, 403)

    def test_local_mutation_is_persistent(self):
        result = self.client.post('/api/topics', json={'name': '中文主题', 'aliases': ['中文别名']}, headers=self.headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.client.get('/api/topics').json()['topics'][0]['name'], '中文主题')

    def test_unauthorized_source_path_is_rejected(self):
        source = Path(self.temp.name) / 'outside.txt'
        source.write_text('这个目录没有授权给Web导入', encoding='utf-8')
        result = self.client.post('/api/import-preview', json={'path': str(source)}, headers=self.headers)
        self.assertEqual(result.status_code, 400)
        self.assertIn('授权', result.json()['error'])

    def test_inbox_traversal_is_rejected(self):
        result = self.client.post('/api/candidates/read-inbox', json={'filename': '../../outside.json'}, headers=self.headers)
        self.assertEqual(result.status_code, 400)
        self.assertIn('路径', result.json()['error'])

    def test_no_online_deletion_route(self):
        self.assertEqual(self.client.post('/api/delete-chatgpt', json={}, headers=self.headers).status_code, 404)
        self.assertEqual(self.client.delete('/api/chats/example', headers=self.headers).status_code, 405)

    def test_csv_download_is_real(self):
        result = self.client.get('/api/cleanup.csv')
        self.assertEqual(result.status_code, 200)
        self.assertIn('cleanup_review.csv', result.headers['Content-Disposition'])

    def test_script_content_never_uses_html_injection(self):
        result = self.client.get('/static/app.js')
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('innerHTML', result.text)
        self.assertNotIn('insertAdjacentHTML', result.text)


if __name__ == '__main__':
    unittest.main()
