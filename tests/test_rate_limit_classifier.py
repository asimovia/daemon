"""test_rate_limit_classifier.py — what counts as "the CLI ran out of quota".

The classifier's verdict is expensive: `rate-limited` pauses the whole
agent_type for 30 minutes and every later dispatch of it returns 503.
So the question it answers must be "did the provider send an error
envelope?", never "does this text mention rate limits?".

On 2026-09-16 the broad version answered the second question. An agent
asked which FREE Bitcoin API to use said "sin rate limit" and "backoff
2s/5s en 429" — the only way to answer that question — and the fleet
would have locked its agent type for half an hour. The real texts from
that conversation are the fixtures below.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daemon import Daemon  # noqa: E402
from pausemgr import PauseMixin  # noqa: E402


class _Classifier(PauseMixin):
    """Just the verdict — no project, no git, no pause side effects."""

    _RATE_LIMIT_PATTERNS = Daemon._RATE_LIMIT_PATTERNS
    _COMMIT_PATTERNS = Daemon._COMMIT_PATTERNS

    def _git_commit_exists(self, sha: str) -> bool:  # pragma: no cover - trivial
        return False


def _classify(text: str, exit_code: int = 0) -> str:
    return _Classifier()._classify_subagent_final(text, exit_code)


# ── the incident (charms-wallet, 2026-09-16) ───────────────────────────

ANSWER_ABOUT_RATE_LIMITS = (
    "**Maestro: cero dependencias.** No aparece en ningún fichero del repo.\n\n"
    "Hoy todo va por `explorer-wallet-service` (nuestro indexador) con failover\n"
    "a `mempool.space`.\n\n"
    "- **Primario**: `explorerWalletService` (RPC directo del nodo, sin rate limit).\n"
    "- `mempool-service.js` ya autolimita a 600ms entre peticiones con backoff\n"
    "  2s/5s en 429.\n"
)


def test_an_answer_about_rate_limits_is_not_a_rate_limit() -> None:
    assert _classify(ANSWER_ABOUT_RATE_LIMITS) == "no-commit"


def test_prose_naming_a_providers_free_tier_is_not_a_rate_limit() -> None:
    for text in (
        "El plan gratuito de mempool.space no publica un rate limit duro.",
        "Añadido backoff exponencial: reintenta en 2s y 5s cuando llega un 429.",
        "La Anthropic API tiene límites por minuto; lo documento en el README.",
        "He puesto un rate-limiter de 600ms entre peticiones.",
    ):
        assert _classify(text) == "no-commit", text


# ── the real thing still has to be caught ──────────────────────────────


def test_real_provider_envelopes_are_still_caught() -> None:
    for text in (
        "Claude AI usage limit reached|1789560000",
        "[muse error] API error 429 [request_id=5e4998f9]: Subscription quota "
        "exhausted. Your usage window resets at 2026-09-12T17:35:09Z. "
        "(rate_limit_error)",
        "HTTP 429 returned by the provider",
        "Your usage limit reached — try again after the window resets",
        "error: credits exhausted for this key",
        "The account is out of credits.",
    ):
        assert _classify(text) == "rate-limited", text


def test_a_rate_limit_outranks_a_non_zero_exit() -> None:
    """A CLI that dies ON the quota exits non-zero; the quota verdict has
    to win, or the architect retries a wall."""
    assert _classify("Claude AI usage limit reached|1789560000", 1) == "rate-limited"


def test_a_plain_crash_is_still_an_error() -> None:
    assert _classify("Traceback: boom", 1) == "error"


class _RealShas(_Classifier):
    def _git_commit_exists(self, sha: str) -> bool:
        return sha in {"32ac6cd", "2e3c020", "b03ae1f"}


def test_a_backticked_commit_is_success_not_no_commit() -> None:
    """acme, 2026-09-28: every final read "shipped in commit `32ac6cd`" and
    every one was classified no-commit."""
    c = _RealShas()
    assert (
        c._classify_subagent_final(
            "#LC1 done — shipped in commit `32ac6cd`, pushed.", 0
        )
        == "success"
    )
    assert c._classify_subagent_final("Commits '2e3c020' and more", 0) == "success"
    assert c._classify_subagent_final("commit: b03ae1f", 0) == "success"
    assert c._classify_subagent_final("in commit `deadbee` (made up)", 0) == "no-commit"
    assert c._classify_subagent_final("nothing committed this turn", 0) == "no-commit"
