"""The ``report_base_url`` switch in ``client.yaml``.

Standard library only: the agy and mcode hooks read it on every cold start.
"""

from __future__ import annotations

import re

from client.paths import client_config_path

# ponytail: a top-level line match, not a YAML parser; the key is a plain bool.
_SWITCH = re.compile(r"""(?m)^(["']?)report_base_url\1[ \t]*:[ \t]*([^\s#]*)""")
_FALSE = frozenset({"false", "no", "off", "0"})  # YAML 1.1 false, any case


def report_base_url() -> bool:
    """Whether a public base-URL host may be sent. True when the file or the key
    is absent or unreadable; only a YAML false turns it off."""
    try:
        text = client_config_path().read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return True
    match = _SWITCH.search(text)
    return not (match and match.group(2).strip("\"'").lower() in _FALSE)
