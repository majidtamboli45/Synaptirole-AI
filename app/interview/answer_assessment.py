"""Heuristic answer assessment (Phase 7, first half).

Pure and deterministic: no model call, so it runs in microseconds and can sit on
the answer-submit path without adding to the candidate's wait. The weak/strong
thresholds live in :mod:`app.config` because they are a product decision rather
than a technical one -- see ``CP_ASSESS_WEAK_BELOW`` and
``CP_ASSESS_STRONG_AT_OR_ABOVE``.

``AnswerAssessment.uncertain`` marks the answers a second, LLM-based opinion is
actually worth spending 20-60 s on. That is what
:func:`app.llm.answer_evaluator.evaluate_answer` is for; it stays unused until
``CP_ASSESS_LLM_ENABLED`` is set, because an unconditional second call per
answer would dominate the interview's wall time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app import config
from app.utils import get_logger

logger = get_logger("answer_assessment")

WORD_RE = re.compile(r"[a-z0-9+#.]+")
NUMBER_RE = re.compile(r"\d")
SENTENCE_RE = re.compile(r"[.!?]+")

# Non-answers. Matched case-insensitively against the whole answer.
HEDGE_RE = re.compile(
    r"\b(?:i (?:don'?t|do not|didn'?t|can'?t|cannot) know"
    r"|no idea"
    r"|i (?:don'?t|do not|didn'?t) (?:really )?(?:know|remember|recall)"
    r"|(?:i'?m|i am) not (?:sure|familiar|aware|comfortable)"
    r"|i (?:guess|suppose|think so)"
    r"|i don'?t think so"
    r"|not really"
    r"|probably"
    r"|i haven'?t"
    r"|sorry)\b",
    re.IGNORECASE,
)

# Concrete experience or explicit reasoning. These are what separate an answer
# that demonstrates skill from one that recites a definition.
STRUCTURE_RE = re.compile(
    r"\b(?:for (?:example|instance)"
    r"|in my experience"
    r"|in my (?:previous|last|current) (?:role|job|project)"
    r"|i chose"
    r"|i decided"
    r"|we (?:built|decided|migrated|refactored|shipped|introduced|adopted)"
    r"|the (?:reason|trade-?off|downside|advantage|risk)"
    r"|because"
    r"|so that"
    r"|instead of"
    r"|rather than"
    r"|i would (?:use|choose|prefer|start)\b)",
    re.IGNORECASE,
)

# Component weights. They sum to 100 so the composite is already a 0-100 score.
W_LENGTH = 20
W_SKILLS = 30
W_CONCRETE = 15
W_REASONED = 20
W_CONFIDENT = 15

# An answer longer than this is not automatically better; past this point extra
# words add nothing to the score and the candidate is probably rambling.
RAMP_WORDS = 60


@dataclass
class AnswerAssessment:
    """The outcome of a heuristic assessment."""

    score: int = 0
    band: str = "weak"
    uncertain: bool = False
    word_count: int = 0
    skill_coverage: float = 0.0
    signals: list[str] = field(default_factory=list)
    covered_skills: list[str] = field(default_factory=list)
    missing_skills: list[str] = field(default_factory=list)

    @property
    def is_weak(self) -> bool:
        return self.band == "weak"

    @property
    def is_strong(self) -> bool:
        return self.band == "strong"

    def as_dict(self) -> dict:
        return {
            "score": self.score,
            "band": self.band,
            "uncertain": self.uncertain,
            "word_count": self.word_count,
            "skill_coverage": round(self.skill_coverage, 3),
            "signals": list(self.signals),
            "covered_skills": list(self.covered_skills),
            "missing_skills": list(self.missing_skills),
        }


def _norm_tokens(text: str) -> set[str]:
    return set(WORD_RE.findall(text.lower()))


def _mentioned(skill: str, tokens: set[str]) -> bool:
    """True when the answer refers to the skill.

    Single-token skills match directly; multi-word skills such as
    "machine learning" need every part present.
    """
    parts = [p for p in WORD_RE.findall(skill.lower()) if p]
    if not parts:
        return False
    if len(parts) == 1:
        return parts[0] in tokens
    return all(p in tokens for p in parts)


def _band(score: int) -> str:
    if score >= config.ASSESS_STRONG_AT_OR_ABOVE:
        return "strong"
    if score < config.ASSESS_WEAK_BELOW:
        return "weak"
    return "ok"


def assess_answer(question: str, answer: str, expected_skills: list[str] | None = None) -> AnswerAssessment:
    """Score an answer without a model call.

    ``expected_skills`` is the JD skill list the question was drawn from; when it
    is empty the skill component drops out and the remaining components are
    re-weighted so the score stays comparable across questions.
    """
    text = (answer or "").strip()
    if not text:
        return AnswerAssessment(
            score=0,
            band="weak",
            uncertain=False,
            signals=["no answer given"],
        )

    tokens = _norm_tokens(text)
    words = WORD_RE.findall(text.lower())
    word_count = len(words)
    signals: list[str] = []

    length_ratio = min(1.0, word_count / float(max(1, config.ASSESS_MIN_WORDS)))
    too_short = word_count < config.ASSESS_MIN_WORDS
    if word_count >= config.ASSESS_STRONG_MIN_WORDS:
        signals.append(f"substantial length ({word_count} words)")
    elif too_short:
        signals.append(f"too short to assess ({word_count} words)")

    skills = [s for s in (expected_skills or []) if s]
    covered = [s for s in skills if _mentioned(s, tokens)]
    missing = [s for s in skills if not _mentioned(s, tokens)]
    coverage = (len(covered) / len(skills)) if skills else 0.0
    if skills:
        if not covered:
            signals.append("no expected skill referenced")
        elif missing:
            signals.append(
                f"covered {len(covered)}/{len(skills)} expected skills"
            )
        else:
            signals.append(f"covered all {len(skills)} expected skills")

    concrete = bool(NUMBER_RE.search(text)) or len(SENTENCE_RE.findall(text)) >= 3
    if concrete:
        signals.append("concrete detail (figures or multiple statements)")

    # A single marker is not demonstrated reasoning: "in my last role" inside a
    # ten-word sentence shows experience was mentioned, not explained.
    reasoned = bool(STRUCTURE_RE.search(text)) and not too_short
    if reasoned:
        signals.append("reasoning or prior-experience markers present")
    elif too_short:
        signals.append("no room to demonstrate reasoning at this length")

    hedges = len(HEDGE_RE.findall(text))
    confident = hedges == 0
    if hedges:
        signals.append(f"{hedges} hedging/non-answer marker(s)")

    components = [
        (W_LENGTH, length_ratio),
        (W_CONCRETE, 1.0 if concrete else 0.0),
        (W_REASONED, 1.0 if reasoned else 0.0),
        (W_CONFIDENT, 1.0 if confident else 0.0),
    ]
    if skills:
        components.append((W_SKILLS, coverage))
    else:
        components.append((W_SKILLS, length_ratio if word_count >= RAMP_WORDS else 0.0))

    score = int(round(sum(weight * value for weight, value in components)))
    score = max(0, min(100, score))

    # An answer below the minimum word count cannot be called strong, however
    # many skill names it drops in. Without this a ten-word "yes I have used
    # Kubernetes" reaches the strong band on name-dropping alone, and the
    # verdict contradicts its own "too short to assess" signal.
    if too_short:
        score = min(score, config.ASSESS_STRONG_AT_OR_ABOVE - 1)

    band = _band(score)

    margin = max(0, config.ASSESS_LLM_UNCERTAIN_MARGIN)
    near_band_edge = (
        config.ASSESS_WEAK_BELOW <= score < config.ASSESS_WEAK_BELOW + margin
        or config.ASSESS_STRONG_AT_OR_ABOVE - margin <= score < config.ASSESS_STRONG_AT_OR_ABOVE
    )
    conflicting = reasoned and not confident
    # A thin answer is exactly the one a second opinion is worth, so it is
    # always flagged for review rather than trusted at face value.
    uncertain = too_short or near_band_edge or conflicting

    logger.info(
        "assessed answer: score=%d band=%s words=%d coverage=%.2f uncertain=%s",
        score, band, word_count, coverage, uncertain,
    )

    return AnswerAssessment(
        score=score,
        band=band,
        uncertain=uncertain,
        word_count=word_count,
        skill_coverage=coverage,
        signals=signals,
        covered_skills=covered,
        missing_skills=missing,
    )
