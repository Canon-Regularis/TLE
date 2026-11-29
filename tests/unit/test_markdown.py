"""Tests for tle.util.markdown, against a model of how Discord reads text.

The model is stricter than Discord: any formatting character that isn't
escaped counts as formatting, whether or not a pair would form.
"""

import re

import pytest

from tle.util.markdown import code, code_block, code_block_text, escape, link

# Texts that would format, link, mention or break out of code.
HOSTILE = [
    'plain',
    '**bold** *it* __under__ _it_ ~~gone~~ ||spoiler||',
    'a `code` b',
    '```py\nprint(1)\n```',
    '````',
    '`',
    '`start',
    'end`',
    '[a link](https://example.com)',
    '<@123456789012345678> <@!1> <@&2> <#3> <:emoji:4> <a:e:5> <t:6:R> </cmd:7>',
    '@everyone @here',
    '# heading\n## two\n-# small',
    '> quote\n>>> rest',
    '- item\n  * item\n1. first\n 12. twelfth',
    'mid-line - and 3.5 and # are text',
    'back\\slash \\* and \\\\',
    'tab\tnewline\nemoji 😀 and 名前',
    '$x^2$ and 50% & <b>tag</b>',
]
URL = 'https://codeforces.com/profile/a_b*c'
PUNCTUATION = set('!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~')
FORMATTING = set('*_~`|[]<>')
URL_PATTERN = re.compile(r'https?://[^\s<]+[^<.,:;"\')\]\s]')
LINE_START = re.compile(r'[ \t]*(?:[#\->]|\d+\.)')


def shown(text: str) -> str:
    """``text`` as the model shows it; AssertionError if anything would format."""
    out = []
    i = 0
    line_start = True
    while i < len(text):
        if line_start:
            start = LINE_START.match(text, i)
            assert start is None, f'a line starts with {start[0]!r} in {text!r}'
        url = URL_PATTERN.match(text, i)
        if url and (i == 0 or not text[i - 1].isalnum()):
            out.append(url[0])
            i = url.end()
        elif text[i] == '\\' and i + 1 < len(text) and text[i + 1] in PUNCTUATION:
            out.append(text[i + 1])
            i += 2
        else:
            assert text[i] not in FORMATTING, f'{text[i]!r} formats in {text!r}'
            out.append(text[i])
            i += 1
        line_start = out[-1] == '\n'
    return ''.join(out)


def shown_as_code(text: str) -> str:
    """Inline code as Discord reads it: one span, without the space it drops
    next to each fence. Discord ends a span at the first fence that can.
    """
    span = re.match(r'(`+)([\s\S]*?[^`])\1(?!`)', text)
    assert span is not None and span.end() == len(text), f'{text!r} is not one span'
    content = re.sub(r'^ (?= *`)|(` *) $', r'\1', span[2])
    return content.replace('​', '')


def shown_as_block(text: str) -> tuple[str, str]:
    """A code block as Discord reads it: its language and its text. Discord
    ends a block at the first fence after its text.
    """
    block = re.match(r'```(?:([a-z0-9_+\-.#]+?)\n)?\n*([^\n][\s\S]*?)\n*```', text)
    assert block is not None and block.end() == len(text), f'{text!r} is not a block'
    return block[1] or '', block[2].replace('​', '')


@pytest.mark.parametrize('text', HOSTILE)
def test_escaped_text_shows_as_typed(text: str) -> None:
    assert shown(escape(text)) == text


@pytest.mark.parametrize(
    'text', [URL, f'see {URL}, then', f'{URL}\n- {URL}', 'http://a.b/(x)_y']
)
def test_a_bare_url_stays_a_link(text: str) -> None:
    escaped = escape(text)

    assert shown(escaped) == text
    for url in URL_PATTERN.findall(text):
        assert url in escaped


@pytest.mark.parametrize('text', HOSTILE)
def test_a_link_shows_its_text_as_typed(text: str) -> None:
    linked = link(text, 'https://example.com/a (b)<c>')

    found = re.fullmatch(r'\[(.*)\]\((\S+)\)', linked, re.DOTALL)
    assert found is not None
    assert shown(found[1]) == text
    assert found[2] == 'https://example.com/a%20%28b%29%3Cc%3E'


def test_a_link_too_long_to_show_is_its_text_alone() -> None:
    assert link('a_b', 'https://example.com/' + 'x' * 100, limit=50) == r'a\_b'
    assert link('a_b', 'https://e.com', limit=13) == r'[a\_b](https://e.com)'


@pytest.mark.parametrize('text', [*HOSTILE, '', ' ', ' x ', '`` ` ``'])
def test_inline_code_shows_backticks_as_typed(text: str) -> None:
    assert shown_as_code(code(text)) == (text or ' ')


@pytest.mark.parametrize('text', HOSTILE)
@pytest.mark.parametrize('language', ['', 'ansi', 'yaml'])
def test_a_code_block_shows_its_text_as_typed(text: str, language: str) -> None:
    assert shown_as_block(code_block(text, language)) == (language, text)


@pytest.mark.parametrize('text', ['```', 'a``b', 'x`', '``````'])
def test_text_in_a_code_block_cannot_close_it(text: str) -> None:
    safe = code_block_text(text)

    assert '``' not in safe
    assert not safe.endswith('`')
    assert safe.replace('​', '') == text


@pytest.mark.parametrize('show', [code, code_block_text])
def test_a_mention_in_code_is_broken_so_it_pings_nobody(show: object) -> None:
    assert callable(show)
    shown_text = show('<@123456789012345678> and <#1>')

    assert '<@' not in shown_text
    assert '<#' not in shown_text
    # Placeholders, as in usage texts, stay as they are.
    assert show(';plot <handle> a < b') == ';plot <handle> a < b'.join(
        ['`', '`'] if show is code else ['', '']
    )
