"""Display cleanup strips transport syntax without editing user evidence or examples."""
import unittest

from app.presentation import readable_message_body


def cite(*refs):
    return '\ue200cite\ue202' + '\ue202'.join(refs) + '\ue201'


class ReadableMessageBodyTests(unittest.TestCase):
    def render(self, body):
        return readable_message_body(body, 'assistant')

    def test_removes_exact_export_cite_tags_and_keeps_surrounding_prose(self):
        for tag in ('<Cite ref="turn12search7"/>', '<Cite refs={["turn0search1"]}/>',
                    '<Cite refs={["turn2view0","turn91academia3","turn0news1"]} />',
                    r'\u003cCite refs={["turn0search7"]}/\u003e',
                    r'\u003cCite refs={[\"turn0search7\"]}/>'):
            with self.subTest(tag=tag):
                self.assertEqual(self.render('原文条件。' + tag + '\n后续反例。'), '原文条件。\n后续反例。')

    def test_removes_only_valid_pua_citation_families_and_exact_memcite(self):
        for marker in (cite('turn0search0'), cite('turn2view3', 'turn12news1', 'turn0reddit4'),
                       '\ue200filecite\ue202turn0file0\ue201',
                       '\ue200filecite\ue202turn0file1\ue202L1-L30\ue201',
                       '\ue200filecite\ue202turn0file1\ue202L12\ue201', '\ue200memcite\ue201'):
            with self.subTest(marker=repr(marker)):
                self.assertEqual(self.render('证据' + marker + '。'), '证据。')

    def test_preserves_unknown_malformed_and_human_readable_pua_content(self):
        tokens = [cite('a meaningful human reference'), cite('turn0unknown0'),
                  cite('turn١search٢'),
                  cite('turn0search1', 'https://example.com/source'),
                  '\ue200cite\ue202turn0search0', '\ue200cite\ue202\ue201',
                  '\ue200filecite\ue202turn0file0\ue202L9-L2\ue201',
                  '\ue200filecite\ue202turn0search0\ue201', '\ue200memcite\ue202turn0file0\ue201',
                  '\ue200entity\ue202["organization","可读机构名称"]\ue201',
                  '\ue200url\ue202https://example.com/evidence\ue201',
                  '\ue200image_group\ue202{"query":"图片内容"}\ue201',
                  '\ue200map\ue202可读位置\ue201', '\ue200product\ue202物品名称\ue201']
        for token in tokens:
            with self.subTest(token=repr(token)):
                self.assertEqual(self.render(token), token)

    def test_unknown_pua_blocks_preserve_their_entire_contents(self):
        for block in ('\ue200unknown\ue202显示 <Cite ref="turn0search0"/> 原始内容\ue201',
                      '\ue200entity\ue202标签\n<Cite refs={["turn0search0"]}/>\ue201'):
            self.assertEqual(self.render(block), block)

    def test_preserves_malformed_tags_and_non_transport_references(self):
        for tag in ('<Cite ref="真实来源标题"/>', '<Cite ref="https://example.com"/>',
                    '<Cite refs={[]}/>', '<Cite refs={["turn0search1", "未知来源"]}/>',
                    '<Cite refs={["turn0search1",]}/>', '<Cite refs={"turn0search1"}/>',
                    '<Cite refs={["turn0search1"]}>', '<Cite refs={["turn0search1"]}',
                    '<Cite ref="turn0search1" title="这是例子"/>'):
            with self.subTest(tag=tag):
                self.assertEqual(self.render(tag), tag)

    def test_keeps_user_role_and_nonassistant_text_exact(self):
        body = '用户引用 <Cite refs={["turn0search0"]}/> 和 ' + cite('turn0search1')
        for role in ('user', 'document', 'system', 'unknown', 'tool'):
            self.assertEqual(readable_message_body(body, role), body)

    def test_protects_fenced_code_and_still_cleans_prose_after_closing_fence(self):
        token = '<Cite refs={["turn0search0"]}/>'
        for opener, closer in (('```jsx', '```'), ('~~~~text', '~~~~~'), ('   ```', '   ```')):
            block = opener + '\n' + token + '\n' + cite('turn0search1') + '\n' + closer
            self.assertEqual(self.render(block + '\n真实叙述' + token), block + '\n真实叙述')
        unfinished = '```jsx\n' + token
        self.assertEqual(self.render(unfinished), unfinished)

    def test_protects_inline_code_with_equal_delimiter_lengths_and_indented_code(self):
        token = cite('turn0search0')
        for code in ('`' + token + '`', '``内含`引用 ' + token + '``', '    ' + token,
                     '`尚未闭合的示例 ' + token):
            self.assertEqual(self.render(code), code)
        code = '`' + token + '`'
        self.assertEqual(self.render(code + '，正文' + token), code + '，正文')

    def test_protects_quoted_examples_and_script_pre_code_elements(self):
        token = '<Cite refs={["turn0search0"]}/>'
        for example in ('"' + token + '"', "'" + token + "'", '“' + token + '”', '「' + token + '」',
                        '> 示例：' + token, '<script>const source = ' + token + ';</script>',
                        '<pre>' + token + '</pre>', '<code>' + token + '</code>',
                        '<script>const unclosed = ' + token):
            with self.subTest(example=example):
                self.assertEqual(self.render(example), example)

    def test_preserves_real_links_urls_and_unrelated_text(self):
        token = cite('turn0search0')
        for original in ('[原始来源](https://example.com/a?x=1&y=2)',
                         '<a href="https://example.com">实际链接</a>',
                         '[引用示例' + token + '](https://example.com)',
                         '不是引用协议的 turn0search0 和 turn31view9 原样保留。',
                         '条件：仅当备份通过。\n\n否决理由：仍需复核。'):
            self.assertEqual(self.render(original), original)
        original = '[来源](https://example.com)' + token
        self.assertEqual(self.render(original), '[来源](https://example.com)')

    def test_removal_is_idempotent_and_preserves_original_input(self):
        original = '甲' + cite('turn0search0') + '。\n乙<Cite ref="turn12view3"/>。'
        result = self.render(original)
        self.assertEqual(result, '甲。\n乙。')
        self.assertEqual(self.render(result), result)
        self.assertIn('turn0search0', original)


if __name__ == '__main__':
    unittest.main()
