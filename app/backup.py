"""Consistent local evidence backups and an actual temporary restore drill."""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .knowledge import WRITE_LOCK
from .store import atomic_write, digest, file_hash, now, safe_path, uid


BACKUP_TABLES = (
    'messages', 'entries', 'entry_sources', 'reviews', 'review_items',
    'relations', 'batches', 'candidate_batches', 'candidate_item_reviews',
    'candidate_relation_withdrawals',
)


def _candidate_decision_audits(store, cid):
    """Only per-item decisions scoped by the writer to this item's source chat.

    General keep/cleanup decisions remain separate from evidence coverage.  Older
    batch-wide audit records do not have all three per-item identity fields.
    """
    audits = []
    for row in store.rows(
        'SELECT id,previous_json,next_json,created_at FROM review_history '
        'WHERE conversation_id=? ORDER BY created_at,id', (cid,)
    ):
        try:
            decision = json.loads(row['next_json'])
        except (json.JSONDecodeError, TypeError):
            continue
        if (isinstance(decision, dict) and decision.get('candidate_batch')
                and decision.get('kind') in {'candidate', 'message', 'relation'}
                and decision.get('item_id')):
            audits.append(row)
    return audits


def coverage_state(store, cid):
    review = store.one('SELECT semantic_reviewed,reverse_reviewed,exemption FROM reviews WHERE conversation_id=?', (cid,))
    state = {
        'messages': store.rows('SELECT id,content_hash,parse_status FROM messages WHERE conversation_id=? ORDER BY id', (cid,)),
        # The separate human keep/cleanup decision does not change evidence coverage.
        'review': review,
        'items': store.rows('SELECT r.* FROM review_items r JOIN messages m ON m.id=r.message_id WHERE m.conversation_id=? ORDER BY r.message_id', (cid,)),
        'issues': store.rows('SELECT i.* FROM issues i WHERE i.conversation_id=? OR (i.conversation_id IS NULL AND i.batch_id IN (SELECT batch_id FROM conversation_batches WHERE conversation_id=?)) ORDER BY i.id', (cid, cid)),
        'entries': store.rows('SELECT DISTINCT e.id,e.body_hash,e.status FROM entries e JOIN entry_sources es ON es.entry_id=e.id JOIN messages m ON m.id=es.message_id WHERE m.conversation_id=? ORDER BY e.id', (cid,)),
        'relations': store.rows('SELECT DISTINCT r.* FROM relations r WHERE r.from_id IN (SELECT es.entry_id FROM entry_sources es JOIN messages m ON m.id=es.message_id WHERE m.conversation_id=?) OR r.to_id IN (SELECT es.entry_id FROM entry_sources es JOIN messages m ON m.id=es.message_id WHERE m.conversation_id=?) ORDER BY r.id', (cid, cid)),
    }
    candidate_decisions = _candidate_decision_audits(store, cid)
    if candidate_decisions:
        # Do not add an empty key: existing manifests of unaffected conversations
        # must retain their original coverage fingerprint.
        state['candidate_decisions'] = candidate_decisions
    return digest(json.dumps(state, sort_keys=True, ensure_ascii=False))


def _root_path(store, path):
    path = Path(path)
    if path.is_absolute():
        return safe_path(store.root, path.relative_to(store.root))
    return safe_path(store.root, path)


def create_backup(store):
    backup_id = uid('backup_')
    directory = safe_path(store.root, 'backups/' + backup_id)
    directory.mkdir(parents=True)
    manifest = {'schema_version': 1, 'id': backup_id, 'created_at': now(), 'files': {}, 'coverage_state': {}}
    try:
        with WRITE_LOCK, store.connect() as guard:
            guard.execute('BEGIN IMMEDIATE')
            for source in sorted(store.vault.rglob('*')):
                if not source.is_file():
                    continue
                safe_path(store.root, source.relative_to(store.root))
                relative = source.relative_to(store.root).as_posix()
                target = safe_path(directory, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                before = file_hash(source)
                shutil.copy2(source, target)
                copied_hash = file_hash(target)
                if copied_hash != before or file_hash(source) != before:
                    raise ValueError('备份期间文件发生变化，请重试：' + relative)
                manifest['files'][relative] = {'sha256': before, 'size': source.stat().st_size}
            db_target = safe_path(directory, 'data/app.sqlite3')
            db_target.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(store.db_path)) as source_db, closing(sqlite3.connect(db_target)) as destination:
                source_db.backup(destination)
                destination.commit()
            manifest['files']['data/app.sqlite3'] = {'sha256': file_hash(db_target), 'size': db_target.stat().st_size}
            for row in store.rows('SELECT id FROM conversations'):
                manifest['coverage_state'][row['id']] = coverage_state(store, row['id'])
            for table in BACKUP_TABLES:
                manifest.setdefault('row_counts', {})[table] = store.one('SELECT COUNT(*) AS n FROM ' + table)['n']
        atomic_write(directory / 'manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        store.execute('INSERT INTO backups VALUES(?,?,?,?,?)', (backup_id, directory.relative_to(store.root).as_posix(), json.dumps(manifest, ensure_ascii=False), None, manifest['created_at']))
        verified = verify_backup(store, backup_id)
        return {'id': backup_id, 'path': str(directory), 'manifest': manifest, **verified}
    except BaseException:
        # Keep partial evidence for diagnosis, never claim it is verified.
        if not (directory / 'FAILED.txt').exists():
            atomic_write(directory / 'FAILED.txt', '备份未完成或未验证；不可用于清理门槛。\n')
        raise


def _load(store, backup_id):
    row = store.one('SELECT * FROM backups WHERE id=?', (backup_id,))
    if not row:
        raise ValueError('备份不存在')
    directory = _root_path(store, row['path'])
    manifest_path = safe_path(directory, 'manifest.json')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest != json.loads(row['manifest_json']) or manifest.get('id') != backup_id:
        raise ValueError('备份清单被修改')
    return row, directory, manifest


def _validate_files(directory, manifest):
    for relative, item in manifest['files'].items():
        path = safe_path(directory, relative)
        if not path.is_file() or path.stat().st_size != item['size'] or file_hash(path) != item['sha256']:
            raise ValueError('备份文件缺失或哈希不一致：' + relative)


def _validate_db(directory, manifest):
    path = safe_path(directory, 'data/app.sqlite3')
    with closing(sqlite3.connect(path)) as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('恢复数据库完整性检查失败')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('恢复数据库引用关系检查失败')
        for table, count in manifest.get('row_counts', {}).items():
            if table not in BACKUP_TABLES:
                raise ValueError('备份表清单异常')
            if db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] != count:
                raise ValueError('恢复后记录数不一致：' + table)
    return True


def verify_backup(store, backup_id):
    row, directory, manifest = _load(store, backup_id)
    _validate_files(directory, manifest)
    _validate_db(directory, manifest)
    # A real second directory is restored, a derived file is removed, and restored again.
    with tempfile.TemporaryDirectory(prefix='restore-drill-', dir=store.root / 'backups') as temporary:
        target = Path(temporary)
        for relative in manifest['files']:
            destination = safe_path(target, relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(safe_path(directory, relative), destination)
        _validate_files(target, manifest)
        derived = next((p for p in manifest['files'] if p.startswith('vault/') and not p.startswith('vault/sources/') and p.endswith('.md')), 'data/app.sqlite3')
        removed = safe_path(target, derived)
        removed.unlink()
        if removed.exists():
            raise ValueError('恢复演练删除步骤失败')
        shutil.copy2(safe_path(directory, derived), removed)
        _validate_files(target, manifest)
        _validate_db(target, manifest)
    verified_at = now()
    store.execute('UPDATE backups SET verified_at=? WHERE id=?', (verified_at, backup_id))
    return {'id': backup_id, 'ok': True, 'verified_at': verified_at, 'restore_drill': True, 'file_count': len(manifest['files']), 'reason': '文件哈希、SQLite 引用、实际恢复及删除后重建演练通过'}


def restore_backup(store, backup_id, target):
    row, directory, manifest = _load(store, backup_id)
    _validate_files(directory, manifest)
    target = Path(target).resolve()
    if target == store.root or target.is_relative_to(store.vault) or store.root.is_relative_to(target):
        raise ValueError('必须恢复到独立空目录，不能覆盖现有工作台')
    if target.exists() and any(target.iterdir()):
        raise ValueError('恢复目录必须为空')
    target.mkdir(parents=True, exist_ok=True)
    for relative in manifest['files']:
        destination = safe_path(target, relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(safe_path(directory, relative), destination)
    _validate_files(target, manifest)
    _validate_db(target, manifest)
    return {'ok': True, 'path': str(target), 'file_count': len(manifest['files']), 'note': '数据已恢复；以此目录作为 --home 启动同版本应用。原工作台未被覆盖。'}


def backup_coverage(store, cid, cache=None):
    cache = cache if cache is not None else {}
    backups = store.rows('SELECT * FROM backups WHERE verified_at IS NOT NULL ORDER BY created_at DESC')
    if not backups:
        return {'ok': False, 'reason': '还没有一份确认能恢复的本地备份。'}
    current_state = coverage_state(store, cid)
    for row in backups:
        try:
            key = ('backup', row['id'])
            if key not in cache:
                unused, directory, manifest = _load(store, row['id'])
                _validate_files(directory, manifest)
                _validate_db(directory, manifest)
                cache[key] = (directory, manifest)
            directory, manifest = cache[key]
            if manifest.get('coverage_state', {}).get(cid) != current_state:
                continue
            paths = []
            batches = store.rows('SELECT b.* FROM batches b JOIN conversation_batches cb ON cb.batch_id=b.id WHERE cb.conversation_id=?', (cid,))
            if not batches:
                raise ValueError('会话没有不可变来源批次')
            for batch in batches:
                source = _root_path(store, batch['source_path'])
                if source.is_dir():
                    snapshot_path = safe_path(source, 'snapshot.json')
                    snapshot = json.loads(snapshot_path.read_text(encoding='utf-8'))
                    expected_snapshot = digest(json.dumps({'scope': snapshot['inventory'], 'excluded': snapshot['excluded']}, ensure_ascii=False, sort_keys=True))
                    if expected_snapshot != batch['source_sha'] or snapshot.get('source_sha') != batch['source_sha']:
                        raise ValueError('文档目录快照清单哈希不一致')
                    relative = snapshot_path.relative_to(store.root).as_posix()
                    paths.append((relative, file_hash(snapshot_path)))
                    for item in snapshot['inventory']:
                        document = safe_path(source / 'documents', item['path'])
                        paths.append((document.relative_to(store.root).as_posix(), item['sha256']))
                    continue
                if not source.is_file():
                    raise ValueError('来源原件缺失')
                relative = source.relative_to(store.root).as_posix()
                paths.append((relative, batch['source_sha']))
            for entry in store.rows('SELECT DISTINCT e.path,e.body_hash FROM entries e JOIN entry_sources es ON es.entry_id=e.id JOIN messages m ON m.id=es.message_id WHERE m.conversation_id=?', (cid,)):
                paths.append(('vault/' + entry['path'], entry['body_hash']))
            for relative, expected in paths:
                path = safe_path(store.root, relative)
                pkey = ('file', relative)
                if pkey not in cache:
                    cache[pkey] = file_hash(path)
                if cache[pkey] != expected or manifest['files'].get(relative, {}).get('sha256') != expected:
                    raise ValueError('原件或 Markdown 已改变，需重新核验并备份')
            return {'ok': True, 'id': row['id'], 'verified_at': row['verified_at'], 'reason': '备份包含现在的原文、笔记和处理记录，可以恢复。'}
        except (ValueError, OSError, KeyError, json.JSONDecodeError, sqlite3.Error) as error:
            cache[('backup_error', row['id'])] = str(error)
    return {'ok': False, 'reason': '旧备份可能过期或有文件没通过检查。请保存一份新备份，试着恢复。'}
