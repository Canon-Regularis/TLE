"""Text that members and other sites supply, made to show in Discord as typed.

Discord drops a backslash before any punctuation and shows the character, so
``escape`` puts one before each character that would format, link or mention.
Inside code there is no escaping: ``code`` and ``code_block`` choose fences
that the text can't close, and break mentions with a zero-width space, which
Discord still reads in code. Footers and author names aren't formatted, so
their text needs none of this.
"""

import re

# A bare URL, as Discord finds it: left whole, as a backslash in it would
# break the link.
_URL = r'https?://[^\s<]+[^<.,:;"\')\]\s]'
_SPECIAL = re.compile(rf'(?P<url>{_URL})|(?P<char>[\\*_~`|\[\]<>])')
# What formats a line where it starts: a heading or subtext (#, -#), a list
# (- or 1.) or a quote (>, escaped anywhere already).
_LINE_START = re.compile(r'^([ \t]*)([#-])|^([ \t]*\d+)(\.)', re.MULTILINE)
_BACKTICKS = re.compile('`+')
_ZERO_WIDTH_SPACE = '​'
# The start of a mention, channel, emoji, timestamp or slash command, which
# Discord reads even in code.
_TAG = re.compile(r'<(?=[@#:/]|a:|t:)')


def escape(text: str) -> str:
    """``text`` as Discord shows it in a message, embed title or field."""
    text = _SPECIAL.sub(lambda m: m['url'] or '\\' + m['char'], text)
    return _LINE_START.sub(
        lambda m: f'{m[1]}\\{m[2]}' if m[2] else f'{m[3]}\\{m[4]}', text
    )


def link_target(url: str) -> str:
    """``url`` as the target of a Markdown link, which ends at a ) or a space."""
    for char, code in (('(', '%28'), (')', '%29'), (' ', '%20'), ('<', '%3C')):
        url = url.replace(char, code)
    return url.replace('>', '%3E')


def link(text: str, url: str, *, limit: int | None = None) -> str:
    """A link to ``url`` that shows ``text``; ``text`` alone if the target is
    longer than ``limit``.
    """
    target = link_target(url)
    if limit is not None and len(target) > limit:
        return escape(text)
    return f'[{escape(text)}]({target})'


def code(text: str) -> str:
    """``text`` as inline code, backticks and all."""
    text = _TAG.sub('<' + _ZERO_WIDTH_SPACE, text) or ' '
    longest = max((len(run) for run in _BACKTICKS.findall(text)), default=0)
    fence = '`' * (longest + 1)
    # A space keeps a backtick at either end from joining the fence; Discord
    # drops a space between a fence and a backtick.
    before = ' ' if text[0] == '`' else ''
    after = ' ' if text[-1] == '`' else ''
    return f'{fence}{before}{text}{after}{fence}'


def code_block_text(text: str) -> str:
    """``text`` made safe to put between the fences of a code block."""
    text = re.sub('`(?=`)', '`' + _ZERO_WIDTH_SPACE, text)
    if text.endswith('`'):
        text += _ZERO_WIDTH_SPACE
    return _TAG.sub('<' + _ZERO_WIDTH_SPACE, text)


def code_block(text: str, language: str = '') -> str:
    """``text`` as a code block, highlighted as ``language``."""
    return f'```{language}\n{code_block_text(text)}\n```'
