"""Follow-up question generation (Phase 7).

A follow-up is asked when the model marked the answer below the follow-up
threshold. It probes the **same** skill the candidate just failed to land,
rather than moving on, which is what makes the interview adaptive.

The result is generated under the *question* schema, because a follow-up is a
question and nothing else. Asking a 4B model in free text for "only the question"
does not work: it replies with its whole analysis, which took 115 s and would
have been enqueued verbatim as the next interview question. Pinning the
decoding grammar to ``{"question": "..."}`` makes that impossible.
"""

from app.config import QUESTION_MAX_CHARS
from app.llm import provider as llm_provider
from app.llm.provider import LLMError
from app.llm.question_prompt import is_duplicate_question
from app.utils import get_logger

logger = get_logger("followup")

FOLLOWUP_TEMPERATURE = 0.6


def _followup_schema() -> dict:
    """A single, short question - tighter than the main question contract."""
    schema = llm_provider.question_schema(min_length=20, max_length=300)
    return schema


def _prompt(
    question: str,
    answer: str,
    context: str = "",
    focus_skill: str = "",
    gap_hints: list[str] | None = None,
) -> str:
    """Build the follow-up prompt.

    The previous question is deliberately **not** included. With the question in
    front of it, a 4B model constrained to ``{"question": "..."}`` simply copies
    the most question-shaped string it can see: every attempt reproduced the
    parent verbatim, which the duplicate gate then threw away. The parent is
    still used for that gate, just not as prompt material.
    """
    skill = focus_skill.strip() or "the same technical area"
    gaps = [g for g in (gap_hints or []) if g][:4]
    if gaps:
        target = "Ask about exactly one of these specific gaps:\n" + "\n".join(
            f"- {g}" for g in gaps
        )
    else:
        target = (
            "Ask about a specific mechanism, quantity or tradeoff that the "
            "candidate did not explain."
        )
    quote = (answer or "").strip()
    if len(quote) > 300:
        quote = quote[:300] + "..."
    return f"""Write ONE new interview question.

Skill to stay on: {skill}

What the candidate actually said (verbatim, it may be very short or evasive):
{quote}

{target}

Rules:
- It must be a genuinely different question, not a restatement of what was already asked.
- Start from the gap, not from the topic. Ask "how", "why", "what happens if", or "by how much".
- Be concrete and directly answerable in one sentence.
- No preamble, no explanation of the question, no mention of scoring, difficulty, gaps or follow-up.
Return only the question itself."""


def generate_followup(
    question: str,
    answer: str,
    context: str = "",
    focus_skill: str = "",
    prior_questions: list[str] | None = None,
    gap_hints: list[str] | None = None,
) -> str:
    """Return a follow-up question, or an empty string when none is produced.

    ``focus_skill`` is the skill the original question targeted; the follow-up
    stays on it so the candidate gets a second chance at the same ground.
    ``gap_hints`` are the weaknesses the assessment already identified, which is
    what lets the follow-up aim at a real gap instead of restating the question.
    ``prior_questions`` are the rest of the interview's questions, checked
    alongside ``question`` so a follow-up cannot restate anything already asked.
    """
    prompt = _prompt(question, answer, context, focus_skill, gap_hints)
    try:
        backend = llm_provider.active_provider()
        reply = backend.chat(
            [{"role": "user", "content": prompt}],
            temperature=FOLLOWUP_TEMPERATURE,
            num_predict=QUESTION_MAX_CHARS,
            schema=_followup_schema(),
        )
    except LLMError as exc:
        logger.warning("follow-up generation failed: %s", exc)
        return ""
    except Exception:
        logger.warning("follow-up generation failed", exc_info=True)
        return ""

    import json
    import re

    match = re.search(r"\{.*\}", reply or "", re.DOTALL)
    if not match:
        logger.warning("follow-up reply was not a question object: %r", (reply or "")[:120])
        return ""
    try:
        data = json.loads(match.group(0))
    except Exception:
        logger.warning("follow-up reply was not valid JSON: %r", (reply or "")[:120])
        return ""
    text = str(data.get("question") or "").strip()
    if not text:
        return ""

    # The grammar constrains the *format*, not the content: with only a schema to
    # satisfy, this 4B model happily restates the question it was given. A
    # follow-up that repeats the original is worse than no follow-up, so it is
    # rejected here and the interview simply advances.
    if is_duplicate_question(text, [question, *(prior_questions or [])]):
        logger.warning("follow-up repeated an earlier question; discarding")
        return ""

    logger.info("Follow-up generated: %s", text[:80])
    return text
