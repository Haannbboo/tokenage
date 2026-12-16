"""Trae CLI uses the Codex TOML exporter and SessionStart hook format."""

from functools import partial

from client.agents import codex

LABEL = "Trae CLI"
_AGENT = codex.Agent("traex", LABEL, "traex")

configure = partial(codex.configure, agent=_AGENT)
disable = partial(codex.disable, agent=_AGENT)
reconcile_endpoint = partial(codex.reconcile_endpoint, agent=_AGENT)
refresh_provider = partial(codex.refresh_provider, agent=_AGENT)
