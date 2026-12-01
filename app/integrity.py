"""File/reference verification, deliberately separate from semantic coverage."""
import json
from .store import atomic_write, digest, file_hash, now, safe_path
from .knowledge import get_entry, normalize_sources


def check_integrity(store):
    report = {'checked_at': now(), 'report_type': 'data_integrity', 'program_integrity_ok': True,
              'sources': [], 'errors': [], 'entry_count': 0, 'message_count': 0,
              'note': '文件和引用核验不代表语义覆盖；未解析与人工处置状态单独列出。'}
    with store.read_scope():
        for batch in store.rows('SELECT * FROM batches'):
            item = {'batch_id': batch['id'], 'family': batch['family'], 'expected_sha256': batch['source_sha'], 'ok': True, 'files_verified': 0}
            try:
                source = safe_path(store.root, batch['source_path'])
                if source.is_file():
                    if file_hash(source) != batch['source_sha']:
                        raise ValueError('原件哈希与导入时不一致')
                    item['files_verified'] = 1
                else:
                    snapshot = json.loads(safe_path(source, 'snapshot.json').read_text(encoding='utf-8'))
                    calculated = digest(json.dumps({'scope': snapshot['inventory'], 'excluded': snapshot['excluded']}, ensure_ascii=False, sort_keys=True))
                    if calculated != batch['source_sha'] or snapshot['source_sha'] != batch['source_sha']:
                        raise ValueError('目录来源清单哈希不一致')
                    for entry in snapshot['inventory']:
                        path = safe_path(source / 'documents', entry['path'])
                        if path.stat().st_size != entry['size'] or file_hash(path) != entry['sha256']:
                            raise ValueError('目录来源文件缺失或哈希不一致：' + entry['path'])
                        item['files_verified'] += 1
                previous = json.loads(batch['report_json'])
                item['parsing_counts'] = previous.get('counts', {})
                item['unprocessed_scope_count'] = len(previous.get('unprocessed_scope', []))
                item['unimported_conversations'] = len(previous.get('unprocessed_conversation_ids', []))
            except (OSError, ValueError, KeyError) as error:
                item.update(ok=False, error=str(error))
                report['errors'].append({'batch_id': batch['id'], 'error': str(error)})
            report['sources'].append(item)
        for message in store.rows('SELECT id,content_hash,raw_json FROM messages'):
            if not store.one('SELECT 1 FROM message_sources WHERE message_id=? AND content_hash=? AND raw_hash=?',
                             (message['id'], message['content_hash'], digest(message['raw_json'] or ''))):
                report['errors'].append({'message_id': message['id'], 'error': '当前消息缺少精确批次/原节点来源关联'})
            report['message_count'] += 1
        for row in store.rows('SELECT id FROM entries'):
            try:
                entry = get_entry(store, row['id'])
                if entry['external_changed']:
                    raise ValueError('Markdown 外部修改尚未重新索引')
                normalize_sources(store, entry['metadata'].get('sources', []))
                report['entry_count'] += 1
            except (ValueError, OSError) as error:
                report['errors'].append({'entry_id': row['id'], 'error': str(error)})
        report['unresolved_parsing_or_scope_issues'] = store.one('SELECT COUNT(*) n FROM issues WHERE resolved=0')['n']
    with store.connect() as db:
        report['sqlite_integrity'] = db.execute('PRAGMA integrity_check').fetchone()[0]
        report['foreign_key_errors'] = [list(r) for r in db.execute('PRAGMA foreign_key_check')]
    report['program_integrity_ok'] = not report['errors'] and report['sqlite_integrity'] == 'ok' and not report['foreign_key_errors']
    atomic_write(store.root / '.local' / 'integrity_report.json', json.dumps(report, ensure_ascii=False, indent=2))
    return report
