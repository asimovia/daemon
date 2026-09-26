"""agent_prompts — THE agent role. One, not eight.

GA-2 (`generic-agents`, 2026-09-26). This registry used to hold eight
prompt fragments — `custom`, `deploy`, `db`, `testing`, `audit`, `docs`,
`review`, `roadmap-architect` — selected by a conv's `agent_type`. That
was a SECOND axis of specialisation running in parallel to the team
roster, saying the same kind of thing in a different place: a project
could have a `deployer` member AND a `deploy` agent_type, with two
different ideas of what deploying means and no way for the operator to
see either.

It was also dead in practice. Nothing in the cockpit lets you choose an
agent_type; every conv is born `custom`. The seven specialised fragments
were reachable only by hand-crafting a dispatch body.

So there is one role now, and what makes an agent specialised is the two
things the operator actually controls:

  * the PROMPT on its team card — prose they wrote;
  * the CONTEXT slice that card names — which branches of the knowledge
    tree get pinned into its briefing (GA-4).

`agent_type` survives as an inert tag on a conv (the rail colours by it,
old sidecars carry it), but nothing in the prompt layer branches on it
any more. The two system roles are recognised by their MEMBER ID —
`architect` and `orchestrator` — which is the axis the operator can
actually see and edit.

Bundler note: bundle.py inlines the fragment files (sorted) then this
__init__ LAST; the `from .X import AP_X` line is stripped (the name
already lives in the flat bundle namespace). prompts.py still does
`from agent_prompts import AGENT_PROMPTS` unchanged."""

from __future__ import annotations

from typing import Dict

from ._custom import AP_CUSTOM

#: Kept as a dict, keyed by the one role, because `prompts.py` and a
#: handful of callers still look roles up by name and an older conv
#: sidecar can still carry `agent_type: deploy`. Every lookup falls back
#: to this entry, so an unknown type resolves to the generic agent rather
#: than to nothing.
AGENT_PROMPTS: Dict[str, Dict[str, str]] = {
    "custom": AP_CUSTOM,
}
