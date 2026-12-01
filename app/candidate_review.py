"""Human decisions on immutable proposal items, with one transaction per selection."""
from __future__ import annotations

import json

from . import knowledge
from .store import atomic_write, digest, file_hash, now, safe_path, uid

KINDS = ('candidate', 'message', 'relation')


def _source_id(source):
    return source if isinstance(source, str) else source['message_id']


def _payload(store, batch_id, db=None):
    row = (db.execute('SELECT * FROM candidate_batches WHERE id=?', (batch_id,)).fetchone()
           if db is not None else store.one('SELECT * FROM candidate_batches WHERE id=?', (batch_id,)))
    if not row:
        raise ValueError('候选批次不存在')
    batch = dict(row)
    payload = json.loads(batch['payload_json'])
    if digest(json.dumps(payload, ensure_ascii=False, sort_keys=True)) != batch['digest']:
        raise ValueError('候选批次校验失败')
    return batch, payload


def _catalog(payload):
    return {'candidate': {c['id']: c for c in payload['candidates']},
            'message': {m['message_id']: m for m in payload.get('message_reviews', [])},
            'relation': {r['id']: r for r in payload['relations']}}


def _aggregate(items, empty_status='pending'):
    all_statuses = [item['status'] for group in items.values() for item in group.values()]
    statuses = [status for status in all_statuses if status != 'withdrawn']
    if not statuses:
        return 'withdrawn' if all_statuses else empty_status
    if all(s == 'pending' for s in statuses):
        return 'pending'
    if 'pending' in statuses:
        return 'partial'
    if len(set(statuses)) == 1:
        return statuses[0]
    return 'completed'


def _linked_references(payload, relations):
    """Find links implied by these relations, including pending updates to existing IDs."""
    remap = {draft['id']: draft.get('target_entry_id') or draft['id'] for draft in payload['candidates']}
    pairs = {frozenset(remap.get(row[key], row[key]) for key in ('from_id', 'to_id')) for row in relations}
    result = {}
    for draft in payload['candidates']:
        target = remap[draft['id']]
        affected = [ref for ref in draft['related_ids'] if frozenset((target, remap.get(ref, ref))) in pairs]
        if affected:
            result[draft['id']] = affected
    return result


def _state(store, batch, payload, db=None):
    rows = ([dict(r) for r in db.execute('SELECT * FROM candidate_item_reviews WHERE batch_id=?', (batch['id'],))]
            if db is not None else store.rows('SELECT * FROM candidate_item_reviews WHERE batch_id=?', (batch['id'],)))
    withdrawal_sql = 'SELECT relation_id,reason,withdrawn_at FROM candidate_relation_withdrawals WHERE batch_id=?'
    withdrawals = (db.execute(withdrawal_sql, (batch['id'],)).fetchall() if db is not None
                   else store.rows(withdrawal_sql, (batch['id'],)))
    # Old terminal batches predate item decisions. Reading never migrates or rewrites them.
    legacy = batch['status'] if not rows and batch['status'] in {'approved', 'rejected'} else 'pending'
    items = {kind: {item_id: {'status': legacy, 'reason': '', 'reviewed_at': None, 'result': {}}
                    for item_id in group} for kind, group in _catalog(payload).items()}
    for row in rows:
        if row['kind'] in items and row['item_id'] in items[row['kind']]:
            items[row['kind']][row['item_id']] = {
                'status': row['status'], 'reason': row['reason'], 'reviewed_at': row['reviewed_at'],
                'result': json.loads(row['result_json'])}
    relations = {relation['id']: relation for relation in payload['relations']}
    withdrawn_relations = []
    for withdrawal in withdrawals:
        relation_id = withdrawal['relation_id']
        item = items['relation'].get(relation_id)
        if item and item['status'] == 'pending':
            item.update(status='withdrawn', reason=withdrawal['reason'], withdrawn_at=withdrawal['withdrawn_at'])
            withdrawn_relations.append(relations[relation_id])
    if withdrawn_relations:
        for draft_id, references in _linked_references(payload, withdrawn_relations).items():
            items['candidate'][draft_id]['withdrawn_related_ids'] = references
    counts = {kind: {'total': len(group), **{status: sum(i['status'] == status for i in group.values())
                                           for status in ('pending', 'approved', 'rejected')}}
              for kind, group in items.items()}
    counts['relation']['withdrawn'] = len(withdrawn_relations)
    return {'id': batch['id'], 'status': _aggregate(items, batch['status']), 'items': items, 'counts': counts,
            'total_count': sum(c['total'] for c in counts.values()),
            'remaining_count': sum(c['pending'] for c in counts.values())}


def _verified_entry(store, entry_id, db=None):
    """Read the actual canonical file, not only a stale SQLite destination."""
    row = (db.execute('SELECT * FROM entries WHERE id=?', (entry_id,)).fetchone() if db is not None
           else store.one('SELECT * FROM entries WHERE id=?', (entry_id,)))
    if not row:
        return None
    try:
        path = safe_path(store.vault, row['path'])
        if not path.is_file() or file_hash(path) != row['body_hash']:
            return None
        metadata, _ = knowledge.parse_markdown(path.read_text(encoding='utf-8-sig'))
        if metadata.get('id') != entry_id or metadata.get('status') in {'draft', 'uncertain'}:
            return None
        sources = knowledge.normalize_sources(store, metadata.get('sources', []))
        return {'metadata': metadata, 'sources': sources}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def unresolved_related_ids(store, metadata, cache=None):
    """A deferred reference resolves when its draft is approved and its file verifies."""
    cache = cache if cache is not None else {}
    pending = metadata.get('pending_related_ids', [])
    if not pending:
        return []
    batch_id = metadata.get('candidate_batch')
    key = ('related_batch', batch_id)
    if key not in cache:
        try:
            batch, payload = _payload(store, batch_id)
            candidates = _catalog(payload)['candidate']
            state = _state(store, batch, payload)
            cache[key] = (candidates, state)
        except (OSError, ValueError, KeyError, TypeError):
            cache[key] = ({}, None)
    candidates, state = cache[key]
    aliases = {c.get('target_entry_id') or c['id']: c['id'] for c in candidates.values()}
    unresolved = []
    for reference in pending:
        candidate_id = reference if reference in candidates else aliases.get(reference)
        target = ((candidates[candidate_id].get('target_entry_id') or candidate_id)
                  if candidate_id else reference)
        approved = bool(candidate_id and state and state['items']['candidate'][candidate_id]['status'] == 'approved')
        vkey = ('verified_related', target)
        if vkey not in cache:
            cache[vkey] = bool(_verified_entry(store, target))
        if not approved or not cache[vkey]:
            unresolved.append(reference)
    return unresolved


def batch_review_state(store, batch_id):
    batch, payload = _payload(store, batch_id)
    state = _state(store, batch, payload)
    cache = {}
    for candidate in payload['candidates']:
        item = state['items']['candidate'][candidate['id']]
        if item['status'] == 'approved':
            target = candidate.get('target_entry_id') or candidate['id']
            verified = _verified_entry(store, target)
            item['result']['unresolved_related_ids'] = (
                unresolved_related_ids(store, verified['metadata'], cache) if verified
                else list(item['result'].get('unresolved_related_ids', [])))
    return state


def withdraw_relation(store, batch_id, relation_id, reason):
    """Withdraw a pending producer proposal without making a human review decision."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('撤回关系需要说明依据')
    reason = reason.strip()
    with knowledge.WRITE_LOCK, store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        batch, payload = _payload(store, batch_id, db)
        state = _state(store, batch, payload, db)
        item = state['items']['relation'].get(relation_id)
        if item is None:
            raise ValueError('待审关系不存在：' + relation_id)
        if item['status'] == 'withdrawn' and item['reason'] == reason:
            return state
        if item['status'] != 'pending':
            raise ValueError('关系已有决定或撤回记录：' + relation_id)
        relation = next(row for row in payload['relations'] if row['id'] == relation_id)
        affected = _linked_references(payload, [relation])
        if any(state['items']['candidate'][draft_id]['status'] == 'approved' for draft_id in affected):
            raise ValueError('关联引用已写入获批档案，请先由作者核对并编辑该档案')
        if db.execute('SELECT id FROM relations WHERE id=?', (relation_id,)).fetchone():
            raise ValueError('关系已存在于档案，请先由作者核对')
        db.execute('INSERT INTO candidate_relation_withdrawals VALUES(?,?,?,?)',
                   (batch_id, relation_id, reason, now()))
        state = _state(store, batch, payload, db)
        db.execute('UPDATE candidate_batches SET status=? WHERE id=?', (state['status'], batch_id))
    return state


def _selected_sources(store, package, selected, db):
    packaged = {m['id']: m for c in package['conversations'] for m in c['messages']}
    mids = {_source_id(s) for kind in ('candidate', 'relation') for item in selected[kind]
            for s in item.get('sources', [])}
    mids.update(item['message_id'] for item in selected['message'])
    for mid in mids:
        current = db.execute('SELECT content_hash FROM messages WHERE id=?', (mid,)).fetchone()
        if mid not in packaged or not current or current['content_hash'] != packaged[mid]['content_hash']:
            raise ValueError('所选候选的分析包来源已更新，请重新导出并审阅：' + mid)
    for kind in ('candidate', 'relation'):
        for item in selected[kind]:
            sources = knowledge.normalize_sources(store, item['sources'])
            if not sources or any(s['message_id'] not in packaged for s in sources):
                raise ValueError('所选候选必须引用分析包中的有效来源')
            if kind == 'candidate' and any(not s['quote'] for s in sources):
                raise ValueError('候选必须保留非空精确摘录')


def _review_message(store, db, batch_id, item):
    message = dict(db.execute('SELECT * FROM messages WHERE id=?', (item['message_id'],)).fetchone())
    if item['disposition'] == 'archived':
        destinations = db.execute('SELECT e.id FROM entries e JOIN entry_sources es ON es.entry_id=e.id WHERE es.message_id=?', (message['id'],)).fetchall()
        verified = False
        for row in destinations:
            entry = _verified_entry(store, row['id'], db)
            if entry and any(s['message_id'] == message['id'] and s['content_hash'] == message['content_hash'] for s in entry['sources']):
                verified = True
                break
        if not verified:
            raise ValueError('批准逐消息归档时没有有效的当前条目和来源；请先批准对应草稿：' + message['id'])
    previous = db.execute('SELECT * FROM review_items WHERE message_id=?', (message['id'],)).fetchone()
    proposed = {'message_id': message['id'], 'disposition': item['disposition'], 'rationale': item['rationale'],
                'reviewed_at': now(), 'snapshot_hash': message['content_hash']}
    db.execute('INSERT INTO review_items VALUES(?,?,?,?,?) ON CONFLICT(message_id) DO UPDATE SET disposition=excluded.disposition,rationale=excluded.rationale,reviewed_at=excluded.reviewed_at,snapshot_hash=excluded.snapshot_hash',
               tuple(proposed[k] for k in ('message_id', 'disposition', 'rationale', 'reviewed_at', 'snapshot_hash')))
    return proposed, dict(previous) if previous else {}


def _remember_failed_write(store, path, metadata, body, previous_files, written_hashes):
    """save_entry may fail indexing after its atomic file write has completed."""
    try:
        current = path.read_bytes()
        if current == previous_files[path]:
            return
        actual, actual_body = knowledge.parse_markdown(current.decode('utf-8-sig'))
        expected = dict(metadata)
        expected['sources'] = knowledge.normalize_sources(store, expected.get('sources', []))
        for key in ('created_at', 'updated_at'):
            actual.pop(key, None)
            expected.pop(key, None)
        # Recognize exactly our candidate metadata/body. An external editor's
        # different text is retained; the outer rollback also checks this hash.
        if actual == expected and actual_body.rstrip() == body.rstrip():
            written_hashes[path] = digest(current)
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        pass


def review_selected(store, batch_id, action, candidate_ids=None, message_ids=None, relation_ids=None, reason=''):
    from . import review
    if action not in ('approve', 'reject'):
        raise ValueError('审核操作必须为 approve 或 reject')
    if not isinstance(reason, str):
        raise ValueError('审核理由必须为文本')
    reason = reason.strip()
    if action == 'reject' and not reason:
        raise ValueError('拒绝候选需要记录人工判断依据')
    requested = {kind: [] if ids is None else ids
                 for kind, ids in zip(KINDS, (candidate_ids, message_ids, relation_ids))}
    for kind, ids in requested.items():
        if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids) or len(ids) != len(set(ids)):
            raise ValueError('审核 id 必须为不重复的字符串列表：' + kind)
    if not any(requested.values()):
        raise ValueError('至少选择一项待审内容')
    results, relation_results, message_results, unresolved = [], [], [], []
    message_previous = {}
    previous_files, written_hashes = {}, {}
    with knowledge.WRITE_LOCK:
        try:
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                batch, payload = _payload(store, batch_id, db)
                state = _state(store, batch, payload, db)
                catalog = _catalog(payload)
                selected = {}
                for kind, ids in requested.items():
                    for item_id in ids:
                        if item_id not in catalog[kind]:
                            raise ValueError('所选候选不存在：' + item_id)
                        status = state['items'][kind][item_id]['status']
                        if status == 'withdrawn':
                            raise ValueError('所选关系已撤回：' + item_id)
                        if status != 'pending':
                            raise ValueError('所选候选已审核，不能重复处理：' + item_id)
                    selected[kind] = [catalog[kind][item_id] for item_id in ids]
                # Integrity of the immutable package is global; current source and human
                # snapshots are checked only for selected items, not previous decisions.
                package = review._load_package(store, payload['package_id'], check_current_sources=False)
                remap = {c['id']: c.get('target_entry_id') or c['id'] for c in payload['candidates']}
                chosen_targets = {remap[c['id']] for c in selected['candidate']}
                if action == 'approve':
                    if payload['conflicts'] or any(c['conflicts'] for c in selected['candidate']):
                        raise ValueError('所选候选仍有冲突；请解决后导入新批次')
                    _selected_sources(store, package, selected, db)
                    review._assert_message_review_baselines(store, {'message_reviews': selected['message']}, package, db)
                    for c in selected['candidate']:
                        target = remap[c['id']]
                        old = db.execute('SELECT * FROM entries WHERE id=?', (target,)).fetchone()
                        if old:
                            if not c.get('target_entry_id') or not c.get('expected_hash'):
                                raise ValueError('条目已存在，不能覆盖新的人工内容：' + target)
                            path = safe_path(store.vault, old['path'])
                            if not path.is_file() or file_hash(path) != c['expected_hash']:
                                raise ValueError('Markdown 外部修改或版本冲突：' + target)
                        else:
                            if c.get('target_entry_id'):
                                raise ValueError('候选更新目标不存在：' + target)
                            path = knowledge._path_for(store, {'id': target, 'type': c['type']})
                            if path.exists():
                                raise ValueError('新条目路径已存在，请先重新索引后再批准')
                        previous_files[path] = path.read_bytes() if path.exists() else None
                    # Hard dependencies never approve additional entries implicitly.
                    for relation in selected['relation']:
                        if db.execute('SELECT id FROM relations WHERE id=?', (relation['id'],)).fetchone():
                            raise ValueError('候选关系已存在，不能覆盖：' + relation['id'])
                        for endpoint in (relation['from_id'], relation['to_id']):
                            target = remap.get(endpoint, endpoint)
                            pending_draft = (endpoint in catalog['candidate']
                                             and state['items']['candidate'][endpoint]['status'] != 'approved')
                            if target not in chosen_targets and (pending_draft or not _verified_entry(store, target, db)):
                                raise ValueError('关系端点尚未批准或当前文件无效，请先处理对应草稿：' + endpoint)
                    for c in selected['candidate']:
                        meta = {k: c[k] for k in ('type', 'title', 'evidence_type', 'sources', 'conflicts', 'unresolved_questions')}
                        meta['unresolved_questions'] = list(dict.fromkeys(c['unresolved_questions'] + payload['unresolved_questions']))
                        for key in ('event_time', 'event_type'):
                            if key in c:
                                meta[key] = c[key]
                        available, pending = [], []
                        withdrawn = set(state['items']['candidate'][c['id']].get('withdrawn_related_ids', []))
                        for reference in c['related_ids']:
                            if reference in withdrawn:
                                continue
                            target = remap.get(reference, reference)
                            if target in chosen_targets or _verified_entry(store, target, db):
                                available.append(target)
                            else:
                                pending.append(reference)
                        meta.update(id=remap[c['id']], status='confirmed', candidate_batch=batch_id,
                                    candidate_id=c['id'], related_ids=list(dict.fromkeys(available)))
                        if pending:
                            meta['pending_related_ids'] = list(dict.fromkeys(pending))
                            unresolved.append({'candidate_id': c['id'], 'related_ids': meta['pending_related_ids']})
                        old = db.execute('SELECT path FROM entries WHERE id=?', (meta['id'],)).fetchone()
                        path = safe_path(store.vault, old['path']) if old else knowledge._path_for(store, meta)
                        try:
                            result = knowledge.save_entry(store, meta, c['body'], c.get('expected_hash'), _db=db)
                        except BaseException:
                            _remember_failed_write(store, path, meta, c['body'], previous_files, written_hashes)
                            raise
                        results.append(result)
                        written_hashes[safe_path(store.vault, result['path'])] = result['hash']
                    for relation in selected['relation']:
                        proposed = dict(relation)
                        proposed.update(from_id=remap.get(relation['from_id'], relation['from_id']),
                                        to_id=remap.get(relation['to_id'], relation['to_id']))
                        relation_results.append(knowledge.save_relation(store, proposed, confirmed=True, _db=db))
                    for item in selected['message']:
                        proposed, previous = _review_message(store, db, batch_id, item)
                        message_results.append(proposed)
                        message_previous[item['message_id']] = previous
                final_status, reviewed_at = ('approved' if action == 'approve' else 'rejected'), now()
                unresolved_map = {r['candidate_id']: r['related_ids'] for r in unresolved}
                message_map = {m['message_id']: m for m in message_results}
                result_maps = {'candidate': {c['id']: {'entry_id': remap[c['id']], 'unresolved_related_ids': unresolved_map.get(c['id'], [])} for c in selected['candidate']},
                               'message': {m['message_id']: {'disposition': m['disposition'], 'message_review': message_map.get(m['message_id'])} for m in selected['message']},
                               'relation': {r['id']: {'from_id': remap.get(r['from_id'], r['from_id']), 'to_id': remap.get(r['to_id'], r['to_id'])} for r in selected['relation']}}
                for kind, group in selected.items():
                    for item in group:
                        item_id = item['message_id'] if kind == 'message' else item['id']
                        result = result_maps[kind][item_id] if action == 'approve' else {}
                        db.execute('INSERT INTO candidate_item_reviews(batch_id,kind,item_id,status,reason,reviewed_at,result_json) VALUES(?,?,?,?,?,?,?)',
                                   (batch_id, kind, item_id, final_status, reason, reviewed_at, json.dumps(result, ensure_ascii=False)))
                        mids = [item['message_id']] if kind == 'message' else [_source_id(s) for s in item.get('sources', [])]
                        cids = {row['conversation_id'] for mid in mids for row in db.execute('SELECT conversation_id FROM messages WHERE id=?', (mid,))}
                        audit = {'candidate_batch': batch_id, 'kind': kind, 'item_id': item_id, 'status': final_status, 'reason': reason, 'result': result}
                        previous = {'status': 'pending'}
                        if kind == 'message' and action == 'approve':
                            previous['message_review'] = message_previous[item_id]
                        for cid in cids:
                            db.execute('UPDATE reviews SET reverse_reviewed=0 WHERE conversation_id=?', (cid,))
                            db.execute('INSERT INTO review_history VALUES(?,?,?,?,?)', (uid('audit_'), cid, json.dumps(previous, ensure_ascii=False), json.dumps(audit, ensure_ascii=False), reviewed_at))
                current = _state(store, batch, payload, db)
                db.execute('UPDATE candidate_batches SET status=? WHERE id=?', (current['status'], batch_id))
        except BaseException:
            # Do not erase a concurrent external editor's content while reverting ours.
            for path, expected in written_hashes.items():
                if path.exists() and file_hash(path) == expected:
                    previous = previous_files[path]
                    if previous is None:
                        path.unlink()
                    else:
                        atomic_write(path, previous)
            raise
    return {'id': batch_id, 'status': current['status'], 'entries': results,
            'message_review_count': len(message_results), 'relation_count': len(relation_results),
            'processed_count': sum(len(ids) for ids in requested.values()),
            'unresolved_references': unresolved, 'review_state': batch_review_state(store, batch_id)}


def review_remaining(store, batch_id, action, reason=''):
    state = batch_review_state(store, batch_id)
    if not state['remaining_count']:
        if state['total_count'] or state['status'] != 'pending':
            raise ValueError('批次不存在或已处理，不能重复审核')
        # An empty proposal still has an immutable package scope and may contain
        # a top-level question. Preserve the legacy explicit batch decision.
        if action == 'reject' and not str(reason or '').strip():
            raise ValueError('拒绝候选需要记录人工判断依据')
        from . import review
        status = 'approved' if action == 'approve' else 'rejected'
        with knowledge.WRITE_LOCK, store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            batch, payload = _payload(store, batch_id, db)
            if batch['status'] != 'pending':
                raise ValueError('批次已处理，不能重复审核')
            package = review._load_package(store, payload['package_id'], check_current_sources=False)
            db.execute('UPDATE candidate_batches SET status=? WHERE id=?', (status, batch_id))
            for conversation in package['conversations']:
                db.execute('UPDATE reviews SET reverse_reviewed=0 WHERE conversation_id=?', (conversation['id'],))
                db.execute('INSERT INTO review_history VALUES(?,?,?,?,?)',
                           (uid('audit_'), conversation['id'], json.dumps({'candidate_batch': batch_id, 'status': 'pending'}),
                            json.dumps({'candidate_batch': batch_id, 'status': status, 'reason': str(reason or '')}, ensure_ascii=False), now()))
        return {'id': batch_id, 'status': status, 'entries': [], 'message_review_count': 0,
                'relation_count': 0, 'processed_count': 0, 'unresolved_references': [],
                'review_state': batch_review_state(store, batch_id)}
    pending = {kind: [item_id for item_id, item in group.items() if item['status'] == 'pending']
               for kind, group in state['items'].items()}
    return review_selected(store, batch_id, action, pending['candidate'], pending['message'], pending['relation'], reason)
