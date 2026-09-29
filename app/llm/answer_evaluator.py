"""LLM-based answer assessment (Phase 7).

The model marks the candidate's **technical correctness** out of 100, and that
mark is what drives the adaptive interview: below
:data:`app.config.FOLLOWUP_THRESHOLD` the same skill is probed with a follow-up
instead of moving on.

Two deliberate design points:

- The score is never invented. If the model is unreachable or its reply cannot
  be parsed, :func:`evaluate_answer` returns ``ok=False`` with no mark rather
  than a 50. A fabricated mark would silently corrupt the overall score, which
  is an arithmetic mean of the marks.
- The mark is *not* a style or communication score. A correct answer given
  tersely is a full mark; a confident, fluent, wrong answer is not.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from app import config
from app.llm import provider as llm_provider
from app.llm import llm_manager
from app.rag.grounding import Grounding, ground
from app.utils import get_logger

logger = get_logger("answer_evaluator")

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_VALID_BANDS = ("strong", "ok", "weak")


@dataclass
class AnswerEvaluation:
    """The model's technical-correctness verdict on one answer."""

    technical_score: int = 0
    ok: bool = False
    strengths: list[str] = field(default_factory=list)
    weaknesses: list[str] = field(default_factory=list)
    feedback: str = ""
    error: str = ""
    grounded: bool = False
    grounding_reason: str = ""
    sources: list[str] = field(default_factory=list)
    retrieval_ms: int = 0
    total_ms: int = 0
    _grounding: "Grounding | None" = field(default=None, repr=False, compare=False)

    @property
    def band(self) -> str:
        if not self.ok:
            return "unknown"
        if self.technical_score < config.FOLLOWUP_THRESHOLD:
            return "weak"
        if self.technical_score >= config.ASSESS_STRONG_AT_OR_ABOVE:
            return "strong"
        return "ok"

    @property
    def needs_followup(self) -> bool:
        """True when the mark is below the follow-up threshold."""
        return self.ok and self.technical_score < config.FOLLOWUP_THRESHOLD

    def as_dict(self) -> dict:
        return {
            "technical_score": self.technical_score,
            "ok": self.ok,
            "band": self.band,
            "needs_followup": self.needs_followup,
            "strengths": list(self.strengths),
            "weaknesses": list(self.weaknesses),
            "feedback": self.feedback,
            "error": self.error,
            "grounded": self.grounded,
            "grounding_reason": self.grounding_reason,
            "sources": list(self.sources),
            "retrieval_ms": self.retrieval_ms,
            "total_ms": self.total_ms,
        }


def _clamp_score(value) -> int:
    try:
        score = int(round(float(value)))
    except (TypeError, ValueError):
        raise ValueError(f"non-numeric score: {value!r}")
    return max(0, min(100, score))


def _str_list(value, limit: int = 6) -> list[str]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        text = str(item).strip()
        if text:
            out.append(text[:200])
        if len(out) >= limit:
            break
    return out


def _parse(text: str) -> AnswerEvaluation:
    match = _JSON_RE.search(text or "")
    if not match:
        return AnswerEvaluation(ok=False, error="no JSON object in reply")
    try:
        data = json.loads(match.group(0))
    except Exception as exc:
        return AnswerEvaluation(ok=False, error=f"invalid JSON: {exc}")
    if not isinstance(data, dict):
        return AnswerEvaluation(ok=False, error="reply was not a JSON object")

    raw = data.get("technical_score", data.get("score"))
    if raw is None:
        return AnswerEvaluation(ok=False, error="reply had no technical_score")
    try:
        score = _clamp_score(raw)
    except ValueError as exc:
        return AnswerEvaluation(ok=False, error=str(exc))

    return AnswerEvaluation(
        technical_score=score,
        ok=True,
        strengths=_str_list(data.get("strengths")),
        weaknesses=_str_list(data.get("weaknesses")),
        feedback=str(data.get("feedback") or "")[:600],
    )


def _parse_score(text: str, evaluation: AnswerEvaluation) -> bool:
    """Fill ``technical_score``/``ok``/``error`` on ``evaluation`` from the reply.

    ``evaluation`` is passed in rather than constructed so the caller keeps its
    grounding provenance; ``True`` means a usable mark was read.
    """
    match = _JSON_RE.search(text or "")
    if not match:
        evaluation.ok = False
        evaluation.error = "no JSON object in reply"
        return False
    try:
        data = json.loads(match.group(0))
    except Exception as exc:
        evaluation.ok = False
        evaluation.error = f"invalid JSON: {exc}"
        return False
    if not isinstance(data, dict):
        evaluation.ok = False
        evaluation.error = "reply was not a JSON object"
        return False
    raw = data.get("technical_score", data.get("score"))
    if raw is None:
        evaluation.ok = False
        evaluation.error = "reply had no technical_score"
        return False
    try:
        evaluation.technical_score = _clamp_score(raw)
    except ValueError as exc:
        evaluation.ok = False
        evaluation.error = str(exc)
        return False
    evaluation.ok = True
    return True


def _parse_details(text: str, evaluation: AnswerEvaluation) -> None:
    """Fill strengths/weaknesses/feedback from the asynchronous details call.

    Never touches ``ok`` or ``technical_score``: the mark is already decided and
    recorded when this runs. The detail call failing (or returning prose) simply
    leaves the commentary empty.
    """
    match = _JSON_RE.search(text or "")
    if not match:
        evaluation.error = evaluation.error or "no detail JSON in reply"
        return
    try:
        data = json.loads(match.group(0))
    except Exception as exc:
        evaluation.error = evaluation.error or f"invalid detail JSON: {exc}"
        return
    if not isinstance(data, dict):
        evaluation.error = evaluation.error or "detail reply was not a JSON object"
        return
    evaluation.strengths = _str_list(data.get("strengths"))
    evaluation.weaknesses = _str_list(data.get("weaknesses"))
    evaluation.feedback = str(data.get("feedback") or "")[:600]


def _prompt(
    question: str,
    answer: str,
    focus_skill: str,
    expected_skills: list[str],
    grounding: "Grounding | None" = None,
) -> str:
    return _head(question, answer, focus_skill, expected_skills, grounding) + (
        "Mark the answer on TECHNICAL CORRECTNESS only, out of 100.\n"
        "- Judge whether the technical claims are right, whether the reasoning is sound,\n"
        "  and whether the depth matches the question.\n"
        "- Do NOT mark down for brevity, tone, grammar, or confidence. A short correct\n"
        "  answer scores high. A fluent but incorrect answer scores low.\n"
        "- An honest \"I don't know\" with a correct partial statement can still score 50+.\n"
        "- Partial knowledge, correctly stated, scores in the middle rather than 0.\n"
        "\nBe brief. Feedback is at most 2 short sentences; at most 2 strengths and 2\n"
        "weaknesses, each a short phrase.\n"
        "Return ONLY this JSON object:\n"
        '{"technical_score": <integer 0-100>, "strengths": ["..."], "weaknesses": ["..."], "feedback": "at most two short sentences", "grounded_on_reference": true or false}'
    )


def _head(
    question: str,
    answer: str,
    focus_skill: str,
    expected_skills: list[str],
    grounding: "Grounding | None" = None,
) -> str:
    """The shared grading context used by every evaluation prompt variant.

    Keeping this identical across the three variants means the fast (score-only)
    and background (details) calls see the same framing, so their marks and
    commentary agree.
    """
    skills = ", ".join(expected_skills) if expected_skills else (focus_skill or "general")
    focus = f"\nSkill being assessed: {focus_skill}" if focus_skill else ""

    if grounding is not None and grounding.grounded:
        reference = grounding.context()
        authority = (
            "REFERENCE MATERIAL (from the project's RAG knowledge base):\n"
            f"{reference}\n"
            "\nGrade primarily against this material. It is authoritative for the\n"
            "facts it contains. Where it is silent on part of the answer, fall back\n"
            "to your own knowledge and say so in the feedback."
        )
    else:
        why = grounding.reason if grounding is not None else "not attempted"
        authority = (
            "There is NO reference material available for this question "
            f"({why}).\n"
            "Grade using your own knowledge, and be calibrated: do not invent\n"
            "specific facts you are unsure about, and do not penalise an answer\n"
            "for a detail you are merely unsure of yourself."
        )

    return f"""You are a strict technical interviewer grading one answer.

Question: {question}
{focus}
Expected skill areas: {skills}

Candidate answer:
{answer}

{authority}

"""


def _score_prompt(
    question: str,
    answer: str,
    focus_skill: str,
    expected_skills: list[str],
    grounding: "Grounding | None" = None,
) -> str:
    """The blocking, decision-only prompt: the model returns the mark and nothing else.

    This splits the Phase 7 verdict so the candidate never waits for the
    strengths/weaknesses/feedback blob. ``num_predict`` is capped low and the
    :func:`score_schema` grammar leaves the model no room to pad, so the call
    decodes ~10 tokens instead of ~150-220.
    """
    return _head(question, answer, focus_skill, expected_skills, grounding) + (
        "Mark the answer on TECHNICAL CORRECTNESS only, out of 100.\n"
        "- Judge whether the technical claims are right, whether the reasoning is sound,\n"
        "  and whether the depth matches the question.\n"
        "- Do NOT mark down for brevity, tone, grammar, or confidence. A short correct\n"
        "  answer scores high. A fluent but incorrect answer scores low.\n"
        "- An honest \"I don't know\" with a correct partial statement can still score 50+.\n"
        "- Partial knowledge, correctly stated, scores in the middle rather than 0.\n"
        "\nReturn ONLY this JSON object:\n"
        '{"technical_score": <integer 0-100>}'
    )


def _detail_prompt(
    question: str,
    answer: str,
    focus_skill: str,
    expected_skills: list[str],
    grounding: "Grounding | None" = None,
) -> str:
    """The asynchronous details prompt: commentary only, no score.

    Runs in the background after the next question is already on screen, so it
    explicitly must not re-take the score - the interview has already moved based
    on the fast mark.
    """
    return _head(question, answer, focus_skill, expected_skills, grounding) + (
        "Write the feedback the candidate should read in their report.\n"
        "- At most 2 strengths and 2 weaknesses, each a short phrase.\n"
        "- Feedback is at most 2 short sentences, concrete and actionable.\n"
        "- Do NOT include a numeric score - the mark is decided elsewhere.\n"
        "Return ONLY this JSON object:\n"
        '{"strengths": ["..."], "weaknesses": ["..."], "feedback": "at most two short sentences", "grounded_on_reference": true or false}'
    )


def evaluate_answer(
    question: str,
    answer: str,
    expected_skills: list[str] | None = None,
    focus_skill: str = "",
) -> AnswerEvaluation:
    """Grade one answer on technical correctness via the active provider.

    Grounding is attempted first, then one model call:

    - **grounded** - the RAG indexes hold material for this skill, and the mark
      is made against that material.
    - **not grounded** - no close material exists (or the embedding model is
      still warming), and the mark is made from the model's own knowledge.

    Either way the caller gets a real mark or an explicit failure. The mark is
    never invented: a model that cannot be reached or parsed yields
    ``ok=False`` and no usable score, because a fabricated mark would silently
    corrupt the overall score, which is an arithmetic mean.
    """
    started = time.perf_counter()
    text = (answer or "").strip()
    if not text:
        return AnswerEvaluation(ok=False, error="no answer given")

    skills = list(expected_skills or [])
    if focus_skill and focus_skill not in skills:
        skills.insert(0, focus_skill)

    retrieval_started = time.perf_counter()
    try:
        grounding = ground(question, skills=skills)
    except Exception:
        logger.warning("grounding failed; falling back to model knowledge", exc_info=True)
        grounding = None
    retrieval_ms = int((time.perf_counter() - retrieval_started) * 1000)

    prompt = _prompt(question, text, focus_skill, skills, grounding)
    try:
        backend = llm_provider.active_provider()
        reply = backend.chat(
            [{"role": "user", "content": prompt}],
            model=config.LLM_MODEL or None,
            temperature=config.ASSESS_TEMPERATURE,
            # Caps the verdict's length. Together with the schema's maxLength and
            # maxItems this is what keeps the assessment decode fast; a verbose
            # verdict is the single biggest cost on this path.
            num_predict=config.ASSESS_MAX_PREDICT,
            # Required, not cosmetic: `chat` defaults to `json_mode=True`, which
            # pins Ollama's decoding grammar to the *question* schema. Without
            # this the model can only emit {"question": "..."} and no mark can
            # ever come back, no matter what the prompt says.
            schema=llm_provider.assessment_schema(),
        )
    except Exception as exc:
        logger.warning("answer assessment failed: %s", exc)
        return AnswerEvaluation(ok=False, error=f"provider error: {exc}")

    result = _parse(reply)
    total_ms = int((time.perf_counter() - started) * 1000)
    result.grounded = bool(grounding is not None and grounding.grounded)
    result.grounding_reason = grounding.reason if grounding is not None else "not attempted"
    result.sources = list(grounding.sources) if (grounding and grounding.grounded) else []
    result.retrieval_ms = retrieval_ms
    result.total_ms = total_ms

    if not result.ok:
        logger.warning("answer assessment unusable: %s", result.error)
        return result

    logger.info(
        "technical score=%d band=%s followup=%s grounded=%s (%dms retrieval, %dms total)",
        result.technical_score, result.band, result.needs_followup,
        result.grounded, retrieval_ms, total_ms,
    )
    return result


def evaluate_score_fast(
    question: str,
    answer: str,
    expected_skills: list[str] | None = None,
    focus_skill: str = "",
    grounding: "Grounding | None" = None,
) -> AnswerEvaluation:
    """Blocking, decision-only evaluation: just the technical score.

    This is the entire critical path of an answer submission (Phase 7 §5.2).
    Everything the adaptive decision reads is one integer, so this returns
    exactly that - measured at ~6 s vs ~18 s for the full verdict on ``qwen3:4b``.

    Grounding is fetched once and stashed on the result so the later,
    asynchronous :func:`evaluate_details` reuses the same retrieval instead of
    re-querying RAG.
    """
    started = time.perf_counter()
    text = (answer or "").strip()
    if not text:
        return AnswerEvaluation(ok=False, error="no answer given")

    skills = list(expected_skills or [])
    if focus_skill and focus_skill not in skills:
        skills.insert(0, focus_skill)

    retrieval_started = time.perf_counter()
    if grounding is None:
        try:
            grounding = ground(question, skills=skills)
        except Exception:
            logger.warning("grounding failed; falling back to model knowledge", exc_info=True)
            grounding = None
    retrieval_ms = int((time.perf_counter() - retrieval_started) * 1000)

    prompt = _score_prompt(question, text, focus_skill, skills, grounding)
    try:
        backend = llm_provider.active_provider()
        reply = backend.chat(
            [{"role": "user", "content": prompt}],
            model=config.LLM_MODEL or None,
            temperature=config.ASSESS_TEMPERATURE,
            num_predict=config.ASSESS_SCORE_MAX_PREDICT,
            # Required: the score schema is a 1-field object; the default (and
            # assessment) schema would pin the grammar to shapes this call must
            # not spend tokens producing.
            schema=llm_provider.score_schema(),
        )
    except Exception as exc:
        logger.warning("score assessment failed: %s", exc)
        return AnswerEvaluation(ok=False, error=f"provider error: {exc}")

    result = AnswerEvaluation()
    _parse_score(reply, result)
    result._grounding = grounding
    result.grounded = bool(grounding is not None and grounding.grounded)
    result.grounding_reason = grounding.reason if grounding is not None else "not attempted"
    result.sources = list(grounding.sources) if (grounding and grounding.grounded) else []
    result.retrieval_ms = retrieval_ms
    result.total_ms = int((time.perf_counter() - started) * 1000)

    if not result.ok:
        logger.warning("score assessment unusable: %s", result.error)
        return result

    logger.info(
        "fast technical score=%d band=%s grounded=%s (%dms retrieval, %dms total)",
        result.technical_score, result.band, result.grounded, retrieval_ms, result.total_ms,
    )
    return result


def evaluate_details(
    question: str,
    answer: str,
    evaluation: AnswerEvaluation,
    focus_skill: str = "",
    expected_skills: list[str] | None = None,
) -> AnswerEvaluation:
    """Async commentary call: fills strengths/weaknesses/feedback in place.

    Runs after the next question is already on screen. Reuses the grounding the
    fast call stashed on ``evaluation`` so RAG is not queried a second time. Only
    the commentary fields are written - ``ok`` and ``technical_score`` are
    already the source of truth for the decision and must not be disturbed by a
    later, slower call.
    """
    if not evaluation.ok:
        return evaluation
    text = (answer or "").strip()
    if not text:
        return evaluation

    grounding = evaluation._grounding
    skills = list(expected_skills or [])
    if focus_skill and focus_skill not in skills:
        skills.insert(0, focus_skill)

    retrieval_started = time.perf_counter()
    if grounding is None:
        try:
            grounding = ground(question, skills=skills)
        except Exception:
            logger.warning("grounding failed in details call; model knowledge only", exc_info=True)
            grounding = None
    retrieval_ms = int((time.perf_counter() - retrieval_started) * 1000)

    prompt = _detail_prompt(question, text, focus_skill, skills, grounding)
    started = time.perf_counter()
    try:
        backend = llm_provider.active_provider()
        reply = backend.chat(
            [{"role": "user", "content": prompt}],
            model=config.LLM_MODEL or None,
            temperature=config.ASSESS_TEMPERATURE,
            num_predict=config.ASSESS_DETAIL_MAX_PREDICT,
            schema=llm_provider.detail_schema(),
        )
    except Exception as exc:
        logger.warning("detail assessment failed: %s", exc)
        evaluation.error = evaluation.error or f"provider error: {exc}"
        return evaluation

    _parse_details(reply, evaluation)
    evaluation._grounding = grounding
    evaluation.retrieval_ms = retrieval_ms
    evaluation.total_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "details patched: %d strengths, %d weaknesses (%dms retrieval, %dms total)",
        len(evaluation.strengths), len(evaluation.weaknesses), retrieval_ms, evaluation.total_ms,
    )
    return evaluation


def evaluate_answer_plain(
    question: str,
    answer: str,
    expected_skills: list[str] | None = None,
    focus_skill: str = "",
) -> AnswerEvaluation:
    """Text-mode variant kept for callers that patch ``llm_manager.generate``."""
    text = (answer or "").strip()
    if not text:
        return AnswerEvaluation(ok=False, error="no answer given")
    prompt = _prompt(question, text, focus_skill, list(expected_skills or []))
    try:
        reply = llm_manager.generate(prompt, temperature=config.ASSESS_TEMPERATURE)
    except Exception as exc:
        logger.warning("answer assessment failed: %s", exc)
        return AnswerEvaluation(ok=False, error=f"provider error: {exc}")
    return _parse(reply)
