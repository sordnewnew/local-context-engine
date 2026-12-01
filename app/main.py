"""Loopback-only local application. No outbound model/service calls."""
from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path
from urllib.parse import urlsplit

os.environ.setdefault('OTEL_SDK_DISABLED', 'true')
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .presentation import readable_message_body
from .store import Store, atomic_write, now, safe_path, uid

BASE = Path(__file__).resolve().parents[1]


def _reading_fields(message):
    body = readable_message_body(message['body'], message['role'])
    if body == message['body']:
        return {}
    fields = {'display_body': body}
    try:
        raw = json.loads(message.get('raw_json') or '{}')
    except (ValueError, TypeError):
        return fields
    node = raw.get('message') if isinstance(raw, dict) else None
    metadata = node.get('metadata') if isinstance(node, dict) else None
    references = metadata.get('content_references') if isinstance(metadata, dict) else None
    sources = {}
    if isinstance(references, list):
        for reference in references:
            if not isinstance(reference, dict):
                continue
            if reference.get('type') == 'grouped_webpages':
                items = reference.get('items')
            elif reference.get('type') == 'sources_footnote':
                items = reference.get('sources')
            else:
                continue
            for item in items if isinstance(items, list) else []:
                url = item.get('url') if isinstance(item, dict) else None
                if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or c == '\\' for c in url):
                    continue
                try:
                    parsed = urlsplit(url)
                    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None:
                        continue
                except ValueError:
                    continue
                title = item.get('title')
                sources.setdefault(url, {'url': url, 'title': title if isinstance(title, str) and title.strip() else parsed.hostname})
    if sources:
        fields['web_sources'] = list(sources.values())
    return fields


def create_app(home=None):
    from . import importer, knowledge, review, backup
    store = Store(home or os.environ.get('MYCONTEXT_HOME', BASE))
    app = FastAPI(title='My Context', docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    token = secrets.token_urlsafe(32)
    lock = threading.RLock()
    app.mount('/static', StaticFiles(directory=BASE / 'app' / 'static'), name='static')

    @app.middleware('http')
    async def local_security(request: Request, call_next):
        host = request.headers.get('host', '')
        hostname = host.split(':')[0]
        if hostname not in {'127.0.0.1', 'localhost'}:
            return JSONResponse({'error': '仅允许本机访问；本版未启用局域网访问'}, 403)
        origin = request.headers.get('origin')
        if origin and origin != f'{request.url.scheme}://{host}':
            return JSONResponse({'error': '拒绝跨站请求'}, 403)
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            if not secrets.compare_digest(request.headers.get('x-csrf-token', ''), token):
                return JSONResponse({'error': '请求校验失败，请刷新页面'}, 403)
            length = request.headers.get('content-length', '0')
            if not length.isdigit() or int(length) > 32 * 1024 * 1024:
                return JSONResponse({'error': '请求过大；请使用本地路径导入大文件'}, 413)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.exception_handler(ValueError)
    @app.exception_handler(KeyError)
    @app.exception_handler(FileNotFoundError)
    def bad_request(request, exc):
        return JSONResponse({'error': str(exc)}, status_code=409 if '冲突' in str(exc) else 400)

    def authorized_path(value):
        target = Path(value).expanduser().resolve()
        roots = store.setting('import_roots', [str(Path.home() / 'Downloads'), str(Path.home() / 'Documents' / 'Codex'), str(store.root / 'examples')])
        for root in roots:
            root = Path(root).resolve()
            if target == root:
                if target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
                    raise ValueError('不允许符号链接来源')
                return target
            if target.is_relative_to(root):
                return safe_path(root, target.relative_to(root))
        raise ValueError('来源不在已授权目录内。请用启动命令 --allow-import 添加目录后重启。')

    @app.get('/')
    def index():
        return FileResponse(BASE / 'app' / 'static' / 'index.html')

    @app.get('/api/session')
    def session():
        return {'csrf': token}

    @app.get('/api/health')
    def health():
        return {'app': 'my-context', 'pid': os.getpid(), 'home': str(store.root), 'launch_id': os.environ.get('MYCONTEXT_LAUNCH_ID')}

    @app.post('/api/server/stop')
    def stop_local_server():
        server = getattr(app.state, 'server', None)
        if server is None:
            raise ValueError('此服务不支持通过启动器停止')
        server.should_exit = True
        return {'stopping': True}

    @app.get('/api/status')
    def status():
        counts = {table: store.one(f'SELECT COUNT(*) n FROM {table}')['n'] for table in ['conversations', 'messages', 'entries', 'topics', 'batches']}
        return {'counts': counts, 'home': str(store.root), 'vault': str(store.vault), 'database': str(store.db_path),
                'backups_path': str(store.root / 'backups'), 'batches': store.rows('SELECT * FROM batches ORDER BY imported_at DESC'),
                'backups': store.rows('SELECT id,path,verified_at,created_at FROM backups ORDER BY created_at DESC'),
                'import_roots': store.setting('import_roots', [str(Path.home() / 'Downloads'), str(Path.home() / 'Documents' / 'Codex')]),
                'source_context': store.setting('source_context', 'ChatGPT 全局记录较新；历史 Codex 其次；旧备忘录、Gemini 较早（Gemini 待提供）。来源顺序不等于逐条决定时间；旧观念需有证据才能确认被替代。')}

    @app.get('/api/search')
    def search(q='', type=None, status=None, topic=None, source=None, from_date=None, to_date=None, limit: int = 60):
        return importer.search(store, q, limit=min(max(limit, 1), 200), type=type or None, status=status or None, topic=topic or None, source=source or None, from_date=from_date or None, to_date=to_date or None)

    @app.post('/api/pick-source')
    def pick_source(payload: dict):
        import subprocess, sys
        result = subprocess.run([sys.executable, str(BASE / 'scripts' / 'pick_source.py'), 'directory' if payload.get('directory') else 'file'], capture_output=True, timeout=300)
        if result.returncode:
            raise ValueError('系统文件选择器不可用，请直接填写完整本地路径')
        selected = json.loads(result.stdout.decode('utf-8'))
        if selected.get('path'):
            # Explicit selection grants access to the selected parent only.
            path = Path(selected['path']).resolve()
            root = path if path.is_dir() else path.parent
            roots = store.setting('import_roots', [str(Path.home() / 'Downloads'), str(Path.home() / 'Documents' / 'Codex')])
            store.set_setting('import_roots', list(dict.fromkeys([*roots, str(root)])))
        return selected

    @app.post('/api/import-preview')
    def import_preview(payload: dict):
        with lock:
            return importer.preview(store, authorized_path(payload['path']), family=payload.get('family', 'chatgpt'))

    @app.post('/api/import')
    def import_data(payload: dict):
        with lock:
            path = authorized_path(payload['path'])
            # Bind preview selection to the same immutable bytes.
            expected = payload.get('source_sha')
            if expected:
                actual = importer.preview(store, path, family=payload.get('family', 'chatgpt'))
                if actual.get('source_sha') != expected:
                    raise ValueError('预览后来源已改变，请重新预览')
            return importer.import_source(store, path, selected_ids=payload.get('selected_ids'), family=payload.get('family', 'chatgpt'))

    @app.get('/api/chats')
    def chats(q='', offset: int = 0, limit: int = 40):
        pattern = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        rows = store.rows("SELECT c.*,COUNT(m.id) message_count FROM conversations c LEFT JOIN messages m ON m.conversation_id=c.id WHERE c.title LIKE ? ESCAPE '\\' GROUP BY c.id ORDER BY c.created_at DESC LIMIT ? OFFSET ?", (pattern, min(max(limit, 1), 100), max(offset, 0)))
        auxiliary_counts = {}
        for item in importer.auxiliary_messages(store).values():
            cid = item['conversation_id']
            auxiliary_counts[cid] = auxiliary_counts.get(cid, 0) + 1
        for row in rows:
            row['raw_message_count'] = row['message_count']
            row['auxiliary_count'] = auxiliary_counts.get(row['id'], 0)
            row['message_count'] -= row['auxiliary_count']
        return {'chats': rows, 'total': store.one("SELECT COUNT(*) n FROM conversations WHERE title LIKE ? ESCAPE '\\'", (pattern,))['n']}

    @app.get('/api/chats/{cid}')
    def chat(cid: str):
        with lock, store.read_scope():
            conversation = store.one('SELECT * FROM conversations WHERE id=?', (cid,))
            if not conversation:
                raise ValueError('会话不存在')
            messages = store.rows('SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at IS NULL,created_at,rowid', (cid,))
            for m in messages:
                m['entries'] = store.rows('SELECT e.id,e.title,e.status,s.quote FROM entries e JOIN entry_sources s ON s.entry_id=e.id WHERE s.message_id=?', (m['id'],))
                m['coverage'] = store.one('SELECT * FROM review_items WHERE message_id=?', (m['id'],))
                m['attachments'] = store.rows('SELECT * FROM attachments WHERE message_id=?', (m['id'],))
                m.update(importer.message_presentation(m))
                m.update(_reading_fields(m))
                m.pop('raw_json', None)
                m['versions'] = store.rows('SELECT id,batch_id,content_hash,created_at FROM message_versions WHERE message_id=?', (m['id'],))
            report = review.conversation_report(store, cid)
            return {'chat': conversation, 'messages': messages, 'report': report,
                    'issues': report['issues'],
                    'topics': store.rows('SELECT t.* FROM topics t JOIN conversation_topics ct ON ct.topic_id=t.id WHERE ct.conversation_id=?', (cid,)),
                    'batches': store.rows('SELECT b.* FROM batches b JOIN conversation_batches cb ON cb.batch_id=b.id WHERE cb.conversation_id=?', (cid,))}
    @app.get('/api/reports')
    def reports():
        with lock, store.read_scope():
            return {'reports': review.list_reports(store)}
    @app.get('/api/compare')
    def compare(left: str, right: str):
        return importer.compare_conversations(store, left, right)

    @app.post('/api/review/{cid}')
    def update_review(cid: str, payload: dict):
        with lock:
            action = payload.pop('action', 'conversation')
            if action in {'message', 'message_note'}:
                m = store.one('SELECT conversation_id FROM messages WHERE id=?', (payload['message_id'],))
                if not m or m['conversation_id'] != cid:
                    raise ValueError('消息不属于此会话')
                if action == 'message_note':
                    return review.set_message_note(store, payload['message_id'], payload.get('note'))
                return review.set_message_review(store, payload['message_id'], payload['disposition'], payload.get('rationale', ''))
            return review.set_review(store, cid, **payload)

    @app.get('/api/messages/{message_id}/evidence')
    def message_evidence(message_id: str):
        row = store.one('SELECT * FROM messages WHERE id=?', (message_id,))
        if not row:
            raise ValueError('来源消息不存在')
        row.update(importer.message_presentation(row, store.rows('SELECT id FROM attachments WHERE message_id=?', (message_id,))))
        row.update(_reading_fields(row))
        row['raw'] = json.loads(row.pop('raw_json') or '{}')
        row['versions'] = store.rows('SELECT * FROM message_versions WHERE message_id=?', (message_id,))
        row['source_batches'] = store.rows('SELECT ms.*,b.source_sha,b.source_path,b.family FROM message_sources ms JOIN batches b ON b.id=ms.batch_id WHERE ms.message_id=?', (message_id,))
        return row

    @app.post('/api/review-batch')
    def review_batch(payload: dict):
        with lock:
            reports = [review.conversation_report(store, c) for c in payload['ids']]
            if any(r.get('recommendation') != '可清理候选' for r in reports):
                raise ValueError('批量审核仅适用于已满足全部门槛的可清理候选，请展开其他项目逐条审核')
            return {'results': [review.set_review(store, c, decision=payload['decision'], reason=payload.get('reason', '批量人工审核')) for c in payload['ids']]}

    @app.post('/api/issues/{issue_id}')
    def issue(issue_id: str, payload: dict):
        with lock:
            return review.resolve_issue(store, issue_id, payload['note'])

    @app.get('/api/entries')
    def entries(q='', type=None, status=None):
        return {'entries': knowledge.list_entries(store, q=q, type=type or None, status=status or None)}

    @app.get('/api/entries/{eid}')
    def entry(eid: str):
        return knowledge.get_entry(store, eid)

    @app.post('/api/entries')
    def save_entry(payload: dict):
        with lock:
            return knowledge.save_entry(store, payload['metadata'], payload['body'], expected_hash=payload.get('expected_hash'))

    @app.get('/api/entries/{eid}/history')
    def history(eid: str):
        return {'versions': knowledge.entry_history(store, eid)}

    @app.post('/api/entries/{eid}/restore')
    def restore_entry(eid: str, payload: dict):
        with lock:
            return knowledge.restore_entry(store, eid, payload['version_id'], payload['expected_hash'])

    @app.post('/api/reindex')
    def reindex():
        with lock:
            return knowledge.reindex(store)

    @app.get('/api/topics')
    def topics():
        return {'topics': store.rows('SELECT t.*,COUNT(ct.conversation_id) conversation_count FROM topics t LEFT JOIN conversation_topics ct ON ct.topic_id=t.id GROUP BY t.id ORDER BY t.name')}

    @app.post('/api/topics/undo')
    def topic_undo():
        with lock:
            return knowledge.undo_topic_operation(store)

    @app.get('/api/topics/{tid}')
    def topic(tid: str):
        return knowledge.topic_timeline(store, tid)

    @app.post('/api/topics')
    def topic_create(payload: dict):
        with lock:
            return knowledge.create_topic(store, payload['name'], payload.get('aliases', []))

    @app.post('/api/topics/{tid}')
    def topic_action(tid: str, payload: dict):
        with lock:
            if payload['action'] == 'assign':
                return knowledge.assign_topic(store, tid, payload['conversation_ids'])
            if payload['action'] == 'merge':
                return knowledge.merge_topics(store, tid, payload['target_id'])
            if payload['action'] == 'split':
                return knowledge.split_topic(store, tid, payload['name'], payload['conversation_ids'])
            raise ValueError('未知主题操作')

    @app.post('/api/relations')
    def relation(payload: dict):
        with lock:
            return knowledge.save_relation(store, payload['relation'], confirmed=bool(payload.get('confirmed', False)))

    @app.post('/api/analysis-package')
    def analysis(payload: dict):
        with lock:
            return review.export_analysis_package(store, payload['conversation_ids'], payload.get('questions', ''))

    @app.get('/api/candidates')
    def candidates():
        with lock, store.read_scope():
            batches = store.rows('SELECT * FROM candidate_batches ORDER BY imported_at DESC')
            auxiliary = importer.auxiliary_messages(store)
            for batch in batches:
                batch['review_state'] = review.batch_review_state(store, batch['id'], auxiliary)
            return {'batches': batches}

    @app.post('/api/candidates')
    def stage(payload: dict):
        with lock:
            return review.stage_candidates(store, payload)

    @app.get('/api/candidates/{bid}/diffs')
    def candidate_diff(bid: str):
        return {'diffs': review.candidate_diffs(store, bid)}

    @app.get('/api/candidates/{bid}/coverage')
    def candidate_coverage(bid: str):
        batch = store.one('SELECT payload_json FROM candidate_batches WHERE id=?', (bid,))
        if not batch:
            raise ValueError('候选批次不存在')
        payload = json.loads(batch['payload_json'])
        package = review._load_package(store, payload['package_id'])
        proposed = {item['message_id'] for item in payload.get('message_reviews', [])}
        messages = [{**m, 'conversation_id': c['id']} for c in package['conversations'] for m in c['messages']]
        raw_total, raw_proposed = len(messages), len(proposed)
        auxiliary = importer.auxiliary_messages(store)
        current_hashes = {m['id']: m['content_hash'] for c in package['conversations']
                          for m in store.rows('SELECT id,content_hash FROM messages WHERE conversation_id=?', (c['id'],))}
        hidden = {m['id'] for m in messages if m['id'] in auxiliary and current_hashes.get(m['id']) == m['content_hash']}
        messages = [m for m in messages if m['id'] not in hidden]
        proposed -= hidden
        omitted = [{'id': m['id'], 'conversation_id': m['conversation_id'], 'role': m['role'],
                    'body': readable_message_body(m['body'], m['role'])[:180]}
                   for m in messages if m['id'] not in proposed]
        suggestions = [item for item in payload.get('message_reviews', []) if item['message_id'] not in hidden]
        by_id = {m['id']: m for m in messages}
        pending = [{'id': item['message_id'], 'conversation_id': by_id[item['message_id']]['conversation_id'],
                    'body': readable_message_body(by_id[item['message_id']]['body'], by_id[item['message_id']]['role'])[:180],
                    'rationale': item['rationale']}
                   for item in suggestions if item['disposition'] == 'pending']
        counts = {state: sum(item['disposition'] == state for item in suggestions)
                  for state in ('archived', 'no_archive', 'pending')}
        return {'total': len(messages), 'proposed': len(proposed), 'omitted': omitted,
                'raw_total': raw_total, 'raw_proposed': raw_proposed, 'auxiliary_count': len(hidden),
                'auxiliary_proposed_count': raw_proposed - len(proposed), 'suggestion_counts': counts, 'pending': pending}

    @app.post('/api/candidates/read-inbox')
    def read_inbox(payload: dict):
        with lock:
            path = safe_path(store.vault / 'inbox', payload['filename'])
            if path.suffix.lower() not in {'.json', '.jsonl'} or path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError('候选需为16MB以内的JSON/JSONL')
            raw = path.read_text(encoding='utf-8-sig')
            if path.suffix == '.jsonl':
                batches = [json.loads(line) for line in raw.splitlines() if line.strip()]
                return {'results': [review.stage_candidates(store, b) for b in batches]}
            return review.stage_candidates(store, json.loads(raw))

    @app.post('/api/candidates/{bid}/approve')
    def approve(bid: str):
        with lock:
            return review.approve_candidates(store, bid)

    @app.get('/api/candidates/{bid}/state')
    def candidate_state(bid: str):
        with lock, store.read_scope():
            return review.batch_review_state(store, bid, importer.auxiliary_messages(store))

    @app.get('/api/candidates/{bid}/context')
    def candidate_context(bid: str):
        with lock, store.read_scope():
            batch = store.one('SELECT payload_json FROM candidate_batches WHERE id=?', (bid,))
            if not batch:
                raise ValueError('候选批次不存在')
            payload = json.loads(batch['payload_json'])
            package = review._load_package(store, payload['package_id'], check_current_sources=False)
            cited = {item['message_id'] for item in payload.get('message_reviews', [])}
            for item in payload.get('candidates', []) + payload.get('relations', []):
                cited.update(s if isinstance(s, str) else s['message_id'] for s in item.get('sources', []))
            conversations = package['conversations']
            current = {
                m['id']: m['content_hash'] for c in conversations
                for m in store.rows('SELECT id,content_hash FROM messages WHERE conversation_id=?', (c['id'],))
            } if cited else {}
            auxiliary = importer.auxiliary_messages(store)
            return {'messages': {
                m['id']: {'id': m['id'], 'conversation_id': c['id'], 'role': m['role'],
                          'created_at': m.get('created_at'), 'body': readable_message_body(m['body'], m['role'])[:180],
                          'title': c['title'], 'family': next((b['family'] for b in c.get('batches', [])), None),
                          'source_changed': current.get(m['id']) != m['content_hash'],
                          **({key: auxiliary[m['id']][key] for key in ('reviewable', 'auxiliary_kind')}
                             if m['id'] in auxiliary and current.get(m['id']) == m['content_hash']
                             else {'reviewable': True, 'auxiliary_kind': None})}
                for c in conversations for m in c['messages'] if m['id'] in cited},
                'entry_titles': {e['id']: e['title'] for e in store.rows('SELECT id,title FROM entries')}}

    @app.post('/api/candidates/{bid}/items')
    def candidate_items(bid: str, payload: dict):
        allowed = {'action', 'candidate_ids', 'message_ids', 'relation_ids', 'reason'}
        if set(payload) - allowed:
            raise ValueError('审批请求包含未知字段')
        with lock:
            return review.review_selected(store, bid, payload.get('action'),
                                          candidate_ids=payload.get('candidate_ids'),
                                          message_ids=payload.get('message_ids'),
                                          relation_ids=payload.get('relation_ids'),
                                          reason=payload.get('reason', ''))

    @app.post('/api/candidates/{bid}/reject')
    def reject(bid: str, payload: dict):
        with lock:
            return review.reject_candidates(store, bid, payload['reason'])

    @app.post('/api/backups')
    def create_backup():
        with lock:
            return backup.create_backup(store)

    @app.post('/api/integrity')
    def data_integrity():
        from .integrity import check_integrity
        with lock:
            return check_integrity(store)

    @app.post('/api/backups/{bid}/verify')
    def verify_backup(bid: str):
        with lock:
            return backup.verify_backup(store, bid)

    @app.post('/api/backups/{bid}/restore')
    def restore_backup(bid: str):
        with lock:
            target = store.root / '.local' / ('restore-' + uid())
            return backup.restore_backup(store, bid, target)

    @app.get('/api/cleanup.csv')
    def cleanup_csv():
        with lock, store.read_scope():
            return Response(review.export_cleanup_csv(store), media_type='text/csv; charset=utf-8', headers={'Content-Disposition': 'attachment; filename="cleanup_review.csv"'})
    return app
