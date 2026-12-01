"""Local evidence adapters. No model, network, archive extraction, or source mutation."""
from __future__ import annotations

import collections
import difflib
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from .presentation import readable_message_body
from .store import atomic_write, digest, file_hash, now, safe_path

MAX_ARCHIVE_BYTES = 2 * 1024**3
MAX_UNCOMPRESSED_BYTES = 4 * 1024**3
MAX_MEMBER_BYTES = 512 * 1024**2
MAX_JSON_BYTES = 256 * 1024**2
MAX_TEXT_BYTES = 32 * 1024**2
MAX_ARCHIVE_FILES = 20000
MAX_COMPRESSION_RATIO = 250
MAX_DIRECTORY_FILES = 10000
FAMILIES = {'chatgpt': 3, 'codex': 2, 'memo': 1, 'gemini': 1, 'document': 0}
DOC_SUFFIXES = {'.md', '.txt', '.html', '.htm', '.docx'}
PRUNED_DIRS = {'.git', '.venv', '.venvs', 'venv', 'env', 'node_modules', '__pycache__', '.next', '.cache', 'dist', 'build', 'backups', 'pnpm-store', 'npm-cache', 'prettier-cache', '_cacache', 'pip-cache'}
CONVERSATION_FILE = re.compile(r'^conversations(?:-\d+)?\.json$', re.I)
SANDBOX_REFERENCE = re.compile(r'''(?<![\w+./:-])sandbox:/[^\s<>"'`\[\]{}\\]+''', re.I)
_DURATION = r'(?:\d+(?:\.\d+)?\s*(?:h|m|s|小时|分钟|秒)\s*)+'
_THINKING_LABEL = re.compile(
    r'(?:(?:思考了|已思考)\s*(?:' + _DURATION + r'|(?:一|两|几|若干)(?:秒|分钟))'
    r'|(?:Thought|Worked) for\s+' + _DURATION +
    r'|Thought for (?:a few seconds|a couple of seconds|a second)'
    r'|Stopped thinking|已停止思考)', re.I)


def message_presentation(message, attachments=None):
    """Apply the reading policy to proven auxiliary exports without judging value."""
    normal = {'reviewable': True, 'auxiliary_kind': None}
    if attachments or message.get('attachments') or message.get('parse_status') == 'partial':
        return normal
    body = message.get('body')
    if not isinstance(body, str):
        return normal
    if len(body) > 160 and not body.startswith('[思考记录]\n'):
        return normal
    try:
        node = json.loads(message.get('raw_json') or '{}')
    except (ValueError, TypeError):
        return normal
    if not isinstance(node, dict):
        return normal
    if (message.get('parse_status') == 'empty_node' and not body.strip()
            and 'message' in node and node['message'] is None
            and set(node) <= {'id', 'message', 'parent', 'children'}):
        return {'reviewable': False, 'auxiliary_kind': 'empty_structure'}
    raw = node.get('message')
    if not isinstance(raw, dict) or message.get('role') != 'assistant':
        return normal
    author, content, metadata = raw.get('author'), raw.get('content'), raw.get('metadata', {})
    if (not isinstance(author, dict) or author.get('role') != 'assistant'
            or not isinstance(content, dict) or not isinstance(metadata, dict)
            or metadata.get('attachments') or metadata.get('content_references')):
        return normal
    if (content.get('content_type') == 'reasoning_recap' and set(content) <= {'content_type', 'content'}
            and message.get('parse_status') == 'ok' and isinstance(content.get('content'), str)
            and len(body) <= 160
            and content['content'].strip() == body.strip()
            and _THINKING_LABEL.fullmatch(body.strip())):
        return {'reviewable': False, 'auxiliary_kind': 'thinking_status'}
    if (content.get('content_type') == 'thoughts' and content.get('thoughts') == []
            and set(content) <= {'content_type', 'thoughts', 'source_analysis_msg_id'}
            and message.get('parse_status') == 'empty' and not body.strip()):
        return {'reviewable': False, 'auxiliary_kind': 'empty_thoughts'}
    if (content.get('content_type') == 'thoughts' and isinstance(content.get('thoughts'), list)
            and content['thoughts'] and set(content) <= {'content_type', 'thoughts', 'source_analysis_msg_id'}
            and message.get('parse_status') == 'ok'
            and set(node) <= {'id', 'message', 'parent', 'children'}
            and set(raw) <= {'id', 'author', 'content', 'create_time', 'update_time', 'metadata',
                             'status', 'end_turn', 'weight', 'recipient', 'channel'}
            and ('source_analysis_msg_id' not in content or isinstance(content['source_analysis_msg_id'], str))):
        blocks = content['thoughts']
        valid_blocks = all(
            isinstance(block, dict) and set(block) <= {'summary', 'content', 'chunks', 'finished'}
            and bool(set(block) & {'summary', 'content', 'chunks'})
            and all(isinstance(block[key], str) for key in ('summary', 'content') if key in block)
            and ('finished' not in block or isinstance(block['finished'], bool))
            and ('chunks' not in block or (isinstance(block['chunks'], list)
                                          and all(isinstance(chunk, str) for chunk in block['chunks'])))
            for block in blocks)
        if (valid_blocks and body == '\n'.join('[思考记录]\n' + _json(block) for block in blocks)
                and not _attachment_references(body, [])):
            return {'reviewable': False, 'auxiliary_kind': 'thinking_record'}
    return normal


def auxiliary_messages(store, conversation_id=None):
    """A request-local derived index, with no writes or historical state migration."""
    clauses = ["(m.parse_status IN ('empty','empty_node') OR (m.role='assistant' AND (length(m.body)<=160 OR m.body LIKE '[思考记录]%')))",
               'NOT EXISTS(SELECT 1 FROM attachments a WHERE a.message_id=m.id)']
    args = []
    if conversation_id is not None:
        clauses.append('m.conversation_id=?')
        args.append(conversation_id)
    rows = store.rows('SELECT m.id,m.conversation_id,m.role,m.body,m.parse_status,m.raw_json FROM messages m WHERE '
                      + ' AND '.join(clauses), tuple(args))
    result = {}
    for message in rows:
        presentation = message_presentation(message)
        if not presentation['reviewable']:
            result[message['id']] = {**presentation, 'conversation_id': message['conversation_id']}
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _time(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        return str(value)
    except (OverflowError, OSError, ValueError):
        return None


def _explicitly_older(incoming, existing):
    if not incoming or not existing:
        return False
    try:
        return datetime.fromisoformat(incoming.replace('Z', '+00:00')) < datetime.fromisoformat(existing.replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return False


def _id(prefix, value):
    return prefix + digest(value)[:32]


def _issue(kind, detail, conversation_id=None, message_id=None):
    return {'kind': kind, 'detail': detail, 'conversation_id': conversation_id, 'message_id': message_id}


def _member_name(name):
    name = name.replace('\\', '/')
    parts = PurePosixPath(name).parts
    if not parts or name.startswith('/') or any(p in ('..', '.') or ':' in p or '\x00' in p for p in parts):
        raise ValueError('ZIP 包含不安全路径')
    return name


def _zip_inventory(archive):
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_FILES:
        raise ValueError('ZIP 文件数超过安全上限')
    total = 0
    names = set()
    result = []
    for info in infos:
        name = _member_name(info.filename)
        if name in names:
            raise ValueError('ZIP 包含重复成员路径')
        names.add(name)
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError('ZIP 不允许符号链接')
        if info.flag_bits & 1:
            raise ValueError('无法验证加密 ZIP')
        total += info.file_size
        if info.file_size > MAX_MEMBER_BYTES or total > MAX_UNCOMPRESSED_BYTES:
            raise ValueError('ZIP 解压大小超过安全上限')
        if info.file_size > 1024**2 and info.file_size / max(info.compress_size, 1) > MAX_COMPRESSION_RATIO:
            raise ValueError('ZIP 压缩比异常，已拒绝可能的解压炸弹')
        result.append({'path': info.filename, 'size': info.file_size, 'compressed_size': info.compress_size, 'crc32': format(info.CRC, '08x'), 'directory': info.is_dir()})
    return result


def _load_json(data, location):
    if len(data) > MAX_JSON_BYTES:
        raise ValueError('JSON 超过安全大小上限：' + location)

    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('JSON 存在重复对象键，拒绝静默丢弃字段：' + location)
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError('JSON 存在非标准数值常量：' + location)

    try:
        return json.loads(data.decode('utf-8-sig'), object_pairs_hook=object_pairs, parse_constant=reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('JSON 无法解析（原件未修改）：' + location) from exc


def _decode_text(data):
    if len(data) > MAX_TEXT_BYTES:
        raise ValueError('文档超过文本安全大小上限')
    for encoding in ['utf-8-sig', 'utf-16', 'gb18030']:
        try:
            return data.decode(encoding), encoding
        except UnicodeError:
            continue
    raise ValueError('文本编码无法验证')


def _attachment_references(text, attachments):
    """Inventory literal sandbox references; never dereference or infer an asset exists."""
    references = list(attachments)
    for match in SANDBOX_REFERENCE.finditer(text):
        reference = match.group()
        # A Markdown destination's closing ')' is not part of its literal URI.
        # Balanced parentheses within a filename remain intact.
        if match.start() and text[match.start() - 1] == '(':
            while reference.endswith(')') and reference.count(')') > reference.count('('):
                reference = reference[:-1]
        references.append({'path': reference, 'status': 'preserved_unparsed', 'detail': '正文中的 sandbox 引用；仅保留字面路径，未打开引用、未验证文件存在或恢复内容'})
    result, evidence = {}, {}
    for attachment in references:
        path = attachment['path']
        if path not in result:
            result[path] = dict(attachment)
            evidence[path] = []
        if attachment['detail'] not in evidence[path]:
            evidence[path].append(attachment['detail'])
    for path, attachment in result.items():
        if len(evidence[path]) > 1:
            attachment['detail'] = _json({'reference_evidence': evidence[path]})
    return list(result.values())


class _PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.blocked = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {'script', 'style', 'iframe', 'object'}:
            self.blocked += 1
        if not self.blocked and tag.lower() in {'p', 'div', 'br', 'li', 'h1', 'h2', 'h3', 'tr'}:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag.lower() in {'script', 'style', 'iframe', 'object'}:
            self.blocked = max(self.blocked - 1, 0)

    def handle_data(self, data):
        if not self.blocked:
            self.parts.append(data)


def _document(data, filename):
    suffix = Path(filename).suffix.lower()
    extra = []
    status = 'ok'
    if suffix == '.docx':
        import io
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                inventory = _zip_inventory(z)
                if 'word/document.xml' not in z.namelist():
                    raise ValueError('DOCX 缺少 word/document.xml')
                paragraphs = []
                for info in inventory:
                    name = info['path']
                    if re.fullmatch(r'word/(?:document|footnotes|endnotes|header\d+|footer\d+)\.xml', name):
                        xml = z.read(name)
                        if len(xml) > MAX_TEXT_BYTES or b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper():
                            raise ValueError('DOCX XML 大小或实体声明不安全')
                        root = ET.fromstring(xml)
                        ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                        semantic_tags = {'ins', 'del', 'moveFrom', 'moveTo', 'delText', 'instrText', 'altChunk', 'object', 'commentRangeStart', 'commentReference'}
                        found = sorted({element.tag.rsplit('}', 1)[-1] for element in root.iter()} & semantic_tags)
                        if found:
                            extra.append({'path': filename + '!' + name, 'status': 'preserved_unparsed', 'detail': '存在未推定的修订/批注/字段/嵌入语义：' + ', '.join(found) + '；需查看原DOCX，不能把正文提取结果视为完整历史'})
                        if name != 'word/document.xml':
                            paragraphs.append('[DOCX 部件：' + name + ']')
                        paragraphs.extend(''.join(t.text or '' for t in p.findall('.//w:t', ns)) for p in root.findall('.//w:p', ns))
                        deleted = [element.text or '' for element in root.iter() if element.tag.rsplit('}', 1)[-1] == 'delText']
                        if deleted:
                            paragraphs.append('[修订删除文本；历史内容，是否采纳待核验]\n' + '\n'.join(deleted))
                    elif name.startswith('word/media/') or name.startswith('word/embeddings/'):
                        extra.append({'path': filename + '!' + name, 'status': 'preserved_unparsed', 'detail': 'DOCX 媒体/嵌入对象保留在原件内，未语义检查'})
                    elif name.startswith('word/') and ('comment' in name.lower() or name.lower().endswith('/people.xml') or (name.endswith('.xml') and not name.startswith('word/theme/') and PurePosixPath(name).name not in {'styles.xml', 'stylesWithEffects.xml', 'settings.xml', 'webSettings.xml', 'fontTable.xml', 'numbering.xml'})):
                        extra.append({'path': filename + '!' + name, 'status': 'preserved_unparsed', 'detail': 'DOCX 辅助语义部件未提取（可能含批注、图表或历史内容）；原件保留，需人工盘点'})
                body = '\n'.join(paragraphs)
                if extra:
                    status = 'partial'
                return body, status, extra, '标准 WordprocessingML 段落/表格文本；布局、批注及修订状态未推定'
        except (zipfile.BadZipFile, ET.ParseError) as exc:
            raise ValueError('DOCX 结构或 XML 无法解析') from exc
    text, encoding = _decode_text(data)
    if suffix in {'.html', '.htm'}:
        parser = _PlainHTML()
        parser.feed(text)
        body = ''.join(parser.parts)
        return body, 'partial', _attachment_references(text, extra), 'HTML 纯文本适配；不执行脚本，不推定消息角色/原始结构；原 HTML 完整保留'
    return text, status, extra, '文本编码：' + encoding


def _content(message):
    content = message.get('content')
    if not isinstance(content, dict):
        body = _json(content)
        return body, 'partial', _attachment_references(body, []), 'content 不是可识别对象'
    kind = content.get('content_type', 'unknown')
    parts, attachments, unknown = [], [], False
    if kind in {'text', 'multimodal_text'} and isinstance(content.get('parts'), list):
        for part in content['parts']:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if isinstance(part.get('text'), str):
                    parts.append(part['text'])
                if isinstance(part.get('asset_pointer'), str):
                    attachments.append({'path': part['asset_pointer'], 'status': 'preserved_unparsed', 'detail': _json(part)})
                # Keep every structured block readable, including fields not adapted.
                parts.append('[结构化内容]\n' + _json(part))
                unknown = True
            else:
                parts.append('[未知内容块]\n' + _json(part))
                unknown = True
    elif kind == 'reasoning_recap' and isinstance(content.get('content'), str):
        parts.append(content['content'])
    elif kind == 'thoughts' and isinstance(content.get('thoughts'), list):
        for thought in content['thoughts']:
            if isinstance(thought, dict):
                parts.append('[思考记录]\n' + _json(thought))
            else:
                parts.append(_json(thought))
        # This adapter preserves structured text, without asserting it is user evidence.
    else:
        parts.append('[尚未适配的原始内容]\n' + _json(content))
        unknown = True
    meta = message.get('metadata') or {}
    if isinstance(meta, dict) and isinstance(meta.get('attachments'), list):
        for attachment in meta['attachments']:
            if isinstance(attachment, dict):
                attachments.append({'path': str(attachment.get('id') or attachment.get('name') or 'unknown'), 'status': 'preserved_unparsed', 'detail': _json(attachment)})
            else:
                attachments.append({'path': 'unknown', 'status': 'preserved_unparsed', 'detail': _json(attachment)})
    body = '\n'.join(parts)
    status = 'partial' if unknown else ('empty' if not body.strip() else 'ok')
    return body, status, _attachment_references(body, attachments), ('结构化/特殊类型内容需要人工核验' if unknown else ('空消息，需要确认' if status == 'empty' else ''))


def _conversation(raw, family, location, index):
    if not isinstance(raw, dict) or not isinstance(raw.get('mapping'), dict):
        raise ValueError('会话不是含 mapping 的官方结构')
    original_id = raw.get('conversation_id') or raw.get('id')
    fallback = not bool(original_id)
    key = str(original_id) if original_id else 'fallback:' + digest(_json(raw))
    cid = _id('c_', family + ':' + key)
    issues = []
    if fallback:
        issues.append(_issue('fallback_conversation_id', '缺少原始会话 ID；使用完整会话内容哈希。内容变化会形成新来源，需人工关联。位置 ' + location + ':' + str(index), cid))
    metadata = {k: v for k, v in raw.items() if k != 'mapping'}
    metadata.update({'source_family': family, 'source_precedence_context': FAMILIES[family], 'source_location': location, 'source_index': index, 'fallback_id': fallback, 'chronology_policy': '时间未知明确标记；新提及不等于采纳；来源代际不自动覆盖旧决定'})
    result = {'id': cid, 'original_id': str(original_id) if original_id else None, 'title': str(raw.get('title') or '无标题会话'), 'created_at': _time(raw.get('create_time')), 'updated_at': _time(raw.get('update_time')), 'metadata_json': _json(metadata), 'messages': [], 'issues': issues}
    mapping = raw['mapping']
    node_to_mid, original_owners = {}, {}
    for node_key, node in mapping.items():
        message = node.get('message') if isinstance(node, dict) else None
        original = message.get('id') if isinstance(message, dict) else None
        key = str(original or node_key)
        if key in original_owners:
            key += ':duplicate-node:' + str(node_key)
            issues.append(_issue('duplicate_message_id', '多个 mapping 节点使用相同消息ID，已保留为不同可定位记录：' + str(node_key), cid))
        else:
            original_owners[key] = node_key
        node_to_mid[node_key] = _id('m_', cid + ':' + key)
    for order, (node_key, node) in enumerate(mapping.items()):
        if not isinstance(node, dict):
            node = {'message': None, 'malformed_node': node}
        message = node.get('message')
        is_placeholder = not isinstance(message, dict)
        message = message if isinstance(message, dict) else {}
        orig = message.get('id')
        mid = node_to_mid[node_key]
        if is_placeholder:
            body, status, attachments, note = '', 'empty_node', [], 'mapping 节点无 message；可能是结构根节点，原节点已保留，需盘点确认'
        else:
            body, status, attachments, note = _content(message)
        author = message.get('author') or {}
        role = author.get('role', 'unknown') if isinstance(author, dict) else 'unknown'
        branch = {'node_id': node_key, 'parent_node_id': node.get('parent'), 'children': node.get('children', []), 'order': order, 'current_node': raw.get('current_node'), 'original_message_id_missing': not bool(orig), 'placeholder_node': is_placeholder}
        if not orig and not is_placeholder:
            issues.append(_issue('fallback_message_id', '缺少消息 ID，使用原 mapping 节点键稳定定位：' + str(node_key), cid, mid))
        if status != 'ok':
            issues.append(_issue('message_' + status, note, cid, mid))
        if role == 'unknown' and not is_placeholder:
            issues.append(_issue('missing_role', '消息缺少可识别 author.role，未猜测', cid, mid))
        item = {'id': mid, 'conversation_id': cid, 'original_id': str(orig) if orig else None, 'role': role, 'body': body, 'created_at': _time(message.get('create_time')), 'updated_at': _time(message.get('update_time')), 'parent_id': node_to_mid.get(node.get('parent')), 'branch_json': _json(branch), 'parse_status': status, 'raw_json': _json(node), 'attachments': attachments}
        if node.get('parent') is not None and node.get('parent') not in node_to_mid:
            issues.append(_issue('missing_parent_node', '父分支节点不在导出 mapping 中：' + str(node.get('parent')), cid, mid))
        # Candidates must become stale after ANY source-node change, including
        # timestamps, attachment metadata, and fields not understood by this adapter.
        item['content_hash'] = digest(_json(node))
        result['messages'].append(item)
    if not mapping:
        issues.append(_issue('empty_mapping', '会话 mapping 为空，没有可盘点消息', cid))
    result['fingerprint'] = digest(_json([(m['role'], m['body']) for m in result['messages']]))
    return result


def _document_conversation(data, filename, family):
    body, status, attachments, adapter = _document(data, filename)
    attachments = _attachment_references(body, attachments)
    cid = _id('c_', family + ':document:' + filename.replace('\\', '/'))
    mid = _id('m_', cid + ':document')
    title = Path(filename).stem
    issues = []
    if status != 'ok':
        issues.append(_issue('document_partial', adapter, cid, mid))
    metadata = {'source_family': family, 'source_precedence_context': FAMILIES[family], 'source_location': filename, 'adapter': adapter, 'chronology_policy': '文档名或文件修改时间不是明确采纳证据；年代背景不替代具体审阅', 'timestamps_unknown': True}
    source_sha = digest(data)
    item = {'id': mid, 'conversation_id': cid, 'original_id': filename + '#document', 'role': 'document', 'body': body, 'created_at': None, 'updated_at': None, 'parent_id': None, 'branch_json': _json({'order': 0, 'document': True}), 'parse_status': status, 'raw_json': _json({'document': filename, 'adapter': adapter, 'source_sha256': source_sha}), 'attachments': attachments, 'content_hash': digest(_json({'source_sha256': source_sha, 'body': body}))}
    return {'id': cid, 'original_id': filename, 'title': title, 'created_at': None, 'updated_at': None, 'metadata_json': _json(metadata), 'messages': [item], 'issues': issues, 'fingerprint': digest(_json([('document', body)]))}


def _directory_inventory(path):
    files, ignored = [], []
    for current, dirs, names in os.walk(path, followlinks=False):
        kept = []
        for name in sorted(dirs):
            target = Path(current) / name
            if name in PRUNED_DIRS or name.startswith('.') or target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
                ignored.append({'path': target.relative_to(path).as_posix() + '/', 'reason': '生成/隐藏/依赖目录或链接，未递归检查'})
            else:
                kept.append(name)
        dirs[:] = kept
        for name in sorted(names):
            target = Path(current) / name
            relative = target.relative_to(path).as_posix()
            if target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
                ignored.append({'path': relative, 'reason': '符号链接/目录联接，未读取'})
                continue
            size = target.stat().st_size
            supported = target.suffix.lower() in DOC_SUFFIXES or CONVERSATION_FILE.fullmatch(target.name)
            if supported and size <= MAX_TEXT_BYTES:
                files.append({'path': relative, 'size': size, 'sha256': file_hash(target), 'directory': False})
            else:
                ignored.append({'path': relative, 'size': size, 'reason': '非文档格式/超出32MiB文档上限；未导入'})
            if len(files) + len(ignored) > MAX_DIRECTORY_FILES:
                raise ValueError('目录盘点项超过安全上限，请选择更小的资料目录')
    return files, ignored


def _read_source(path, family):
    if family not in FAMILIES:
        raise ValueError('未知来源类别')
    path = Path(path).expanduser().resolve()
    if not path.exists():
        raise ValueError('来源不存在')
    package = {'path': path, 'family': family, 'conversations': [], 'issues': [], 'inventory': [], 'unprocessed_scope': [], 'size_bytes': 0, 'adapter': ''}
    if path.is_dir():
        inventory, ignored = _directory_inventory(path)
        package.update(inventory=inventory, unprocessed_scope=ignored, source_sha=digest(_json({'scope': inventory, 'excluded': ignored})), adapter='文档目录快照')
        for item in inventory:
            data = safe_path(path, item['path']).read_bytes()
            _consume(data, item['path'], family, package)
        package['size_bytes'] = sum(i['size'] for i in inventory)
        # Failed document adapters also belong to the immutable scoped snapshot.
        package['source_sha'] = digest(_json({'scope': inventory, 'excluded': package['unprocessed_scope']}))
    else:
        size = path.stat().st_size
        if size > MAX_ARCHIVE_BYTES:
            raise ValueError('来源超过2GiB安全上限')
        package.update(source_sha=file_hash(path), size_bytes=size)
        if path.suffix.lower() == '.zip':
            try:
                with zipfile.ZipFile(path) as z:
                    inventory = _zip_inventory(z)
                    package.update(inventory=inventory, adapter='ZIP 原件；按实际成员结构适配')
                    conversation_names = [i['path'] for i in inventory if CONVERSATION_FILE.fullmatch(PurePosixPath(i['path']).name)]
                    has_official = bool(conversation_names)
                    for item in inventory:
                        name = item['path']
                        if item['directory']:
                            continue
                        suffix = PurePosixPath(name).suffix.lower()
                        if name in conversation_names:
                            if item['size'] > MAX_JSON_BYTES:
                                raise ValueError('会话 JSON 超过安全上限')
                            _consume(z.read(name), name, family, package)
                        elif not has_official and suffix in DOC_SUFFIXES:
                            if item['size'] > MAX_TEXT_BYTES:
                                package['unprocessed_scope'].append({'path': name, 'reason': '文档超过32MiB安全上限', 'size': item['size']})
                            else:
                                _consume(z.read(name), name, family, package)
                        else:
                            package['unprocessed_scope'].append({'path': name, 'reason': '辅助资料/附件仅保全原件，未作为聊天解析', 'size': item['size']})
            except zipfile.BadZipFile as exc:
                raise ValueError('ZIP 损坏或 CRC 无法验证') from exc
        else:
            if size > MAX_JSON_BYTES:
                raise ValueError('单文件超过解析安全上限')
            package['inventory'] = [{'path': path.name, 'size': size, 'sha256': package['source_sha'], 'directory': False}]
            package['adapter'] = '单文件适配'
            _consume(path.read_bytes(), path.name, family, package)
    # Conflicting original IDs within one export are preserved independently.
    seen_conversations = {}
    for c in package['conversations']:
        if c['id'] in seen_conversations:
            first = seen_conversations[c['id']]
            metadata = json.loads(c['metadata_json'])
            old_id = c['id']
            c['id'] = _id('c_', old_id + ':duplicate-occurrence:' + metadata.get('source_location', '') + ':' + str(metadata.get('source_index', 0)))
            mids = {m['id']: _id('m_', c['id'] + ':' + m['id']) for m in c['messages']}
            for m in c['messages']:
                m['id'] = mids[m['id']]
                m['conversation_id'] = c['id']
                m['parent_id'] = mids.get(m['parent_id'])
            for issue in c['issues']:
                issue['conversation_id'] = c['id']
                issue['message_id'] = mids.get(issue.get('message_id'))
            detail = '同一批次出现重复原始会话ID，已分开保留，禁止静默覆盖；需人工核对两个来源：' + first['id'] + ' / ' + c['id']
            first['issues'].append(_issue('duplicate_conversation_id', detail, first['id']))
            c['issues'].append(_issue('duplicate_conversation_id', detail, c['id']))
            metadata['duplicate_original_id_of'] = first['id']
            c['metadata_json'] = _json(metadata)
        else:
            seen_conversations[c['id']] = c
    # Record attachment references without pretending binary attachments are understood.
    inventory_names = {i['path'] for i in package['inventory'] if not i.get('directory')}
    for c in package['conversations']:
        for m in c['messages']:
            for a in m['attachments']:
                ref = a['path'].split('://')[-1]
                candidates = {ref, ref + '.dat', ref.replace('file-', 'file_') + '.dat', ref.replace('file_', 'file-') + '.dat'}
                if a['path'].lower().startswith('sandbox:/'):
                    # Only a literal archive-relative path match, without URL
                    # decoding, basename guessing, filesystem access or extraction.
                    candidates = {a['path'][len('sandbox:/'):].lstrip('/')}
                mapped = sorted(candidates & inventory_names)
                a['detail'] = _json({'original_reference': a['detail'], 'archive_members': mapped, 'note': '映射命中仅表示文件名关联，不表示可读或已检查；原件 SHA 覆盖整个归档'})
                c['issues'].append(_issue('attachment_unreviewed', '附件未语义检查；' + ('找到原件成员' if mapped else '引用尚未映射到可验证成员') + '：' + a['path'], c['id'], m['id']))
        package['issues'].extend(c['issues'])
    if not package['conversations']:
        package['issues'].append(_issue('no_supported_conversations', '未发现可验证的聊天或支持的文档结构；仅原件可保全'))
    if package['unprocessed_scope']:
        package['issues'].append(_issue('unprocessed_source_scope', '本批有 ' + str(len(package['unprocessed_scope'])) + ' 项未解析/排除范围。完整路径、大小及原因见此批 integrity_report.json 的 unprocessed_scope；未匹配附件、辅助资料和排除目录不能自动视为已覆盖，需人工明确盘点处置并记录理由。'))
    return package


def _consume(data, name, family, package):
    if Path(name).suffix.lower() == '.json':
        obj = _load_json(data, name)
        # Accept the actual official root list or explicitly named conversations list.
        conversations = obj if isinstance(obj, list) else (obj.get('conversations') if isinstance(obj, dict) else None)
        if not isinstance(conversations, list):
            raise ValueError('JSON 不是可验证的会话列表：' + name)
        for index, raw in enumerate(conversations):
            try:
                package['conversations'].append(_conversation(raw, family, name, index))
            except (ValueError, TypeError, RecursionError) as exc:
                package['issues'].append(_issue('unparsed_conversation', '会话结构无法适配，位置 ' + name + ':' + str(index) + '；' + str(exc)))
    elif Path(name).suffix.lower() in DOC_SUFFIXES:
        try:
            package['conversations'].append(_document_conversation(data, name, family))
        except (ValueError, TypeError, zipfile.BadZipFile) as exc:
            package['issues'].append(_issue('unparsed_document', name + '：' + str(exc)))
            package['unprocessed_scope'].append({'path': name, 'reason': str(exc)})
    else:
        raise ValueError('不支持的来源格式')


def _preview(package):
    cs = package['conversations']
    return {'source_sha': package['source_sha'], 'token': package['source_sha'], 'family': package['family'], 'source_name': package['path'].name, 'size_bytes': package['size_bytes'], 'adapter': package['adapter'], 'conversations': [{'id': c['id'], 'original_id': c['original_id'], 'title': c['title'], 'message_count': len(c['messages']), 'created_at': c['created_at'], 'updated_at': c['updated_at'], 'issue_count': len(c['issues'])} for c in cs], 'counts': {'conversations': len(cs), 'messages': sum(len(c['messages']) for c in cs), 'attachments': sum(len(m['attachments']) for c in cs for m in c['messages']), 'issues': len(package['issues']), 'inventory_files': len(package['inventory']), 'unprocessed_items': len(package['unprocessed_scope'])}, 'issues': package['issues'], 'inventory': package['inventory'], 'unprocessed_scope': package['unprocessed_scope'], 'semantic_status': '尚未语义审阅', 'chronology_note': '来源代际是背景，不是观点采纳时间；旧观点不自动失效，最近提及不自动采纳'}


def preview(store, path, family='chatgpt'):
    """Read-only preview. IDs are the exact IDs accepted by selected_ids."""
    return _preview(_read_source(path, family))


def _preserve(package, store):
    destination = safe_path(store.vault / 'sources', package['source_sha'])
    destination.mkdir(parents=True, exist_ok=True)
    source = package['path']
    if source.is_dir():
        for item in package['inventory']:
            original = safe_path(source, item['path'])
            target = safe_path(destination / 'documents', item['path'])
            _copy_evidence(original, target, item['sha256'])
        manifest = destination / 'snapshot.json'
        value = _json({'inventory': package['inventory'], 'excluded': package['unprocessed_scope'], 'source_sha': package['source_sha']})
        if not manifest.exists():
            atomic_write(manifest, value)
            manifest.chmod(stat.S_IREAD)
        return str(destination.relative_to(store.root))
    target = destination / ('original' + source.suffix.lower())
    _copy_evidence(source, target, package['source_sha'])
    return str(target.relative_to(store.root))


def _copy_evidence(source, destination, expected):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if file_hash(destination) != expected:
            raise ValueError('已有不可变来源校验失败，拒绝覆盖')
        return
    handle, temporary = tempfile.mkstemp(prefix='.evidence-', dir=destination.parent)
    os.close(handle)
    try:
        shutil.copyfile(source, temporary)
        if file_hash(temporary) != expected:
            raise ValueError('来源在读取期间发生变化，请重新预览')
        os.replace(temporary, destination)
        destination.chmod(stat.S_IREAD)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def import_source(store, path, selected_ids=None, family='chatgpt'):
    """Preserve evidence then transactionally import; repeat/partial imports are idempotent."""
    package = _read_source(path, family)
    report = _preview(package)
    wanted = {c['id'] for c in package['conversations']} if selected_ids is None else set(selected_ids)
    if wanted - {c['id'] for c in package['conversations']}:
        raise ValueError('所选会话不属于当前来源，请重新预览')
    source_path = _preserve(package, store)
    batch_id = _id('b_', package['source_sha'])
    report.update(batch_id=batch_id, source_path=source_path, imported_conversations=0, new_messages=0, updated_messages=0, historical_messages=0, unchanged_messages=0, skipped_conversations=len(package['conversations']) - len(wanted), missing_conversations=[], missing_messages=[], selected_ids=sorted(wanted), restore_sample='尚未执行备份恢复验证；由备份流程单独验证')
    changed_conversations = set()
    with store.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS message_sources(message_id TEXT REFERENCES messages(id),batch_id TEXT REFERENCES batches(id),content_hash TEXT,raw_hash TEXT,source_location TEXT,PRIMARY KEY(message_id,batch_id,content_hash,raw_hash))')
        previous_batch = db.execute('SELECT report_json FROM batches WHERE id=?', (batch_id,)).fetchone()
        previous_report = json.loads(previous_batch['report_json']) if previous_batch else {}
        db.execute('INSERT OR IGNORE INTO batches(id,source_sha,source_name,source_path,imported_at,report_json,family,precedence) VALUES(?,?,?,?,?,?,?,?)', (batch_id, package['source_sha'], package['path'].name, source_path, now(), '{}', family, FAMILIES[family]))
        old_conversations = {r['conversation_id'] for r in db.execute('SELECT DISTINCT cb.conversation_id FROM conversation_batches cb JOIN batches b ON b.id=cb.batch_id WHERE b.family=? AND b.id!=?', (family, batch_id))}
        present = {c['id'] for c in package['conversations']}
        # Only a complete ChatGPT export can establish absence; never infer deletion.
        if family == 'chatgpt' and package['path'].suffix.lower() in {'.zip', '.json'}:
            report['missing_conversations'] = sorted(old_conversations - present)
        for c in package['conversations']:
            if c['id'] not in wanted:
                continue
            old = db.execute('SELECT fingerprint,updated_at FROM conversations WHERE id=?', (c['id'],)).fetchone()
            older_export = bool(old and _explicitly_older(c['updated_at'], old['updated_at']))
            if old and old['fingerprint'] != c['fingerprint']:
                changed_conversations.add(c['id'])
            if not older_export:
                db.execute('INSERT INTO conversations(id,original_id,title,created_at,updated_at,metadata_json,fingerprint) VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,updated_at=excluded.updated_at,metadata_json=excluded.metadata_json,fingerprint=excluded.fingerprint', tuple(c[k] for k in ['id', 'original_id', 'title', 'created_at', 'updated_at', 'metadata_json', 'fingerprint']))
            db.execute('INSERT OR IGNORE INTO conversation_batches VALUES(?,?,?)', (c['id'], batch_id, 'present'))
            imported_mids = {m['id'] for m in c['messages']}
            old_mids = {r['id'] for r in db.execute('SELECT id FROM messages WHERE conversation_id=?', (c['id'],))}
            for missing in sorted(old_mids - imported_mids):
                report['missing_messages'].append(missing)
                changed_conversations.add(c['id'])
                _insert_issue(db, batch_id, _issue('message_absent_in_new_export', '新批次未出现该旧消息；仍保留原消息，不判断已删除', c['id'], missing))
            for m in c['messages']:
                previous = db.execute('SELECT * FROM messages WHERE id=?', (m['id'],)).fetchone()
                if previous and previous['content_hash'] == m['content_hash'] and previous['raw_json'] == m['raw_json']:
                    report['unchanged_messages'] += 1
                else:
                    if previous and older_export:
                        report['historical_messages'] += 1
                        changed_conversations.add(c['id'])
                        version_id = _id('mv_', m['id'] + ':' + m['content_hash'] + ':' + digest(m['raw_json']))
                        db.execute('INSERT OR IGNORE INTO message_versions VALUES(?,?,?,?,?,?,?)', (version_id, m['id'], batch_id, m['body'], m['raw_json'], m['content_hash'], now()))
                        _insert_issue(db, batch_id, _issue('older_export_conflict', '较旧导出内容与当前消息不同，已另存历史版本而未覆盖当前正文；需人工核对', c['id'], m['id']))
                    elif previous:
                        report['updated_messages'] += 1
                        changed_conversations.add(c['id'])
                        version_id = _id('mv_', m['id'] + ':' + previous['content_hash'] + ':' + digest(previous['raw_json'] or ''))
                        old_source = db.execute('SELECT batch_id FROM message_sources WHERE message_id=? AND content_hash=? AND raw_hash=? ORDER BY rowid LIMIT 1', (m['id'], previous['content_hash'], digest(previous['raw_json'] or ''))).fetchone()
                        old_batch_id = old_source['batch_id'] if old_source else None
                        db.execute('INSERT OR IGNORE INTO message_versions VALUES(?,?,?,?,?,?,?)', (version_id, m['id'], old_batch_id, previous['body'], previous['raw_json'], previous['content_hash'], now()))
                        _insert_issue(db, batch_id, _issue('message_updated', '原消息/分支发生变化；旧版本已保留，已有覆盖需重新核验', c['id'], m['id']))
                    else:
                        report['new_messages'] += 1
                        if old:
                            changed_conversations.add(c['id'])
                    if not (previous and older_export):
                        fields = ['id', 'conversation_id', 'original_id', 'role', 'body', 'created_at', 'updated_at', 'parent_id', 'branch_json', 'parse_status', 'raw_json', 'content_hash']
                        db.execute('INSERT INTO messages(' + ','.join(fields) + ') VALUES(' + ','.join('?' for _ in fields) + ') ON CONFLICT(id) DO UPDATE SET ' + ','.join(k + '=excluded.' + k for k in fields[2:]), tuple(m[k] for k in fields))
                metadata = json.loads(c['metadata_json'])
                branch = json.loads(m['branch_json'])
                location = _json({'member': metadata.get('source_location'), 'conversation_index': metadata.get('source_index'), 'conversation_original_id': c['original_id'], 'node_id': branch.get('node_id'), 'message_original_id': m['original_id']})
                db.execute('INSERT OR IGNORE INTO message_sources VALUES(?,?,?,?,?)', (m['id'], batch_id, m['content_hash'], digest(m['raw_json']), location))
                for a in m['attachments']:
                    aid = _id('a_', batch_id + ':' + m['id'] + ':' + a['path'])
                    added = db.execute('INSERT OR IGNORE INTO attachments VALUES(?,?,?,?,?,?)', (aid, m['id'], batch_id, a['path'], a['status'], a['detail']))
                    if previous and added.rowcount:
                        # Adapter improvements can expose unreviewed evidence
                        # even while the complete raw-node hash is unchanged.
                        changed_conversations.add(c['id'])
            report['imported_conversations'] += 1
            for issue in c['issues']:
                _insert_issue(db, batch_id, issue)
        for issue in package['issues']:
            if not issue.get('conversation_id'):
                _insert_issue(db, batch_id, issue)
        for cid in changed_conversations:
            # Explicit human decision/reason is untouched; semantic attestations become stale.
            db.execute('UPDATE reviews SET semantic_reviewed=0,reverse_reviewed=0 WHERE conversation_id=?', (cid,))
        report['requires_re_review'] = sorted(changed_conversations)
        # Keep cumulative selected scope when a previously partial batch is resumed.
        cumulative = set(previous_report.get('all_imported_ids', [])) | wanted
        report['all_imported_ids'] = sorted(cumulative)
        report['unprocessed_conversation_ids'] = sorted(present - cumulative)
        report['skipped_conversations'] = len(present - cumulative)
        db.execute('UPDATE batches SET report_json=? WHERE id=?', (_json(report), batch_id))
    report_path = safe_path(store.vault / 'sources', package['source_sha'] + '/integrity_report.json')
    atomic_write(report_path, _json(report))
    return report


def _insert_issue(db, batch_id, issue):
    iid = _id('i_', batch_id + ':' + _json(issue))
    db.execute('INSERT OR IGNORE INTO issues(id,batch_id,conversation_id,message_id,kind,detail,resolved,note) VALUES(?,?,?,?,?,?,0,?)', (iid, batch_id, issue.get('conversation_id'), issue.get('message_id'), issue['kind'], issue['detail'], ''))


def search(store, q='', limit=100, topic=None, status=None, source=None, type=None, from_date=None, to_date=None):
    """Literal Unicode substring search also covers one/two-character Chinese queries."""
    limit = max(1, min(int(limit), 1000))
    needle = str(q).casefold()
    escaped = str(q).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    pattern = '%' + escaped + '%'
    clauses = ["(m.body LIKE ? ESCAPE '\\' OR c.title LIKE ? ESCAPE '\\')"]
    args = [pattern, pattern]
    if topic:
        clauses.append('EXISTS(SELECT 1 FROM conversation_topics ct WHERE ct.conversation_id=c.id AND ct.topic_id=?)')
        args.append(topic)
    if source:
        clauses.append('EXISTS(SELECT 1 FROM conversation_batches cb JOIN batches b ON b.id=cb.batch_id WHERE cb.conversation_id=c.id AND (b.id=? OR b.family=?))')
        args.extend([source, source])
    parse_statuses = {'ok', 'partial', 'empty', 'empty_node'}
    if status in parse_statuses:
        clauses.append('m.parse_status=?')
        args.append(status)
    if from_date:
        clauses.append('COALESCE(m.created_at,c.created_at,\'\')>=?')
        args.append(str(from_date))
    if to_date:
        clauses.append('substr(COALESCE(m.created_at,c.created_at,\'\'),1,10)<=?')
        args.append(str(to_date)[:10])
    sql = 'SELECT m.id,m.conversation_id,c.title,m.original_id,m.role,m.body,m.created_at,m.updated_at,m.parse_status,m.branch_json FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE ' + ' AND '.join(clauses) + ' ORDER BY COALESCE(m.created_at,c.created_at,\'\') DESC,m.id LIMIT ? OFFSET ?'
    messages = []
    if type in (None, '', 'message') and (not status or status in parse_statuses):
        auxiliary = auxiliary_messages(store)
        page_size, offset = max(limit, 100), 0
        while len(messages) < limit:
            page = store.rows(sql, tuple(args + [page_size, offset]))
            for m in page:
                if m['id'] in auxiliary:
                    continue
                display = readable_message_body(m['body'], m['role'])
                if display != m['body']:
                    if needle not in display.casefold() and needle not in (m['title'] or '').casefold():
                        continue
                    m['display_body'] = display
                messages.append({**m, 'reviewable': True, 'auxiliary_kind': None})
            if len(page) < page_size:
                break
            offset += page_size
        messages = messages[:limit]
    # SQLite indexes metadata; the only authority for knowledge text is Markdown.
    entries = []
    for entry in ([] if type == 'message' or status in parse_statuses else store.rows('SELECT * FROM entries ORDER BY updated_at DESC')):
        if from_date and str(entry.get('created_at') or '') < str(from_date):
            continue
        if to_date and str(entry.get('created_at') or '')[:10] > str(to_date)[:10]:
            continue
        if type and entry['type'] != type:
            continue
        if status and entry['status'] != status:
            continue
        if source and not store.one('SELECT 1 FROM entry_sources es JOIN messages m ON m.id=es.message_id JOIN conversation_batches cb ON cb.conversation_id=m.conversation_id JOIN batches b ON b.id=cb.batch_id WHERE es.entry_id=? AND (b.id=? OR b.family=?)', (entry['id'], source, source)):
            continue
        if topic and not store.one('SELECT 1 FROM entry_sources es JOIN messages m ON m.id=es.message_id JOIN conversation_topics ct ON ct.conversation_id=m.conversation_id WHERE es.entry_id=? AND ct.topic_id=?', (entry['id'], topic)):
            continue
        try:
            path = safe_path(store.vault, entry['path'])
            if path.stat().st_size > 8 * 1024**2:
                continue  # Reindex/get_entry reports oversized external Markdown.
            body = path.read_text(encoding='utf-8')
        except (OSError, ValueError):
            continue
        if needle in (entry['title'] + '\n' + body).casefold():
            entries.append({**entry, 'body': body})
        if len(entries) >= limit:
            break
    return {'messages': messages, 'entries': entries, 'query': q, 'method': '参数化 Unicode 原文子串搜索；不代表语义相似或价值审阅', 'limit': limit}


def compare_conversations(store, left_id, right_id):
    """Evidence-only exact/text diff; never labels an extra sentence unimportant."""
    def items(cid):
        rows = store.rows('SELECT id,role,body,branch_json FROM messages WHERE conversation_id=?', (cid,))
        return sorted(rows, key=lambda row: json.loads(row['branch_json'] or '{}').get('order', 0))
    left, right = items(left_id), items(right_id)
    a, b = [r['role'] + ': ' + r['body'] for r in left], [r['role'] + ': ' + r['body'] for r in right]
    return {'left_id': left_id, 'right_id': right_id, 'exact_duplicate': a == b, 'diff': '\n'.join(difflib.unified_diff(a, b, fromfile=left_id, tofile=right_id, lineterm='')), 'left_message_ids': [r['id'] for r in left], 'right_message_ids': [r['id'] for r in right], 'semantic_status': '仅文本差异；新增句子价值需人工/Codex 审阅'}
