"""Say which parts of a weave do not have a closed surface, and what that means for the print.

Every layer of a closed part comes out closed. Without a closed surface there is
no telling what is inside, so layers can come out with gaps or too large.
"""

from __future__ import annotations

import re

from layerloom.tokens import PAT_TAG_RE

LOG_MARK = "[open surface] "  # Starts one line of the weave's log for each such part.

_ID_TAG_RE = re.compile(r"__ID_[A-Za-z0-9\-]+__")
_COPY_SUFFIX_RE = re.compile(r"__(?:(?!__).)+_\d+__inst_\d{3,}$")  # Tells apart parts that share a name.


def open_parts_in_log(log: str | None) -> list[str]:
    """The labels of the parts that a weave marked in its log."""
    return [line[len(LOG_MARK):] for line in (log or "").splitlines() if line.startswith(LOG_MARK)]


def open_parts_warning(labels: list[str]) -> str:
    """One message about all these parts. It names the first few; the log has every one."""
    names = [f"“{name}”" for name in dict.fromkeys(map(_plain_name, labels))]
    if len(names) > 4:
        names[3:] = [f"{len(names) - 3} more"]
    *first, last = names
    listed = f"{', '.join(first)} and {last}" if first else last
    parts, their = ("1 part does", "its") if len(labels) == 1 else (f"{len(labels)} parts do", "their")
    return (f"{parts} not have a closed surface: {listed}. "
            f"Some of {their} layers may print with gaps or extra material. "
            "For a better print, repair the model first, for example in a CAD program, then weave it again.")


def _plain_name(label: str) -> str:
    """A part's name without what LayerLoom adds to it, cut in the middle if it is very long."""
    name = _COPY_SUFFIX_RE.sub("", PAT_TAG_RE.sub("", _ID_TAG_RE.sub("", label))).strip(" _") or "unnamed part"
    return name if len(name) <= 40 else f"{name[:24]}…{name[-15:]}"
