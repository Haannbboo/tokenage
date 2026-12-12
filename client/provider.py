"""The ``report_base_url`` switch in ``client.yaml``.

The agy and mcode hooks read it on every cold start, so PyYAML is imported only
when the file mentions the switch.
"""

from __future__ import annotations

from client.paths import client_config_path

_FALSE = frozenset({"false", "no", "off", "0"})  # YAML 1.1 false, any case


def report_base_url() -> bool:
    """Whether a public base-URL host may be sent.

    This governs the host only, never a provider name the user declared in
    their agent config. True when the file is absent or never names the
    switch; only a top-level false turns it off (also quoted ``"false"`` and
    ``0``). A file that exists but cannot be read or parsed fails closed: the
    host is not sent.
    """
    try:
        text = client_config_path().read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return True
    except (OSError, UnicodeError):
        return False
    if "report_base_url" not in text:
        return True
    try:
        import yaml

        data = yaml.safe_load(text)
    except Exception:  # No PyYAML, invalid YAML, deep nesting: fail closed.
        return False
    if not isinstance(data, dict):
        return False
    value = data.get("report_base_url")
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE
    return not (isinstance(value, int | float) and value == 0)  # False is 0 too.
