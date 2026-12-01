"""Markdown is authoritative; SQLite only indexes metadata and provenance."""
from __future__ import annotations

import json
import re
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path
from datetime import datetime

import yaml

from .store import atomic_write, digest, file_hash, now, safe_path, uid

WRITE_LOCK = threading.RLock()
RELATION_TYPES = {'duplicate_of', 'extends', 'refines', 'supersedes', 'rejected_in_favor_of', 'contradicts', 'related_to'}
ENTRY_DIRS = ('knowledge', 'ideas', 'profile', 'projects', 'topics')
EVIDENCE_TYPES = {'explicit_fact', 'confirmed_conclusion', 'observation', 'inference', 'proposal', 'open_question', 'idea', 'decision', 'state_change'}
STATUSES = {'draft', 'confirmed', 'exploring', 'historical', 'superseded', 'rejected', 'paused', 'uncertain', 'coexisting', 'archived'}


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', value):
        raise ValueError('id 仅允许字母、数字、下划线、点、冒号和连字符')
    return value


def parse_markdown(text):
    text = text.replace('\r\n', '\n')
    if not text.startswith('---\n'):
        raise ValueError('Markdown 缺少 YAML frontmatter')
    match = re.search(r'^---[ \t]*$', text[4:], re.MULTILINE)
    if not match:
        raise ValueError('frontmatter 未闭合')
    try:
        metadata = yaml.safe_load(text[4:4 + match.start()])
    except yaml.YAMLError:
        raise ValueError('frontmatter YAML 无法解析；原文件已保留，请检查编辑器中的语法') from None
    if not isinstance(metadata, dict):
        raise ValueError('frontmatter 必须是对象')
    return metadata, text[4 + match.end():].lstrip('\r\n')


def normalize_sources(store, sources):
    result = []
    if not isinstance(sources, list):
        raise ValueError('sources 必须是列表')
    seen = set()
    for item in sources:
        if isinstance(item, str):
            item = {'message_id': item, 'quote': ''}
        if not isinstance(item, dict) or not isinstance(item.get('message_id'), str):
            raise ValueError('每个来源必须有 message_id')
        message = store.one('SELECT id,body,content_hash FROM messages WHERE id=?', (item['message_id'],))
        if not message:
            raise ValueError('来源消息不存在：' + item['message_id'])
        quote = item.get('quote', '')
        if not isinstance(quote, str) or (quote and quote not in message['body']):
            raise ValueError('来源摘录与原消息不一致：' + item['message_id'])
        if item.get('content_hash') and item['content_hash'] != message['content_hash']:
            raise ValueError('来源消息已更新，请重新审阅：' + item['message_id'])
        if message['id'] not in seen:
            result.append({'message_id': message['id'], 'quote': quote, 'content_hash': message['content_hash']})
            seen.add(message['id'])
    return result


def _metadata(store, value, old=None):
    value = dict(value)
    value['id'] = _identifier(value.get('id') or uid('entry_'))
    value['type'] = str(value.get('type', 'knowledge'))
    value['title'] = str(value.get('title') or value['id'])[:500]
    value['status'] = value.get('status', 'draft')
    if value['status'] not in STATUSES:
        raise ValueError('条目状态无效')
    value['sources'] = normalize_sources(store, value.get('sources', []))
    if not isinstance(value.get('related_ids', []), list):
        raise ValueError('related_ids 必须是列表')
    value['related_ids'] = [_identifier(x) for x in value.get('related_ids', [])]
    value['created_at'] = (old or {}).get('created_at') or value.get('created_at') or now()
    value['updated_at'] = now()
    if value.get('evidence_type') and value['evidence_type'] not in EVIDENCE_TYPES:
        raise ValueError('证据类别无效')
    if value.get('event_time'):
        try:
            datetime.fromisoformat(str(value['event_time']).replace('Z', '+00:00'))
        except ValueError:
            raise ValueError('事件时间必须为真实 ISO 日期/时间，未知请留空') from None
    return value


def _path_for(store, metadata):
    category = {'idea': 'ideas', 'ideas': 'ideas', 'inspiration': 'ideas', 'profile': 'profile', 'preference': 'profile', 'project': 'projects', 'projects': 'projects', 'decision': 'projects', 'state_change': 'projects', 'topic': 'topics', 'topics': 'topics'}.get(metadata['type'], 'knowledge')
    return safe_path(store.vault, category + '/' + metadata['id'].replace(':', '_') + '.md')


def _invalidate(store, source_ids, db):
    for source_id in source_ids:
        db.execute('UPDATE reviews SET reverse_reviewed=0 WHERE conversation_id=(SELECT conversation_id FROM messages WHERE id=?)', (source_id,))


def _index(store, metadata, path, sha, db):
    entry_id = metadata['id']
    db.execute('INSERT INTO entries(id,type,status,title,path,body_hash,created_at,updated_at,metadata_json) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET type=excluded.type,status=excluded.status,title=excluded.title,path=excluded.path,body_hash=excluded.body_hash,created_at=excluded.created_at,updated_at=excluded.updated_at,metadata_json=excluded.metadata_json', (entry_id, metadata['type'], metadata['status'], metadata['title'], path.relative_to(store.vault).as_posix(), sha, str(metadata['created_at']), str(metadata['updated_at']), json.dumps(metadata, ensure_ascii=False, default=str)))
    db.execute('DELETE FROM entry_sources WHERE entry_id=?', (entry_id,))
    for source in metadata['sources']:
        db.execute('INSERT INTO entry_sources(entry_id,message_id,quote) VALUES(?,?,?)', (entry_id, source['message_id'], source['quote']))


def save_entry(store, metadata, body, expected_hash=None, _db=None):
    if not isinstance(body, str) or len(body.encode('utf-8')) > 8 * 1024 * 1024:
        raise ValueError('正文必须是文本，且不超过 8 MiB')
    with WRITE_LOCK:
        old_row = _db.execute('SELECT * FROM entries WHERE id=?', (metadata.get('id', ''),)).fetchone() if _db is not None else store.one('SELECT * FROM entries WHERE id=?', (metadata.get('id', ''),))
        old = dict(old_row) if old_row else None
        meta = _metadata(store, metadata, old)
        path = safe_path(store.vault, old['path']) if old else _path_for(store, meta)
        if old:
            if not path.is_file() or expected_hash is None or file_hash(path) != expected_hash:
                raise ValueError('Markdown 外部修改或版本冲突：请重新载入并比较后保存')
        elif path.exists():
            raise ValueError('目标文件已存在，请先重新索引')
        text = '---\n' + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + '---\n\n' + body.rstrip() + '\n'
        with (nullcontext(_db) if _db is not None else store.connect()) as db:
            old_sources = [row[0] for row in db.execute('SELECT message_id FROM entry_sources WHERE entry_id=?', (meta['id'],))]
            if old:
                version_id = uid('version_')
                version_path = safe_path(store.vault, '.history/' + version_id + '.md')
                previous = path.read_bytes()
                atomic_write(version_path, previous)
                db.execute('INSERT INTO versions VALUES(?,?,?,?,?)', (version_id, meta['id'], version_path.relative_to(store.vault).as_posix(), now(), digest(previous)))
            atomic_write(path, text)
            _index(store, meta, path, digest(text), db)
            _invalidate(store, old_sources + [s['message_id'] for s in meta['sources']], db)
        if _db is not None:
            return {'id': meta['id'], 'title': meta['title'], 'status': meta['status'], 'path': path.relative_to(store.vault).as_posix(), 'hash': digest(text), 'body': body, 'metadata': meta}
        return get_entry(store, meta['id'])


def get_entry(store, entry_id):
    row = store.one('SELECT * FROM entries WHERE id=?', (entry_id,))
    if not row:
        raise ValueError('条目不存在')
    path = safe_path(store.vault, row['path'])
    if not path.is_file():
        raise ValueError('Markdown 文件缺失，请重新索引')
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError('Markdown 超出 8 MiB 安全上限')
    markdown = path.read_text(encoding='utf-8-sig')
    metadata, body = parse_markdown(markdown)
    row.update({'metadata': metadata, 'body': body, 'markdown': markdown, 'hash': file_hash(path), 'external_changed': file_hash(path) != row['body_hash']})
    row['sources'] = store.rows('SELECT es.*,m.conversation_id,m.role,m.created_at FROM entry_sources es JOIN messages m ON m.id=es.message_id WHERE es.entry_id=?', (entry_id,))
    return row


def list_entries(store, q='', type=None, status=None):
    rows = store.rows('SELECT * FROM entries ORDER BY updated_at DESC')
    result = []
    for row in rows:
        if type and row['type'] != type or status and row['status'] != status:
            continue
        if q:
            try:
                if q.casefold() not in (row['title'] + '\n' + get_entry(store, row['id'])['body']).casefold():
                    continue
            except (ValueError, OSError):
                continue
        result.append(row)
    return result


def entry_history(store, entry_id):
    return store.rows('SELECT * FROM versions WHERE entry_id=? ORDER BY created_at DESC', (entry_id,))


def restore_entry(store, entry_id, version_id, expected_hash):
    version = store.one('SELECT * FROM versions WHERE id=? AND entry_id=?', (version_id, entry_id))
    if not version:
        raise ValueError('历史版本不存在')
    path = safe_path(store.vault, version['path'])
    if file_hash(path) != version['sha']:
        raise ValueError('历史版本哈希不一致')
    meta, body = parse_markdown(path.read_text(encoding='utf-8'))
    return save_entry(store, meta, body, expected_hash)


def reindex(store):
    report = {'indexed': 0, 'removed': 0, 'errors': [], 'changed': []}
    seen = set()
    protected_paths = set()
    with WRITE_LOCK, store.connect() as db:
        for directory in ENTRY_DIRS:
            for path in sorted((store.vault / directory).rglob('*.md')):
                try:
                    safe_path(store.vault, path.relative_to(store.vault))
                    if path.stat().st_size > 8 * 1024 * 1024:
                        raise ValueError('文件超出 8 MiB 安全上限')
                    meta, body = parse_markdown(path.read_text(encoding='utf-8-sig'))
                    for key in ('id', 'type', 'status', 'created_at', 'updated_at', 'sources', 'related_ids'):
                        if key not in meta:
                            raise ValueError('缺少 frontmatter 字段：' + key)
                    _identifier(meta['id'])
                    if meta['id'] in seen:
                        raise ValueError('重复条目 id')
                    meta['sources'] = normalize_sources(store, meta['sources'])
                    sha = file_hash(path)
                    old = db.execute('SELECT * FROM entries WHERE id=?', (meta['id'],)).fetchone()
                    if old and old['path'] != path.relative_to(store.vault).as_posix() and safe_path(store.vault, old['path']).exists():
                        raise ValueError('另一个文件使用相同 id')
                    if not old or old['body_hash'] != sha:
                        report['changed'].append(meta['id'])
                        _invalidate(store, [s['message_id'] for s in meta['sources']], db)
                    _index(store, meta, path, sha, db)
                    seen.add(meta['id'])
                    report['indexed'] += 1
                except (OSError, ValueError, yaml.YAMLError, TypeError, KeyError) as error:
                    report['errors'].append({'path': path.relative_to(store.vault).as_posix(), 'error': str(error)})
                    protected_paths.add(path.relative_to(store.vault).as_posix())
        for row in db.execute('SELECT id,path FROM entries').fetchall():
            if row['id'] not in seen and row['path'] not in protected_paths:
                old_sources = [r[0] for r in db.execute('SELECT message_id FROM entry_sources WHERE entry_id=?', (row['id'],))]
                _invalidate(store, old_sources, db)
                db.execute('DELETE FROM entry_sources WHERE entry_id=?', (row['id'],))
                db.execute('DELETE FROM entries WHERE id=?', (row['id'],))
                report['removed'] += 1
    return report


def _topic_snapshot(db):
    return {'topics': [dict(r) for r in db.execute('SELECT * FROM topics ORDER BY id')], 'links': [dict(r) for r in db.execute('SELECT * FROM conversation_topics ORDER BY topic_id,conversation_id')]}


@contextmanager
def _topic_operation(store, operation):
    with WRITE_LOCK, store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        before = _topic_snapshot(db)
        yield db
        after = _topic_snapshot(db)
        if before != after:
            row = db.execute("SELECT value FROM settings WHERE key='topic_operations'").fetchone()
            history = json.loads(row['value']) if row else []
            history.append({'id': uid('topic_op_'), 'operation': operation, 'created_at': now(), 'before': before, 'after_hash': digest(json.dumps(after, sort_keys=True, ensure_ascii=False))})
            db.execute("INSERT OR REPLACE INTO settings VALUES('topic_operations',?)", (json.dumps(history[-50:], ensure_ascii=False),))


def undo_topic_operation(store):
    with WRITE_LOCK, store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT value FROM settings WHERE key='topic_operations'").fetchone()
        history = json.loads(row['value']) if row else []
        if not history:
            raise ValueError('没有可撤销的主题操作')
        operation = history[-1]
        current = digest(json.dumps(_topic_snapshot(db), sort_keys=True, ensure_ascii=False))
        if current != operation['after_hash']:
            raise ValueError('主题已被外部修改，无法静默覆盖；请先检查变化')
        db.execute('DELETE FROM conversation_topics')
        db.execute('DELETE FROM topics')
        for item in operation['before']['topics']:
            db.execute('INSERT INTO topics VALUES(?,?,?)', (item['id'], item['name'], item['aliases_json']))
        for item in operation['before']['links']:
            db.execute('INSERT INTO conversation_topics VALUES(?,?)', (item['conversation_id'], item['topic_id']))
        history.pop()
        db.execute("INSERT OR REPLACE INTO settings VALUES('topic_operations',?)", (json.dumps(history, ensure_ascii=False),))
    return {'ok': True, 'undone': operation['operation'], 'operation_id': operation['id']}


def create_topic(store, name, aliases=None):
    if not str(name).strip():
        raise ValueError('主题名不能为空')
    topic_id = uid('topic_')
    if not isinstance(aliases or [], list) or not all(isinstance(x, str) for x in (aliases or [])):
        raise ValueError('主题别名必须是字符串列表')
    with _topic_operation(store, 'create') as db:
        db.execute('INSERT INTO topics VALUES(?,?,?)', (topic_id, str(name).strip(), json.dumps(list(aliases or []), ensure_ascii=False)))
    return store.one('SELECT * FROM topics WHERE id=?', (topic_id,))


def assign_topic(store, topic_id, conversation_ids):
    if not store.one('SELECT id FROM topics WHERE id=?', (topic_id,)):
        raise ValueError('主题不存在')
    with _topic_operation(store, 'assign') as db:
        for conversation_id in conversation_ids:
            if not db.execute('SELECT id FROM conversations WHERE id=?', (conversation_id,)).fetchone():
                raise ValueError('会话不存在')
            db.execute('INSERT OR IGNORE INTO conversation_topics VALUES(?,?)', (conversation_id, topic_id))
    return topic_timeline(store, topic_id)


def merge_topics(store, source_id, target_id):
    if source_id == target_id:
        raise ValueError('不能合并到自身')
    source = store.one('SELECT * FROM topics WHERE id=?', (source_id,))
    target = store.one('SELECT * FROM topics WHERE id=?', (target_id,))
    if not source or not target:
        raise ValueError('主题不存在')
    aliases = sorted(set(json.loads(source['aliases_json']) + json.loads(target['aliases_json']) + [source['name']]))
    with _topic_operation(store, 'merge') as db:
        db.execute('INSERT OR IGNORE INTO conversation_topics SELECT conversation_id,? FROM conversation_topics WHERE topic_id=?', (target_id, source_id))
        db.execute('DELETE FROM conversation_topics WHERE topic_id=?', (source_id,))
        db.execute('DELETE FROM topics WHERE id=?', (source_id,))
        db.execute('UPDATE topics SET aliases_json=? WHERE id=?', (json.dumps(aliases, ensure_ascii=False), target_id))
    return topic_timeline(store, target_id)


def split_topic(store, topic_id, name, conversation_ids):
    if not str(name).strip() or not conversation_ids:
        raise ValueError('拆分需要主题名和至少一段会话')
    topic = {'id': uid('topic_'), 'name': str(name).strip()}
    with _topic_operation(store, 'split') as db:
        for cid in conversation_ids:
            if not db.execute('SELECT 1 FROM conversation_topics WHERE topic_id=? AND conversation_id=?', (topic_id, cid)).fetchone():
                raise ValueError('选定会话不属于原主题')
        db.execute('INSERT INTO topics VALUES(?,?,?)', (topic['id'], topic['name'], '[]'))
        for cid in conversation_ids:
            db.execute('INSERT INTO conversation_topics VALUES(?,?)', (cid, topic['id']))
            db.execute('DELETE FROM conversation_topics WHERE conversation_id=? AND topic_id=?', (cid, topic_id))
    return topic_timeline(store, topic['id'])


def save_relation(store, payload, confirmed=False, _db=None):
    item = dict(payload)
    if item.get('relation') not in RELATION_TYPES:
        raise ValueError('关系类型无效')
    for key in ('from_id', 'to_id'):
        endpoint = _db.execute('SELECT id FROM entries WHERE id=?', (item.get(key),)).fetchone() if _db is not None else store.one('SELECT id FROM entries WHERE id=?', (item.get(key),))
        if not endpoint:
            raise ValueError('关系端点必须是有效知识条目')
    sources = normalize_sources(store, item.get('sources', []))
    if not sources:
        raise ValueError('语义关系必须有原消息证据')
    relation_id = item.get('id') or uid('relation_')
    status = 'confirmed' if confirmed else 'pending'
    sql = 'INSERT INTO relations VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET from_id=excluded.from_id,to_id=excluded.to_id,relation=excluded.relation,status=excluded.status,source_json=excluded.source_json'
    args = (relation_id, item['from_id'], item['to_id'], item['relation'], status, json.dumps(sources, ensure_ascii=False))
    if _db is not None:
        _db.execute(sql, args)
        return dict(_db.execute('SELECT * FROM relations WHERE id=?', (relation_id,)).fetchone())
    store.execute(sql, args)
    return store.one('SELECT * FROM relations WHERE id=?', (relation_id,))


def topic_timeline(store, topic_id):
    topic = store.one('SELECT * FROM topics WHERE id=?', (topic_id,))
    if not topic:
        raise ValueError('主题不存在')
    conversations = store.rows('SELECT c.* FROM conversations c JOIN conversation_topics ct ON ct.conversation_id=c.id WHERE ct.topic_id=? ORDER BY c.created_at IS NULL,c.created_at,c.id', (topic_id,))
    entries = store.rows('SELECT DISTINCT e.* FROM entries e JOIN entry_sources es ON es.entry_id=e.id JOIN messages m ON m.id=es.message_id JOIN conversation_topics ct ON ct.conversation_id=m.conversation_id WHERE ct.topic_id=? ORDER BY e.created_at', (topic_id,))
    ids = {entry['id'] for entry in entries}
    relations = [r for r in store.rows('SELECT * FROM relations') if r['from_id'] in ids or r['to_id'] in ids]
    events = []
    for entry in entries:
        meta = json.loads(entry['metadata_json'])
        sources = store.rows('SELECT m.id,m.created_at,m.conversation_id,es.quote FROM entry_sources es JOIN messages m ON m.id=es.message_id WHERE es.entry_id=?', (entry['id'],))
        source_times = {s['created_at'] for s in sources if s['created_at']}
        event_time = meta.get('event_time') or (next(iter(source_times)) if len(source_times) == 1 else None)
        time_source = 'explicit_event_time' if meta.get('event_time') else ('original_message_time' if event_time else 'unknown')
        events.append({'entry': entry, 'event_type': meta.get('event_type', meta.get('evidence_type', '未分类')), 'event_time': event_time, 'time_source': time_source, 'time_label': str(event_time) if event_time else '时间未知（未用文档更新时间代替采纳时间）', 'sources': sources, 'status': entry['status']})
    events.sort(key=lambda item: (item['event_time'] is None, str(item['event_time'] or ''), item['entry']['id']))
    return {'topic': topic, 'conversations': conversations, 'entries': entries, 'events': events, 'relations': relations, 'note': '最近提及不代表采纳；暂停是执行状态。当前有效结论由明确决定、适用条件和实施证据人工确认。'}
