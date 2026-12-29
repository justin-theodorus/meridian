"""Fill the markers in the documents.

`<!-- name -->old<!-- /name -->` becomes `<!-- name -->new<!-- /name -->`. GitHub hides the markers.
"""

import re
from collections.abc import Mapping

_MARKED = re.compile(r"<!-- ([a-z][a-z0-9.-]*) -->(.*?)<!-- /\1 -->", re.DOTALL)
_OPENING = re.compile(r"<!-- /?([a-z][a-z0-9.-]*) -->")
# A comment that begins a line, a list item or a quote starts an HTML block, in which GitHub shows
# Markdown as it is written.
_BEGINS_A_BLOCK = re.compile(r"[\s>*+-]*(\d+\.\s*)?")


def fill(text: str, facts: Mapping[str, str]) -> str:
    """Return the document with every marked place up to date."""

    def replacement(match: re.Match[str]) -> str:
        name = match[1]
        if name not in facts:
            raise ValueError(f"no result is named {name}")
        value = facts[name]
        line = text[text.rfind("\n", 0, match.start()) + 1 : match.start()]
        if "\n" not in value and _BEGINS_A_BLOCK.fullmatch(line):
            raise ValueError(f"the marker {name} must not begin a line")
        return f"<!-- {name} -->{value}<!-- /{name} -->"

    if unpaired := _OPENING.findall(_MARKED.sub("", text)):
        raise ValueError(f"unpaired markers: {', '.join(unpaired)}")
    return _MARKED.sub(replacement, text)
