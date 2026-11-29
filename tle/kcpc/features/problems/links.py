"""Links in the weekly problem's posts and replies, and how long they may be."""

from tle.util import markdown

# The longest link that a message shows as a link, rather than as its text
# alone: ten weeks of /weekly history, or a field of a reply, stay within
# Discord's limits with links this long. Admins' links are no longer.
LINK_LIMIT = 300


def link(text: str, url: str) -> str:
    """A link to ``url`` that shows ``text``; ``text`` alone if the link is too
    long (see ``fits``).
    """
    return markdown.link(text, url, limit=LINK_LIMIT)


def fits(url: str) -> bool:
    """Whether ``link`` shows ``url`` as a link: at most ``LINK_LIMIT``
    characters long, as written in the link.
    """
    return len(markdown.link_target(url)) <= LINK_LIMIT
