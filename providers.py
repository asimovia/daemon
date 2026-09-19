"""providers.py — LLM provider registry for the claude-code client
(initiative `multi-provider-agents`, MPV1).

A "provider" is the backend a `claude-code` turn talks to. Claude Code
speaks the Anthropic Messages API, and it will speak it against ANY
compatible endpoint if the environment points it there — so switching
provider is a pure ENV change at `subprocess.Popen(env=…)` time, applied
PER INSTANCE:

    ANTHROPIC_BASE_URL          the provider's Anthropic-compatible endpoint
    ANTHROPIC_AUTH_TOKEN        the provider's API key (bearer)
    ANTHROPIC_MODEL             the model id (also passed via --model)
    ANTHROPIC_SMALL_FAST_MODEL  the light model for background tasks

- `anthropic` (DEFAULT): native login/config — NO base-url / token
  override. We still SCRUB any stray `ANTHROPIC_BASE_URL`/
  `ANTHROPIC_AUTH_TOKEN` inherited from the daemon's own shell so an
  Anthropic turn can never leak onto a custom endpoint (and vice versa).
- `zai`: GLM models via ZAI's Anthropic-compatible endpoint. Base-url +
  key come from the machine-global config (`providersvc.resolve_provider`),
  NEVER hardcoded here (the plan/URL can change).

This is ORTHOGONAL to `client` (the CLI binary) and to `model`/`effort`.
It is meaningful only for `client == claude-code`; other clients ignore
it. Adding a provider is one `PROVIDERS` entry — no plumbing changes.

Pure module: no daemon/globalledger imports (so it bundles before
team.py, which imports `known_provider_ids`, and stays trivially
testable). The resolved secrets are passed IN by the caller.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

DEFAULT_PROVIDER = "anthropic"

# The Anthropic-family env vars claude-code reads to pick its endpoint /
# credentials. We manage ALL of them per launch so a value inherited from
# the daemon's own environment can never silently route a turn to the
# wrong backend. `ANTHROPIC_API_KEY` is scrubbed only on the custom path
# (see build_launch_env) — on the anthropic path we leave it intact so an
# operator relying on a key-based native login keeps working.
_CROSS_KEYS = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN")
# Model-routing vars claude-code reads alongside ANTHROPIC_MODEL. Meta's
# own setup guide (DM-CLI-13) exports ANTHROPIC_MODEL plus all three
# ANTHROPIC_DEFAULT_*_MODEL pointing at the SAME Muse id — without them
# the CLI's internal alias resolution (opus/sonnet/haiku, background
# tasks) falls back to Anthropic model names on a Meta endpoint.
_DEFAULT_MODEL_KEYS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
)

# ZAI's Anthropic-compatible base URL. This is only the FROM-SCRATCH
# default seeded into the config; the live value is always read back from
# the machine-global config so the operator can change it per plan.
ZAI_DEFAULT_BASE_URL = "https://api.z.ai/api/anthropic"
ZAI_DEFAULT_SMALL_MODEL = "glm-4.5-air"

# Meta's Model API speaks BOTH protocols on one base url: the Anthropic
# Messages surface at `/v1/messages` and an OpenAI-shaped one at
# `/v1/models`. Probed unauthenticated on 2026-09-18 — `/v1/messages`
# answers with the Anthropic error envelope
# (`{"error":{"type":"authentication_error"},"type":"error"}`), which is
# what makes claude-code able to talk to it at all.
#
# Base URL WITHOUT the `/v1` suffix — this is what Meta's own docs tell
# the operator to export (`ANTHROPIC_BASE_URL="https://api.meta.ai"`,
# DM-CLI-13): claude-code appends the versioned path itself, exactly
# like the native `https://api.anthropic.com` and ZAI's
# `https://api.z.ai/api/anthropic` (both suffix-free). With `/v1`
# appended the CLI requested `/v1/v1/messages` and every turn 404d.
# (The Muse CLI's `~/.config/muse/auth.json` records an `api_base_url`
# WITH `/v1` — that is the CLI's own convention, NOT claude-code's.)
META_DEFAULT_BASE_URL = "https://api.meta.ai"
# Verified present in the Muse CLI's own catalog (clidrivers/muse.py);
# 1.1 appears in Meta's docs but not in the CLI, so it is not offered.
META_DEFAULT_SMALL_MODEL = "muse-spark-1.2"


# id → static metadata. `models` mirrors the cockpit's lib/models.ts
# PROVIDER_CATALOG (both sides read a static catalog; upstream model
# lists are not fetched live — updated via normal version bumps).
PROVIDERS: Dict[str, Dict[str, Any]] = {
    "anthropic": {
        "id": "anthropic",
        "label": "Anthropic",
        "requires_key": False,
        "default_base_url": "",
        "default_small_model": "",
        "models": [
            {"id": "opus", "label": "Opus (latest)"},
            {"id": "sonnet", "label": "Sonnet (latest)"},
            {"id": "haiku", "label": "Haiku (latest)"},
            # Claude 5 family, pinned. (Until 2026-09-12 there was no
            # `fable` ALIAS, so the flagship was only reachable as a pinned
            # id — which is why its absence here silently capped every
            # member at Opus 4.8. Local `claude --help` now lists
            # fable/opus/sonnet aliases; both paths are offered.)
            # Verified on this machine 2026-09-10 with a real
            # `claude -p --model <id>` turn, not read off a docs page:
            # `claude-fable-5-1` answers on claude-code 2.1.267 and 400s on
            # 2.1.212 ("version 2.1.251 or newer is required"), and
            # `claude-fable-5.1` (with a dot) does not exist at all.
            # Refresh 2026-09-12 (DM-CLI-12): `fable` alias + `claude-opus-5`.
            {"id": "fable", "label": "Fable (latest)"},
            {"id": "claude-fable-5-1", "label": "Fable 5.1"},
            {"id": "claude-fable-5", "label": "Fable 5"},
            {"id": "claude-opus-5", "label": "Opus 5"},
            {"id": "claude-opus-4-8", "label": "Opus 4.8"},
            {"id": "claude-sonnet-5", "label": "Sonnet 5"},
            {"id": "auto", "label": "Auto"},
        ],
    },
    "meta": {
        "id": "meta",
        "label": "Meta (Muse Spark API)",
        "requires_key": True,
        "default_base_url": META_DEFAULT_BASE_URL,
        "default_small_model": META_DEFAULT_SMALL_MODEL,
        # DM-CLI-13 — Muse reached this cluster as a CLI first (`clidrivers/
        # muse.py`), which means a machine without the `muse` binary could
        # not use Muse at all, however good its API key was. It is also a
        # plain Anthropic-compatible endpoint, so it is a PROVIDER too: the
        # same key, no install, claude-code pointed at Meta. Labels mirror
        # the CLI catalog verbatim — "contributor" is Meta's content-use
        # distinction and the operator must see it before picking.
        "models": [
            {"id": "muse-spark-1.3", "label": "Muse Spark 1.3"},
            {
                "id": "muse-spark-1.3-contributor",
                "label": "Muse Spark 1.3 Contributor (content may improve Meta products)",
            },
            {"id": "muse-spark-1.2", "label": "Muse Spark 1.2"},
            {
                "id": "muse-spark-1.2-contributor",
                "label": "Muse Spark 1.2 Contributor (content may improve Meta products)",
            },
        ],
    },
    "zai": {
        "id": "zai",
        "label": "ZAI (GLM)",
        "requires_key": True,
        "default_base_url": ZAI_DEFAULT_BASE_URL,
        "default_small_model": ZAI_DEFAULT_SMALL_MODEL,
        # Refresh 2026-09-12 (DM-CLI-12): GLM 5.x added — 5.3 newest on
        # the Coding Plan (multi-source), 5.2/5.1 + 5-turbo corroborated
        # on the Anthropic-compatible endpoint; 4.7 is the plan default
        # since Dec 2025. 4.6 + 4.5-air KEPT (still served; 4.5-air stays
        # the small/fast default below).
        "models": [
            {"id": "glm-5.3", "label": "GLM-5.3"},
            {"id": "glm-5.2", "label": "GLM-5.2"},
            {"id": "glm-5.1", "label": "GLM-5.1"},
            {"id": "glm-5-turbo", "label": "GLM-5 Turbo"},
            {"id": "glm-4.7", "label": "GLM-4.7"},
            {"id": "glm-4.6", "label": "GLM-4.6"},
            {"id": "glm-4.5-air", "label": "GLM-4.5 Air"},
        ],
    },
}


def known_provider_ids() -> List[str]:
    return sorted(PROVIDERS.keys())


# A provider and a CLIENT can be the same vendor behind the same bearer —
# Meta's key authenticates both the `muse` CLI and the `meta` endpoint. The
# operator stores ONE key; whichever slot they happened to fill, both work.
# Without this the Config screen would silently demand the same secret
# twice, and the second omission looks exactly like "Muse doesn't work".
PROVIDER_KEY_ALIASES: Dict[str, str] = {"meta": "muse"}


def key_alias_for(slot_id: Optional[str]) -> Optional[str]:
    """The other slot whose stored key authenticates this one, in EITHER
    direction: `meta` ↔ `muse`. Whichever box the operator filled, the
    other one is satisfied too."""
    sid = str(slot_id or "").strip().lower()
    if sid in PROVIDER_KEY_ALIASES:
        return PROVIDER_KEY_ALIASES[sid]
    for provider_id, client_id in PROVIDER_KEY_ALIASES.items():
        if client_id == sid:
            return provider_id
    return None


# ── client-level API keys (follow-up, same initiative) ──────────────────
#
# Codex and Gemini are not "providers" of claude-code — they ARE the
# client, each talking only to its own vendor's API. There is no base-url
# swap here, just an optional daemon-managed API key so headless agents
# don't depend on an interactive `codex login` / `gcloud auth` having
# already happened in that shell. Absent a stored key, the client's own
# native login/env keeps working exactly as before (zero behavior change).
# Reuses the SAME chmod-0600 store as providers (providersvc.ProviderKeyStore
# is generic over any id) — shown alongside Anthropic/ZAI in one "Providers"
# list in Config → General settings so the operator has ONE place for every
# daemon-managed AI credential (capped at a handful, not a sprawling list).
CLIENT_KEY_SPECS: Dict[str, Dict[str, Any]] = {
    "muse": {"id": "muse", "label": "Muse Code (Meta)", "env_var": "META_API_KEY"},
    "codex": {
        "id": "codex",
        "label": "Codex (OpenAI)",
        "env_var": "OPENAI_API_KEY",
    },
    "gemini": {
        "id": "gemini",
        "label": "Gemini (Google)",
        "env_var": "GEMINI_API_KEY",
    },
}


def known_client_key_ids() -> List[str]:
    return sorted(CLIENT_KEY_SPECS.keys())


def provider_for(provider_id: Optional[str]) -> Dict[str, Any]:
    """Metadata dict for a provider id; unknown/absent → anthropic (so a
    stale member file or a provider from a future daemon degrades safely
    to native Anthropic instead of crashing a spawn)."""
    if not provider_id:
        return PROVIDERS[DEFAULT_PROVIDER]
    return PROVIDERS.get(str(provider_id).strip().lower(), PROVIDERS[DEFAULT_PROVIDER])


def provider_models(provider_id: Optional[str]) -> List[Dict[str, Any]]:
    return list(provider_for(provider_id).get("models") or [])


def build_launch_env(
    base_env: Dict[str, str],
    provider_id: Optional[str],
    *,
    resolved: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Return a NEW env dict for `subprocess.Popen(env=…)`.

    The contract (security-critical, tested in tests/test_providers.py):

      1. ALWAYS start from a COPY of `base_env` and REMOVE the
         cross-provider keys (`ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`)
         so a value from the daemon's own shell can never leak a session
         onto the wrong endpoint — in EITHER direction.
      2. `anthropic` (default / unknown): return the scrubbed env AS-IS
         (native login/config). Also drop `ANTHROPIC_MODEL` /
         `ANTHROPIC_SMALL_FAST_MODEL` so a stray override from a
         previously-ZAI-configured shell doesn't bleed in.
      3. non-anthropic: overlay `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN`
         / `ANTHROPIC_MODEL` / `ANTHROPIC_SMALL_FAST_MODEL` from `resolved`
         ({base_url, auth_token, model, small_fast_model}); also drop
         `ANTHROPIC_API_KEY` so only the provider's token authenticates.

    Never mutates `base_env`. `resolved` is provided by the caller
    (providersvc.resolve_provider, augmented with the per-turn model).
    """
    env = dict(base_env)
    for k in _CROSS_KEYS:
        env.pop(k, None)

    pid = str(provider_id or DEFAULT_PROVIDER).strip().lower()
    if pid not in PROVIDERS or pid == DEFAULT_PROVIDER:
        # Native Anthropic — a clean slate. Drop model overrides too.
        for k in _DEFAULT_MODEL_KEYS:
            env.pop(k, None)
        return env

    resolved = resolved or {}
    base_url = str(resolved.get("base_url") or "").strip()
    token = str(resolved.get("auth_token") or "").strip()
    model = str(resolved.get("model") or "").strip()
    small = str(resolved.get("small_fast_model") or "").strip()

    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    if token:
        env["ANTHROPIC_AUTH_TOKEN"] = token
    if model:
        env["ANTHROPIC_MODEL"] = model
        # Meta's setup guide pins all three tier defaults to the same
        # model id; harmless for ZAI, required for Meta alias resolution.
        env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = model
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = model
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = model
    if small:
        env["ANTHROPIC_SMALL_FAST_MODEL"] = small
    # A custom-endpoint provider authenticates with AUTH_TOKEN — a
    # lingering ANTHROPIC_API_KEY (used by the daemon's own /team/draft
    # call) would confuse the CLI's credential precedence. Drop it.
    env.pop("ANTHROPIC_API_KEY", None)
    return env
