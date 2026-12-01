"""Evidence-led human review. This module never claims to understand semantics."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from datetime import datetime

from . import backup, importer, knowledge
from .store import atomic_write, digest, file_hash, now, safe_path, uid

DECISIONS = {'undecided', 'keep', 'cleanup_approved', 'defer'}
RISK_WORDS = ('但是', '后来改', '不再采用', '否决', '暂停', '决定', '仅当', '除非', '反例', '灵感', '待定', '担忧', '旧观念', '过时')


def _entry_verified(store, entry, message, cache):
    key = ('entry', entry['id'])
    if key not in cache:
        try:
            full = knowledge.get_entry(store, entry['id'])
            sources = knowledge.normalize_sources(store, full['metadata'].get('sources', []))
            cache[key] = (full['hash'] == entry['body_hash'] and not full['external_changed'] and full['metadata'].get('id') == entry['id'] and full['metadata'].get('status') not in {'draft', 'uncertain'}, sources)
        except (OSError, ValueError, KeyError):
            cache[key] = (False, [])
    valid, sources = cache[key]
    return valid and any(s['message_id'] == message['id'] and s.get('content_hash') == message['content_hash'] for s in sources)


def _message_report(store, message, cache):
    message = dict(message)
    item = store.one('SELECT * FROM review_items WHERE message_id=?', (message['id'],))
    entries = store.rows('SELECT e.* FROM entries e JOIN entry_sources es ON es.entry_id=e.id WHERE es.message_id=?', (message['id'],))
    for entry in entries:
        entry['verified'] = _entry_verified(store, entry, message, cache)
    current = bool(item and item['snapshot_hash'] == message['content_hash'])
    covered = current and (item['disposition'] == 'no_archive' or (item['disposition'] == 'archived' and any(e['verified'] for e in entries)))
    message.update({'review': item, 'coverage': item, 'entries': entries, 'covered': bool(covered), 'review_current': current, 'risk_markers': [word for word in RISK_WORDS if word in message['body']], 'attachments': store.rows('SELECT * FROM attachments WHERE message_id=?', (message['id'],))})
    message.update(importer.message_presentation(message))
    return message


def _auxiliary_index(store, cache):
    if 'auxiliary_messages' not in cache:
        cache['auxiliary_messages'] = importer.auxiliary_messages(store)
    return cache['auxiliary_messages']


def _auxiliary_issue(issue, auxiliary):
    presentation = auxiliary.get(issue.get('message_id'))
    return bool(presentation and (
        (issue['kind'] == 'message_empty_node' and presentation['auxiliary_kind'] == 'empty_structure')
        or (issue['kind'] == 'message_empty' and presentation['auxiliary_kind'] == 'empty_thoughts')))


def _approved_questions_remain_unresolved(store, payload, cache):
    """An approved question follows its current authoritative entries, not an old draft."""
    if not payload.get('candidates'):
        # A question without an archive destination still needs explicit human disposal.
        return True
    for candidate in payload['candidates']:
        entry_id = candidate.get('target_entry_id') or candidate['id']
        key = ('question_entry', entry_id)
        if key not in cache:
            try:
                entry = knowledge.get_entry(store, entry_id)
                metadata = entry['metadata']
                sources = knowledge.normalize_sources(store, metadata.get('sources', []))
                valid = (not entry['external_changed'] and entry['hash'] == entry['body_hash']
                         and metadata.get('id') == entry_id
                         and metadata.get('status') not in {'draft', 'uncertain'})
                cache[key] = (valid, metadata, {source['message_id'] for source in sources})
            except (OSError, ValueError, KeyError):
                cache[key] = (False, {}, set())
        valid, metadata, current_sources = cache[key]
        required_sources = {source['message_id'] for source in candidate['sources']}
        if (not valid or not required_sources.issubset(current_sources)
                or metadata.get('conflicts') or metadata.get('unresolved_questions')):
            return True
    return False


def conversation_report(store, conversation_id, _cache=None, _light=False):
    cache = _cache if _cache is not None else {}
    conversation = store.one('SELECT * FROM conversations WHERE id=?', (conversation_id,))
    if not conversation:
        raise ValueError('会话不存在')
    messages = [_message_report(store, row, cache) for row in store.rows('SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at IS NULL,created_at,rowid', (conversation_id,))]
    reviewable = [m for m in messages if m['reviewable']]
    auxiliary = {m['id']: m for m in messages if not m['reviewable']}
    human = store.one('SELECT * FROM reviews WHERE conversation_id=?', (conversation_id,)) or {'conversation_id': conversation_id, 'semantic_reviewed': 0, 'reverse_reviewed': 0, 'decision': 'undecided', 'reason': '', 'exemption': ''}
    issues = store.rows('SELECT DISTINCT i.* FROM issues i WHERE i.conversation_id=? OR (i.conversation_id IS NULL AND i.batch_id IN (SELECT batch_id FROM conversation_batches WHERE conversation_id=?)) ORDER BY i.id', (conversation_id, conversation_id))
    inventory_issues = issues
    auxiliary_issues = [issue for issue in issues if _auxiliary_issue(issue, auxiliary)]
    issues = [issue for issue in issues if not _auxiliary_issue(issue, auxiliary)]
    unresolved = [issue for issue in issues if not issue['resolved']]
    attachments = store.rows('SELECT a.* FROM attachments a JOIN messages m ON m.id=a.message_id WHERE m.conversation_id=?', (conversation_id,))
    bad_attachments = [a for a in attachments if a['status'] not in {'ok', 'readable', 'resolved', 'available', 'preserved'}]
    # An explicit per-message human disposal plus resolved issue is required for unreadable media.
    bad_attachments = [a for a in bad_attachments if not any(i['resolved'] and i['message_id'] == a['message_id'] and i['note'] for i in issues)]
    uncovered = [m for m in reviewable if not m['covered']]
    entries = {e['id']: e for m in messages for e in m['entries']}
    relations = [r for r in store.rows('SELECT * FROM relations') if r['from_id'] in entries or r['to_id'] in entries]
    conflict_relations = [r for r in relations if r['status'] != 'confirmed' or r['relation'] == 'contradicts']
    if 'pending_candidate_scopes' not in cache:
        from .candidate_review import batch_review_state
        scopes = []
        for batch in store.rows("SELECT id,payload_json,status FROM candidate_batches WHERE status IN ('pending','partial','approved','completed')"):
            payload = json.loads(batch['payload_json'])
            state = batch_review_state(store, batch['id'])
            auxiliary_ids = _auxiliary_index(store, cache)
            actionable_pending = (any(item['status'] == 'pending' for kind in ('candidate', 'relation') for item in state['items'][kind].values())
                                  or any(item['status'] == 'pending' and mid not in auxiliary_ids for mid, item in state['items']['message'].items()))
            if not actionable_pending and (state['total_count'] or state['status'] != 'pending'):
                approved = {**payload, 'candidates': [c for c in payload['candidates'] if state['items']['candidate'][c['id']]['status'] == 'approved']}
                if not payload.get('unresolved_questions') or not _approved_questions_remain_unresolved(store, approved, cache):
                    continue
            message_ids = {s['message_id'] for c in payload.get('candidates', []) for s in c.get('sources', []) if isinstance(s, dict)}
            message_ids.update(item['message_id'] for item in payload.get('message_reviews', []))
            conversation_ids = set()
            try:
                # Scope remains known even if a newer import invalidated the analysis.
                # Approval and coverage endpoints still require current sources.
                package = _load_package(store, payload['package_id'], check_current_sources=False)
                conversation_ids = {c['id'] for c in package['conversations']}
            except (ValueError, OSError, KeyError):
                pass
            scopes.append({'id': batch['id'], 'message_ids': message_ids, 'conversation_ids': conversation_ids, 'status': batch['status']})
        cache['pending_candidate_scopes'] = scopes
    mids = {m['id'] for m in messages}
    pending_candidates = [b['id'] for b in cache['pending_candidate_scopes'] if conversation_id in b['conversation_ids'] or mids.intersection(b['message_ids'])]
    unresolved_entries = []
    from .candidate_review import unresolved_related_ids
    for e in entries.values():
        meta = json.loads(e['metadata_json'])
        if meta.get('conflicts') or meta.get('unresolved_questions') or unresolved_related_ids(store, meta, cache):
            unresolved_entries.append(e['id'])
    reasons, risks = [], []
    if unresolved:
        risks.append(f'{len(unresolved)} 项原文或导入问题还没处理。')
    if bad_attachments:
        risks.append(f'{len(bad_attachments)} 个附件还没检查或说明怎么处理。')
    if uncovered:
        risks.append(f'{len(uncovered)} 条消息还没处理好。请选「不用另存」或检查对应笔记。')
    if not human['semantic_reviewed']:
        risks.append('还没确认看过哪些内容值得留下。')
    if not human['reverse_reviewed']:
        risks.append('还没回看原文和附件，确认有没有漏掉的内容。')
    if (conflict_relations or unresolved_entries) and not human.get('exemption'):
        risks.append('还有说法不一致、关系没确认，或笔记里有问题没解决。')
    if pending_candidates and not human.get('exemption'):
        risks.append('「待你确认」里还有相关建议没处理，或建议里有问题没解决。')
    backup_state = backup.backup_coverage(store, conversation_id, cache) if human['semantic_reviewed'] and human['reverse_reviewed'] and not uncovered else {'ok': False, 'reason': '先检查完消息和附件，再检查备份。'}
    if not backup_state['ok']:
        risks.append(backup_state['reason'])
    if not human['semantic_reviewed']:
        recommendation = '尚未检查'
        reasons.append('还没确认看过哪些内容值得留下。')
    elif unresolved or bad_attachments or ((conflict_relations or unresolved_entries or pending_candidates) and not human.get('exemption')):
        recommendation = '待人工确认'
        reasons.append('先处理下面的问题，再决定是否清理。')
    elif uncovered:
        recommendation = '建议保留'
        reasons.append('还有消息没整理好，建议先保留整段聊天。')
    elif not human['reverse_reviewed'] or not backup_state['ok'] or not reviewable:
        recommendation = '待人工确认'
        reasons.append('原文、附件或备份还没检查完。')
    else:
        recommendation = '可清理候选'
        reasons.append('检查已完成，原文和笔记可以从备份恢复。')
        risks.append('原文里仍可能有漏看的内容。是否到原平台删除这段聊天，由你决定。')
    topics = store.rows('SELECT t.* FROM topics t JOIN conversation_topics ct ON ct.topic_id=t.id WHERE ct.conversation_id=?', (conversation_id,))
    base = {'conversation': conversation, 'recommendation': recommendation, 'suggestion': recommendation, 'human_review': human, 'reasons': reasons, 'risks': risks, 'uncovered_count': len(uncovered), 'message_count': len(reviewable), 'raw_message_count': len(messages), 'auxiliary_count': len(auxiliary), 'topics': topics, 'backup': backup_state, 'pending_candidate_batches': pending_candidates}
    if _light:
        return base
    duplicates = []
    if conversation['fingerprint']:
        for row in store.rows('SELECT id,title FROM conversations WHERE fingerprint=? AND id<>?', (conversation['fingerprint'], conversation_id)):
            duplicates.append({**row, 'evidence': '会话规范内容哈希完全相同；两份原始来源仍独立保留；未自动通过语义审阅'})
    base.update({'messages': messages, 'uncovered': uncovered, 'issues': issues, 'inventory_issues': inventory_issues, 'auxiliary_issues': auxiliary_issues, 'attachments': attachments, 'entries': list(entries.values()), 'relations': relations, 'duplicates': duplicates, 'batches': store.rows('SELECT b.* FROM batches b JOIN conversation_batches cb ON cb.batch_id=b.id WHERE cb.conversation_id=?', (conversation_id,)), 'history': store.rows('SELECT * FROM review_history WHERE conversation_id=? ORDER BY created_at DESC', (conversation_id,)), 'data_integrity': {'message_count': len(messages), 'attachment_count': len(attachments), 'unresolved_issues': len(unresolved), 'auxiliary_issue_count': len(auxiliary_issues), 'backup': backup_state, 'note': '导入与文件完整不代表语义覆盖完整'}, 'semantic_coverage': {'total': len(reviewable), 'covered': len(reviewable) - len(uncovered), 'uncovered': len(uncovered), 'excluded_auxiliary': len(auxiliary), 'semantic_reviewed': bool(human['semantic_reviewed']), 'reverse_reviewed': bool(human['reverse_reviewed']), 'note': '这是人工处理状态核对，程序不理解每条信息的价值'}})
    return base


def list_reports(store):
    cache = {}
    auxiliary = _auxiliary_index(store, cache)
    auxiliary_counts = {}
    for presentation in auxiliary.values():
        cid = presentation['conversation_id']
        auxiliary_counts[cid] = auxiliary_counts.get(cid, 0) + 1
    conversations = store.rows('SELECT c.*,COUNT(m.id) AS message_count FROM conversations c LEFT JOIN messages m ON m.conversation_id=c.id GROUP BY c.id ORDER BY c.created_at DESC,c.id')
    humans = {r['conversation_id']: r for r in store.rows('SELECT * FROM reviews')}
    topics = {}
    for row in store.rows('SELECT ct.conversation_id,t.* FROM topics t JOIN conversation_topics ct ON ct.topic_id=t.id'):
        cid = row.pop('conversation_id')
        topics.setdefault(cid, []).append(row)
    covered_counts = {}
    for row in store.rows("SELECT m.id,m.conversation_id FROM review_items r JOIN messages m ON m.id=r.message_id WHERE r.disposition='no_archive' AND r.snapshot_hash=m.content_hash"):
        if row['id'] not in auxiliary:
            cid = row['conversation_id']
            covered_counts[cid] = covered_counts.get(cid, 0) + 1
    archived_messages = {m['id']: m for m in store.rows("SELECT m.id,m.conversation_id,m.body,m.content_hash FROM messages m JOIN review_items r ON r.message_id=m.id WHERE r.disposition='archived' AND r.snapshot_hash=m.content_hash")}
    archived_covered = set()
    for row in store.rows("SELECT es.message_id,e.* FROM entry_sources es JOIN entries e ON e.id=es.entry_id JOIN review_items r ON r.message_id=es.message_id JOIN messages m ON m.id=r.message_id WHERE r.disposition='archived' AND r.snapshot_hash=m.content_hash"):
        mid = row.pop('message_id')
        if mid not in auxiliary and mid not in archived_covered and _entry_verified(store, row, archived_messages[mid], cache):
            archived_covered.add(mid)
            cid = archived_messages[mid]['conversation_id']
            covered_counts[cid] = covered_counts.get(cid, 0) + 1
    issue_counts = {}
    for issue in store.rows('SELECT conversation_id,message_id,kind FROM issues WHERE resolved=0 AND conversation_id IS NOT NULL'):
        if not _auxiliary_issue(issue, auxiliary):
            cid = issue['conversation_id']
            issue_counts[cid] = issue_counts.get(cid, 0) + 1
    for row in store.rows('SELECT cb.conversation_id,COUNT(DISTINCT i.id) n FROM conversation_batches cb JOIN issues i ON i.batch_id=cb.batch_id WHERE i.conversation_id IS NULL AND i.resolved=0 GROUP BY cb.conversation_id'):
        issue_counts[row['conversation_id']] = issue_counts.get(row['conversation_id'], 0) + row['n']
    reports = []
    for conversation in conversations:
        cid = conversation['id']
        human = humans.get(cid) or {'conversation_id': cid, 'semantic_reviewed': 0, 'reverse_reviewed': 0, 'decision': 'undecided', 'reason': '', 'exemption': ''}
        if human['semantic_reviewed']:
            reports.append(conversation_report(store, cid, cache, True))
            continue
        # A missing semantic review already conclusively rules out candidacy.
        # Do not scan all raw text/attachments or hash a 670MB export for that state.
        raw_count = conversation.pop('message_count')
        auxiliary_count = auxiliary_counts.get(cid, 0)
        count = raw_count - auxiliary_count
        risks = ['还没确认看过哪些内容值得留下。', '还没回看原文和附件，确认有没有漏掉的内容。']
        if issue_counts.get(cid):
            risks.append(f'{issue_counts[cid]} 项原文或导入问题还没处理。')
        uncovered = max(0, count - covered_counts.get(cid, 0))
        if uncovered:
            risks.append(f'{uncovered} 条消息还没处理好。请选「不用另存」或检查对应笔记。')
        reports.append({'conversation': conversation, 'recommendation': '尚未检查', 'suggestion': '尚未检查', 'human_review': human, 'reasons': ['还没确认看过哪些内容值得留下。'], 'risks': risks, 'uncovered_count': uncovered, 'message_count': count, 'raw_message_count': raw_count, 'auxiliary_count': auxiliary_count, 'topics': topics.get(cid, []), 'backup': {'ok': False, 'reason': '先检查完消息和附件，再检查备份。'}, 'pending_candidate_batches': [], 'detail_check': '打开聊天查看具体问题。'})
    return reports


def set_message_review(store, message_id, disposition, rationale):
    if disposition not in {'archived', 'no_archive', 'pending'}:
        raise ValueError('消息覆盖判断无效')
    if not isinstance(rationale, str) or (disposition != 'pending' and not rationale.strip()):
        raise ValueError('请说明此消息归档或无需归档的依据')
    message = store.one('SELECT * FROM messages WHERE id=?', (message_id,))
    if not message:
        raise ValueError('来源消息不存在')
    if disposition == 'archived' and not any(e['verified'] for e in _message_report(store, message, {})['entries']):
        raise ValueError('缺少已核验的 Markdown 归档和当前来源关联')
    with store.connect() as db:
        old = db.execute('SELECT * FROM review_items WHERE message_id=?', (message_id,)).fetchone()
        db.execute('INSERT INTO review_items VALUES(?,?,?,?,?) ON CONFLICT(message_id) DO UPDATE SET disposition=excluded.disposition,rationale=excluded.rationale,reviewed_at=excluded.reviewed_at,snapshot_hash=excluded.snapshot_hash', (message_id, disposition, rationale.strip(), now(), message['content_hash']))
        db.execute('UPDATE reviews SET reverse_reviewed=0 WHERE conversation_id=?', (message['conversation_id'],))
        db.execute('INSERT INTO review_history VALUES(?,?,?,?,?)', (uid('audit_'), message['conversation_id'], json.dumps(dict(old) if old else {}, ensure_ascii=False), json.dumps({'message_id': message_id, 'disposition': disposition, 'rationale': rationale}, ensure_ascii=False), now()))
    return store.one('SELECT * FROM review_items WHERE message_id=?', (message_id,))


def set_message_note(store, message_id, note):
    """Edit an explanation without reaffirming a disposition or its source snapshot."""
    if not isinstance(note, str):
        raise ValueError('处理备注必须为文本')
    note = note.strip()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        message = db.execute('SELECT conversation_id,content_hash FROM messages WHERE id=?', (message_id,)).fetchone()
        if not message:
            raise ValueError('来源消息不存在')
        old = db.execute('SELECT * FROM review_items WHERE message_id=?', (message_id,)).fetchone()
        previous = dict(old) if old else {}
        if old and old['disposition'] in {'archived', 'no_archive'} and not note:
            raise ValueError('已处理消息仍需保留归档或无需归档的依据')
        if (old and old['rationale'] == note) or (not old and not note):
            return previous or None
        if old:
            db.execute('UPDATE review_items SET rationale=? WHERE message_id=?', (note, message_id))
        else:
            db.execute('INSERT INTO review_items VALUES(?,?,?,?,?)',
                       (message_id, 'pending', note, now(), message['content_hash']))
        updated = dict(db.execute('SELECT * FROM review_items WHERE message_id=?', (message_id,)).fetchone())
        audit = {**updated, 'action': 'message_note'}
        db.execute('INSERT INTO review_history VALUES(?,?,?,?,?)',
                   (uid('audit_'), message['conversation_id'], json.dumps(previous, ensure_ascii=False),
                    json.dumps(audit, ensure_ascii=False), now()))
    return updated


def set_review(store, conversation_id, semantic_reviewed=None, reverse_reviewed=None, decision=None, reason=None, exemption=None):
    if not store.one('SELECT id FROM conversations WHERE id=?', (conversation_id,)):
        raise ValueError('会话不存在')
    if decision is not None and decision not in DECISIONS:
        raise ValueError('人工决定无效')
    old = store.one('SELECT * FROM reviews WHERE conversation_id=?', (conversation_id,)) or {'conversation_id': conversation_id, 'semantic_reviewed': 0, 'reverse_reviewed': 0, 'decision': 'undecided', 'reason': '', 'reviewed_at': None, 'exemption': ''}
    next_review = dict(old)
    for key, value in [('semantic_reviewed', semantic_reviewed), ('reverse_reviewed', reverse_reviewed), ('decision', decision)]:
        if value is not None:
            next_review[key] = int(bool(value)) if key.endswith('reviewed') else value
    if any(value is not None and not isinstance(value, str) for value in (reason, exemption)):
        raise ValueError('审核备注和风险说明必须为文本')
    if (semantic_reviewed is True or reverse_reviewed is True) and not (reason or '').strip():
        raise ValueError('勾选人工语义/遗漏核验时必须填写审核依据')
    if reason is not None:
        next_review['reason'] = reason.strip()
    if exemption is not None:
        next_review['exemption'] = exemption.strip()
    next_review['reviewed_at'] = now()
    if not next_review['semantic_reviewed']:
        next_review['reverse_reviewed'] = 0
    if next_review['reverse_reviewed']:
        messages = [_message_report(store, m, {}) for m in store.rows('SELECT * FROM messages WHERE conversation_id=?', (conversation_id,))]
        messages = [m for m in messages if m['reviewable']]
        if not messages or any(not m['covered'] for m in messages):
            raise ValueError('反向遗漏检查不能通过：仍有未覆盖或已变化的原消息，请逐条处理')
    if decision == 'cleanup_approved' and old['decision'] != 'cleanup_approved':
        # Human approval cannot bypass a missing source, backup or review gate.
        if conversation_report(store, conversation_id)['recommendation'] != '可清理候选':
            raise ValueError('尚未满足清理候选门槛；先保存双向审阅、创建并验证备份，再确认清理')
    with store.connect() as db:
        db.execute('INSERT INTO reviews VALUES(?,?,?,?,?,?,?) ON CONFLICT(conversation_id) DO UPDATE SET semantic_reviewed=excluded.semantic_reviewed,reverse_reviewed=excluded.reverse_reviewed,decision=excluded.decision,reason=excluded.reason,reviewed_at=excluded.reviewed_at,exemption=excluded.exemption', tuple(next_review[k] for k in ('conversation_id', 'semantic_reviewed', 'reverse_reviewed', 'decision', 'reason', 'reviewed_at', 'exemption')))
        db.execute('INSERT INTO review_history VALUES(?,?,?,?,?)', (uid('audit_'), conversation_id, json.dumps(old, ensure_ascii=False), json.dumps(next_review, ensure_ascii=False), now()))
    return next_review


def resolve_issue(store, issue_id, note):
    if not isinstance(note, str) or not note.strip():
        raise ValueError('请记录人工处置方式和仍有的风险')
    issue = store.one('SELECT * FROM issues WHERE id=?', (issue_id,))
    if not issue:
        raise ValueError('异常不存在')
    with store.connect() as db:
        db.execute('UPDATE issues SET resolved=1,note=? WHERE id=?', (note.strip(), issue_id))
        if issue['conversation_id']:
            db.execute('UPDATE reviews SET reverse_reviewed=0 WHERE conversation_id=?', (issue['conversation_id'],))
        elif issue['batch_id']:
            db.execute('UPDATE reviews SET reverse_reviewed=0 WHERE conversation_id IN (SELECT conversation_id FROM conversation_batches WHERE batch_id=?)', (issue['batch_id'],))
    return store.one('SELECT * FROM issues WHERE id=?', (issue_id,))


def export_cleanup_csv(store):
    output = io.StringIO(newline='')
    columns = ['original_conversation_id', 'conversation_id', 'title', 'created_at', 'recommendation', 'human_decision', 'human_reason', 'evidence', 'archive_locations', 'remaining_risks']
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    cache = {}
    for row in store.rows('SELECT id FROM conversations ORDER BY created_at,id'):
        report = conversation_report(store, row['id'], cache)
        conversation = report['conversation']
        def cell(value):
            value = str(value or '')
            return "'" + value if value[:1] in {'=', '+', '-', '@', '\t', '\r'} else value
        item = {'original_conversation_id': conversation['original_id'], 'conversation_id': row['id'], 'title': conversation['title'], 'created_at': conversation['created_at'], 'recommendation': report['recommendation'], 'human_decision': report['human_review']['decision'], 'human_reason': report['human_review']['reason'], 'evidence': json.dumps({'messages': [m['id'] for m in report['messages']], 'issues': [i['id'] for i in report['issues']], 'backup': report['backup'], 'reasons': report['reasons']}, ensure_ascii=False), 'archive_locations': '; '.join(e['path'] for e in report['entries']), 'remaining_risks': '; '.join(report['risks'])}
        writer.writerow({k: cell(v) for k, v in item.items()})
    return '\ufeff' + output.getvalue()


def export_analysis_package(store, conversation_ids, questions=''):
    if not isinstance(conversation_ids, list) or not conversation_ids or len(conversation_ids) > 100:
        raise ValueError('每批请选择 1–100 段会话，避免一次塞入全部历史')
    package_id = uid('analysis_')
    payload = {'schema_version': 1, 'package_id': package_id, 'created_at': now(), 'questions': questions, 'conversations': [], 'entries': [], 'relations': [], 'source_chronology': '用户说明：ChatGPT全局聊天最新，历史Codex其次，Gemini与旧备忘录更早。实际消息时间优先；最近提及不等于采纳；旧观念需证据标记历史或失效。', 'instructions': '只生成待审候选，引用精确 message_id 和原文 quote；程序/AI结果不能替代用户确认。'}
    entry_ids = set()
    for cid in dict.fromkeys(conversation_ids):
        report = conversation_report(store, cid)
        conversation = {**report['conversation'], 'messages': []}
        for message in report['messages']:
            conversation['messages'].append({k: message[k] for k in ('id', 'original_id', 'role', 'body', 'created_at', 'updated_at', 'parent_id', 'branch_json', 'parse_status', 'content_hash', 'coverage', 'attachments', 'risk_markers', 'reviewable', 'auxiliary_kind')})
        conversation['issues'] = report['inventory_issues']
        conversation['topics'] = report['topics']
        conversation['batches'] = [{k: b[k] for k in ('id', 'source_sha', 'family', 'precedence', 'source_name')} for b in report['batches']]
        payload['conversations'].append(conversation)
        for entry in report['entries']:
            if entry['id'] not in entry_ids:
                full = knowledge.get_entry(store, entry['id'])
                payload['entries'].append({'id': entry['id'], 'metadata': full['metadata'], 'body': full['body'], 'hash': full['hash']})
                entry_ids.add(entry['id'])
    payload['relations'] = [r for r in store.rows('SELECT * FROM relations') if r['from_id'] in entry_ids or r['to_id'] in entry_ids]
    payload['package_hash'] = digest(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    path = safe_path(store.vault, 'inbox/' + package_id + '.json')
    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2))
    return {'package_id': package_id, 'path': str(path), 'payload': payload}


def _load_package(store, package_id, *, check_current_sources=True):
    knowledge._identifier(package_id)
    path = safe_path(store.vault, 'inbox/' + package_id + '.json')
    package = json.loads(path.read_text(encoding='utf-8'))
    expected = package.pop('package_hash', None)
    if expected != digest(json.dumps(package, ensure_ascii=False, sort_keys=True)):
        raise ValueError('分析包已被修改，请重新导出')
    package['package_hash'] = expected
    if check_current_sources:
        for c in package['conversations']:
            for m in c['messages']:
                current = store.one('SELECT content_hash FROM messages WHERE id=?', (m['id'],))
                if not current or current['content_hash'] != m['content_hash']:
                    raise ValueError('分析包来源已更新，请重新导出并审阅')
    return package


def _assert_message_review_baselines(store, payload, package, db=None):
    """Old model output cannot replace a newer human judgement without a new package."""
    messages = {message['id']: message for conversation in package['conversations'] for message in conversation['messages']}
    fields = ('disposition', 'rationale', 'reviewed_at', 'snapshot_hash')
    for proposal in payload.get('message_reviews', []):
        message_id = proposal['message_id']
        baseline = messages[message_id].get('coverage')
        if db is None:
            current = store.one('SELECT * FROM review_items WHERE message_id=?', (message_id,))
        else:
            row = db.execute('SELECT * FROM review_items WHERE message_id=?', (message_id,)).fetchone()
            current = dict(row) if row else None
        old = {key: baseline.get(key) for key in fields} if baseline is not None else None
        new = {key: current.get(key) for key in fields} if current is not None else None
        if old != new:
            raise ValueError('人工覆盖判断存在版本冲突，请重新导出分析包并审阅：' + message_id)


def _validate_candidates(store, payload):
    # Validate against the shipped local schema; never fetch a remote $schema.
    from jsonschema import Draft202012Validator
    schema_path = Path(__file__).resolve().parents[1] / 'docs' / 'candidate.schema.json'
    schema = json.loads(schema_path.read_text(encoding='utf-8-sig'))
    errors = sorted(Draft202012Validator(schema).iter_errors(payload), key=lambda e: str(list(e.path)))
    if errors:
        error = errors[0]
        raise ValueError('候选 schema 校验失败：' + '.'.join(str(x) for x in error.path) + ' ' + error.message)
    if not isinstance(payload, dict):
        raise ValueError('候选结果必须是 JSON 对象')
    required = {'schema_version', 'batch_id', 'package_id', 'candidates', 'relations', 'conflicts', 'unresolved_questions'}
    if not required.issubset(payload) or set(payload) - required - {'message_reviews'} or payload.get('schema_version') != 1:
        raise ValueError('候选 schema 版本、字段或必填字段不正确')
    knowledge._identifier(payload['batch_id'])
    package = _load_package(store, payload['package_id'])
    if len(json.dumps(payload, ensure_ascii=False)) > 20 * 1024 * 1024:
        raise ValueError('候选批次不能超过 20 MiB')
    for key in ('candidates', 'relations', 'conflicts', 'unresolved_questions'):
        if not isinstance(payload[key], list):
            raise ValueError(key + ' 必须是列表')
    package_bodies = {m['id']: m['body'] for c in package['conversations'] for m in c['messages']}
    ids = set()
    target_ids = set()
    candidate_required = {'id', 'type', 'title', 'status', 'evidence_type', 'body', 'sources', 'related_ids', 'conflicts', 'unresolved_questions'}
    candidate_optional = {'target_entry_id', 'expected_hash', 'event_time', 'event_type'}
    for c in payload['candidates']:
        if not isinstance(c, dict) or not candidate_required.issubset(c) or set(c) - candidate_required - candidate_optional:
            raise ValueError('候选条目字段不符合 schema')
        knowledge._identifier(c['id'])
        if c['id'] in ids:
            raise ValueError('重复候选 id')
        ids.add(c['id'])
        if c['status'] != 'pending' or c['evidence_type'] not in knowledge.EVIDENCE_TYPES or c['type'] not in {'knowledge', 'idea', 'profile', 'project', 'topic'}:
            raise ValueError('AI 只能提交有证据类别的待审候选')
        if not isinstance(c['body'], str) or not isinstance(c['title'], str) or not c['title'].strip():
            raise ValueError('候选标题或正文无效')
        if c.get('event_time'):
            try:
                datetime.fromisoformat(c['event_time'].replace('Z', '+00:00'))
            except ValueError:
                raise ValueError('候选事件时间必须是 ISO 日期/时间；未知使用 null') from None
        for key in ('related_ids', 'conflicts', 'unresolved_questions'):
            if not isinstance(c[key], list) or not all(isinstance(x, str) for x in c[key]):
                raise ValueError(key + ' 必须为字符串列表')
        sources = knowledge.normalize_sources(store, c['sources'])
        if not sources or any(not s['quote'] or s['message_id'] not in package_bodies for s in sources):
            raise ValueError('候选必须引用此分析包中的精确消息和非空原文摘录')
        existing_id = c.get('target_entry_id') or c['id']
        if existing_id in target_ids:
            raise ValueError('同一批次不能多次写入相同目标条目，请先合并草稿再提交')
        target_ids.add(existing_id)
        current = store.one('SELECT * FROM entries WHERE id=?', (existing_id,))
        if current:
            if not c.get('target_entry_id') or not c.get('expected_hash') or knowledge.get_entry(store, existing_id)['hash'] != c['expected_hash']:
                raise ValueError('更新现有条目必须声明 target_entry_id 和当前 expected_hash')
        elif c.get('target_entry_id'):
            raise ValueError('候选更新目标不存在')
    existing_ids = {e['id'] for e in store.rows('SELECT id FROM entries')}
    for c in payload['candidates']:
        if any(related_id not in ids | existing_ids | target_ids for related_id in c['related_ids']):
            raise ValueError('related_ids 必须指向当前条目或本批候选，不能产生悬空引用')
    relation_ids = set()
    required_relation = {'id', 'from_id', 'to_id', 'relation', 'sources', 'status'}
    allowed_relation = required_relation | {'rationale'}
    for relation in payload['relations']:
        if (not isinstance(relation, dict) or not required_relation <= set(relation) <= allowed_relation
                or relation['status'] != 'pending' or relation['relation'] not in knowledge.RELATION_TYPES):
            raise ValueError('候选关系字段或类型无效')
        knowledge._identifier(relation['id'])
        if relation['id'] in relation_ids or store.one('SELECT id FROM relations WHERE id=?', (relation['id'],)):
            raise ValueError('候选关系 id 重复或已存在，不能静默覆盖已审核关系')
        relation_ids.add(relation['id'])
        if relation['from_id'] not in ids | existing_ids or relation['to_id'] not in ids | existing_ids:
            raise ValueError('候选关系端点不存在')
        sources = knowledge.normalize_sources(store, relation['sources'])
        if not sources or any(s['message_id'] not in package_bodies for s in sources):
            raise ValueError('关系来源必须位于分析包')
        retained_quotes = {s['message_id']: s['quote'] for s in sources}
        for source in relation['sources']:
            if isinstance(source, str):
                continue
            mid, quote = source['message_id'], source['quote']
            if quote not in package_bodies[mid]:
                raise ValueError('关系摘录与分析包中的原消息不一致：' + mid)
            if retained_quotes[mid] != quote:
                raise ValueError('同一关系的同一消息只能保留一段摘录：' + mid)
    reviewed_messages = set()
    proposed_archives = {source['message_id'] for candidate in payload['candidates'] for source in candidate['sources']}
    for item in payload.get('message_reviews', []):
        mid = item['message_id']
        if mid not in package_bodies or mid in reviewed_messages:
            raise ValueError('逐消息审阅建议必须引用此分析包来源，且每条消息只能有一次建议')
        reviewed_messages.add(mid)
        if item['disposition'] != 'pending' and not item['rationale'].strip():
            raise ValueError('归档或无需归档建议必须说明依据')
        if item['disposition'] == 'archived' and mid not in proposed_archives:
            message = store.one('SELECT * FROM messages WHERE id=?', (mid,))
            if not any(e['verified'] for e in _message_report(store, message, {})['entries']):
                raise ValueError('归档建议必须有本批候选或已核验条目作为去向：' + mid)
    _assert_message_review_baselines(store, payload, package)
    return package


def stage_candidates(store, payload):
    sha = digest(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    # Exact re-imports remain idempotent after individual decisions have changed
    # canonical files and human baselines since the original successful stage.
    existing = (store.one('SELECT * FROM candidate_batches WHERE id=? OR digest=?', (payload['batch_id'], sha))
                if isinstance(payload, dict) and isinstance(payload.get('batch_id'), str) else None)
    if existing:
        if existing['digest'] != sha:
            raise ValueError('批次 id 已使用，内容不同；请保留旧批次并生成新 id')
        return {**existing, 'duplicate': True}
    package = _validate_candidates(store, payload)
    path = safe_path(store.vault, 'inbox/' + payload['batch_id'] + '.candidates.json')
    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2))
    store.execute('INSERT INTO candidate_batches VALUES(?,?,?,?,?)', (payload['batch_id'], sha, json.dumps(payload, ensure_ascii=False), 'pending', now()))
    package = _load_package(store, payload['package_id'])
    all_mids = {m['id'] for c in package['conversations'] for m in c['messages']}
    proposed_mids = {i['message_id'] for i in payload.get('message_reviews', [])}
    return {'id': payload['batch_id'], 'status': 'pending', 'path': str(path), 'candidate_count': len(payload['candidates']), 'relation_count': len(payload['relations']), 'message_review_count': len(proposed_mids), 'coverage_audit': {'total': len(all_mids), 'proposed': len(proposed_mids), 'omitted_message_ids': sorted(all_mids - proposed_mids), 'suggestion_counts': {state: sum(item['disposition'] == state for item in payload.get('message_reviews', [])) for state in ('archived', 'no_archive', 'pending')}}, 'diffs': candidate_diffs(store, payload['batch_id']), 'note': '尚未改写权威 Markdown 或覆盖判断；批准会落实本批逐消息建议，语义审阅及反向检查仍需另行人工确认'}


def candidate_diffs(store, batch_id):
    import difflib
    batch = store.one('SELECT * FROM candidate_batches WHERE id=?', (batch_id,))
    if not batch:
        raise ValueError('候选批次不存在')
    payload = json.loads(batch['payload_json'])
    result = []
    for c in payload['candidates']:
        previous = knowledge.get_entry(store, c['target_entry_id'])['body'] if c.get('target_entry_id') else ''
        result.append({'id': c['id'], 'target_entry_id': c.get('target_entry_id'), 'sources': c['sources'], 'conflicts': c['conflicts'], 'unresolved_questions': c['unresolved_questions'], 'diff': ''.join(difflib.unified_diff(previous.splitlines(True), c['body'].splitlines(True), fromfile='当前权威正文', tofile='待审草稿'))})
    for item in payload.get('message_reviews', []):
        result.append({'kind': 'message_review', 'message_id': item['message_id'], 'previous': store.one('SELECT * FROM review_items WHERE message_id=?', (item['message_id'],)), 'proposed': item, 'note': '待用户批准的逐消息判断；未覆盖消息仍保持未覆盖。'})
    return result


def batch_review_state(store, batch_id, _auxiliary=None):
    from .candidate_review import batch_review_state as state
    result = state(store, batch_id)
    auxiliary = _auxiliary if _auxiliary is not None else importer.auxiliary_messages(store)
    visible_counts = {kind: dict(counts) for kind, counts in result['counts'].items()}
    messages = [item for mid, item in result['items']['message'].items() if mid not in auxiliary]
    visible_counts['message'] = {
        key: len(messages) if key == 'total' else sum(item['status'] == key for item in messages)
        for key in result['counts']['message']}
    result['visible_counts'] = visible_counts
    result['visible_remaining_count'] = sum(counts['pending'] for counts in visible_counts.values())
    return result


def review_selected(store, batch_id, action, candidate_ids=None, message_ids=None, relation_ids=None, reason=''):
    from .candidate_review import review_selected as selected
    return selected(store, batch_id, action, candidate_ids, message_ids, relation_ids, reason)


def approve_candidates(store, batch_id):
    from .candidate_review import review_remaining
    state = batch_review_state(store, batch_id)
    # Preserve full-batch preflight for old callers. Once decisions exist, only
    # the remainder is validated; old approved snapshots are never replayed.
    if state['status'] == 'pending' and not state['counts']['relation']['withdrawn']:
        batch = store.one('SELECT payload_json FROM candidate_batches WHERE id=?', (batch_id,))
        _validate_candidates(store, json.loads(batch['payload_json']))
    result = review_remaining(store, batch_id, 'approve')
    result['note'] = '仅落实尚未处理的草稿、关系和逐消息建议；语义审阅及反向检查仍需人工确认'
    return result


def reject_candidates(store, batch_id, reason):
    from .candidate_review import review_remaining
    result = review_remaining(store, batch_id, 'reject', reason)
    result.update(reason=reason, note='已拒绝尚未处理项；待审原件和已批准结果保留')
    return result
