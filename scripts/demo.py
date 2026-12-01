"""Generate fictional Chinese evidence, then exercise a real local P0 workflow."""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def message(message_id, text, time=1760000000, role='user', parent=None):
    return {'id': message_id, 'parent': parent, 'children': [], 'message': {
        'id': message_id, 'author': {'role': role}, 'create_time': time,
        'update_time': time, 'content': {'content_type': 'text', 'parts': [text]}, 'metadata': {}}}


def conversation(cid, title, texts, start=1760000000):
    mapping = {}
    parent = None
    for index, text in enumerate(texts):
        mid = f'{cid}-m{index+1}'
        mapping[mid] = message(mid, text, start + index * 60, 'user' if index % 2 == 0 else 'assistant', parent)
        if parent:
            mapping[parent]['children'].append(mid)
        parent = mid
    return {'id': cid, 'title': title, 'create_time': start, 'update_time': start + len(texts) * 60, 'mapping': mapping, 'current_node': parent}


def fixture_conversations():
    data = [
        conversation('ordinary', '普通一次性查询', ['一公里等于多少米？', '一公里等于一千米。']),
        conversation('duplicate-a', '完全重复甲', ['今天查询 SQLite 的基础概念。', 'SQLite 是本地数据库。']),
        conversation('duplicate-b', '完全重复乙', ['今天查询 SQLite 的基础概念。', 'SQLite 是本地数据库。']),
        conversation('near-a', '近似方案甲', ['准备做一个本地资料档案，保存原文与来源。']),
        conversation('near-b', '近似方案乙含独有创意', ['准备做一个本地资料档案，保存原文与来源。但是我还想到雨声书签：按下雨天气回顾一次性灵感。']),
        conversation('short-decision', '很短但重要', ['决定：不上传私人聊天。']),
        conversation('evolution', 'Learning OS 历史', [
            '提出方案 A：先用本地 Markdown，因为便于迁移。',
            '评估后采用方案 B：关系数据库支持多对多，但迁移成本较高。',
            '后来改了：采纳改良 A，正文用 Markdown，索引用数据库。',
            '现在暂停 Learning OS 的实施，先保全旧资料，不否定改良 A 的设计。',
            '今天只是回顾方案 A 的旧论证，没有决定重新采用 A。']),
        conversation('multi-topic', '项目与心情是两个主题', ['项目档案需要中文搜索。我对项目的感受是疲惫，想休息。', '两个主题分别记录，休息不代表否定项目。']),
        conversation('long', '长对话与条件', ['记录背景：' + '本地证据保全与可追溯归档。' * 160, '仅当备份真实恢复成功，才考虑清理。还有一条反例：最新提及不等于采纳。']),
        conversation('branch', '分支与编辑', ['第一版方案。', '旧分支回复。']),
        conversation('missing-fields', '缺字段测试', ['这条原消息缺少作者和时间，但不能静默丢弃。']),
        conversation('attachment', '不可解析附件', ['附件的决定依据尚未读取，必须等待人工检查。']),
        conversation('injection', '恶意渲染文本', ['<script>window.__pwned=true</script><img src=x onerror=alert(1)> [链接](javascript:alert(1))']),
        conversation('omission', '故意遗漏的两条信息', ['已保存一般方案：本地笔记可以检索。', '但是有一条独有想法：把被否决方案及否决理由也完整保留。'])]
    branched = data[9]
    branched['mapping']['branch-new'] = message('branch-new', '编辑后的新分支，不能丢旧分支。', 1760000200, 'assistant', 'branch-m1')
    branched['mapping']['branch-m1']['children'].append('branch-new')
    branched['current_node'] = 'branch-new'
    node = data[10]['mapping']['missing-fields-m1']
    node['message'].pop('author')
    node['message'].pop('create_time')
    node['message'].pop('update_time')
    node['message'].pop('id')
    attached = data[11]['mapping']['attachment-m1']['message']
    attached['metadata']['attachments'] = [{'id': 'unreadable-image', 'name': 'unreadable.dat', 'mime_type': 'image/unknown'}]
    attached['content']['parts'].append({'content_type': 'image_asset_pointer', 'asset_pointer': 'file-service://unreadable-image'})
    return data


def write_fixture(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'sample-chatgpt.zip'
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, content in [
            ('conversations.json', json.dumps(fixture_conversations(), ensure_ascii=False).encode('utf-8')),
            ('unreadable.dat', b'fictional unreadable attachment')]:
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='.local/demo', help='Dedicated demo home; never use your private production home.')
    parser.add_argument('--fixture-only', action='store_true')
    args = parser.parse_args()
    root = Path(args.root).resolve()
    if (root / 'data' / 'app.sqlite3').exists() and not (root / 'demo_result.json').exists():
        parser.error('指定目录已经包含非演示数据库；请选择独立的新目录，避免混入私人资料。')
    fixture = write_fixture(root / 'example-input')
    if args.fixture_only:
        print(json.dumps({'fixture': str(fixture), 'conversations': len(fixture_conversations())}, ensure_ascii=False))
        return
    from app.store import Store, atomic_write, uid
    from app.importer import import_source
    from app.review import export_analysis_package, export_cleanup_csv
    store = Store(root)
    result = import_source(store, fixture)
    cids = [row['id'] for row in store.rows('SELECT id FROM conversations ORDER BY id')]
    package = export_analysis_package(store, cids, questions='检查雨声书签、短决定、旧观念有效性与故意遗漏；不要自动宣布已审。')
    message_row = store.one("SELECT m.* FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE c.original_id='short-decision'")
    example_candidate = {'schema_version': 1, 'batch_id': uid('demo_review_'), 'package_id': package['package_id'],
        'candidates': [{'id': uid('demo_privacy_'), 'type': 'knowledge', 'title': '合成示例：隐私决定',
            'status': 'pending', 'evidence_type': 'decision', 'body': '合成样本用户明确决定：不上传私人聊天。',
            'sources': [{'message_id': message_row['id'], 'quote': message_row['body']}], 'related_ids': [],
            'conflicts': [], 'unresolved_questions': []}],
        'relations': [], 'conflicts': [], 'unresolved_questions': []}
    evolution_messages = store.rows("SELECT m.* FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE c.original_id='evolution' ORDER BY m.created_at,m.id")
    example_candidate['candidates'].append({
        'id': uid('demo_evolution_'), 'type': 'project', 'title': '合成示例：Learning OS 演变与暂停',
        'status': 'pending', 'evidence_type': 'state_change',
        'body': ('这是演示代码编写的待审草稿，需要人核对，不是自动模型结论。\n\n'
                 '## 当前执行状态\n\n暂停实施；现有证据没有否定改良 A 的设计。\n\n'
                 '## 设计演变与依据\n\n'
                 '1. 提出 A：Markdown 便于迁移。\n'
                 '2. 评估后采用 B：关系数据库支持多对多，但迁移成本较高。\n'
                 '3. 采纳改良 A：正文 Markdown、索引数据库。\n'
                 '4. 暂停执行：先保全旧资料，不能把暂停理解为全面否定。\n'
                 '5. 后来只回顾 A 的论证，原文明确没有决定重新采用 A。\n\n'
                 '旧版 A 和 B 的论证保留为历史；没有新的采纳证据时，不按最近提及覆盖有效设计。'),
        'sources': [{'message_id': m['id'], 'quote': m['body']} for m in evolution_messages],
        'related_ids': [], 'conflicts': [], 'unresolved_questions': []})
    candidate_path = store.vault / 'inbox' / 'sample_candidates.json'
    atomic_write(candidate_path, json.dumps(example_candidate, ensure_ascii=False, indent=2))
    csv_path = root / 'cleanup_review.csv'
    atomic_write(csv_path, export_cleanup_csv(store))
    summary = {'home': str(root), 'fixture': str(fixture), 'import_result': result,
               'analysis_package': package['path'], 'candidate_example': str(candidate_path), 'cleanup_review': str(csv_path),
               'semantic_review': '合成样本尚未人工语义审阅；示例候选是演示代码明确编写的待审材料，不是自动AI分析或清理结论。'}
    atomic_write(root / 'demo_result.json', json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    print(json.dumps({k: v for k, v in summary.items() if k != 'import_result'}, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()
