"""Adaptive interview state machine (Phase 7).

The model marks each answer on technical correctness out of 100, and that single
mark drives the whole interview:

======================  ==================  ==========================
mark                    state               what happens next
======================  ==================  ==========================
``< FOLLOWUP_THRESHOLD``  :class:`FOLLOWUP`  probe the **same** skill
``>= threshold``          :class:`ADVANCED`  move to the next uncovered skill
``>= ASSESS_STRONG_...``  :class:`ESCALATED` escalate difficulty, same skill
======================  ==================  ==========================

Question count is deliberately unbounded: the interview runs until the time
budget is spent, so this module never counts questions or stops the interview.
It only decides *which* question comes next.

The rules are pure functions of the mark. No model call happens here, which is
what makes the adaptive behaviour testable offline.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app import config
from app.utils import get_logger

logger = get_logger("adaptive_state")


class InterviewState:
    """Where the interview is in its flow."""

    INITIAL = "initial"
    FOLLOWUP = "followup"
    ADVANCED = "advanced"
    ESCALATED = "escalated"
    COMPLETE = "complete"

    ALL = (INITIAL, FOLLOWUP, ADVANCED, ESCALATED, COMPLETE)


@dataclass
class AdaptiveDecision:
    """What to do after one answer was graded."""

    state: str = InterviewState.INITIAL
    action: str = "advance"
    technical_score: int = 0
    assessed: bool = False
    focus_skill: str = ""
    reason: str = ""
    invalidate_queue: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def is_followup(self) -> bool:
        return self.state == InterviewState.FOLLOWUP

    @property
    def should_escalate(self) -> bool:
        return self.state == InterviewState.ESCALATED

    def as_dict(self) -> dict:
        return {
            "state": self.state,
            "action": self.action,
            "technical_score": self.technical_score,
            "assessed": self.assessed,
            "focus_skill": self.focus_skill,
            "reason": self.reason,
            "invalidate_queue": self.invalidate_queue,
            "notes": list(self.notes),
        }


def decide(
    technical_score: int | None,
    focus_skill: str = "",
    assessed: bool = True,
) -> AdaptiveDecision:
    """Turn one technical-correctness mark into the next move.

    ``technical_score=None`` or ``assessed=False`` means the model could not
    grade the answer. The interview then advances on the ordinary plan instead
    of stalling, and the decision records that no mark exists.
    """
    if not assessed or technical_score is None:
        logger.info("no usable mark; advancing on the standard plan")
        return AdaptiveDecision(
            state=InterviewState.ADVANCED,
            action="advance",
            technical_score=0,
            assessed=False,
            focus_skill=focus_skill,
            reason="answer could not be assessed; continuing without adaptivity",
        )

    score = max(0, min(100, int(technical_score)))

    if score < config.FOLLOWUP_THRESHOLD:
        logger.info(
            "mark %d below %d: following up on %s",
            score, config.FOLLOWUP_THRESHOLD, focus_skill or "the same skill",
        )
        return AdaptiveDecision(
            state=InterviewState.FOLLOWUP,
            action="followup",
            technical_score=score,
            assessed=True,
            focus_skill=focus_skill,
            reason=f"technical score {score} < {config.FOLLOWUP_THRESHOLD}",
            notes=[f"weak answer ({score}); probing the same skill"],
        )

    if score >= config.ASSESS_STRONG_AT_OR_ABOVE:
        logger.info("mark %d: escalating difficulty on %s", score, focus_skill or "the same skill")
        return AdaptiveDecision(
            state=InterviewState.ESCALATED,
            action="escalate",
            technical_score=score,
            assessed=True,
            focus_skill=focus_skill,
            reason=f"technical score {score} >= {config.ASSESS_STRONG_AT_OR_ABOVE}",
            # The queued question was planned for the next skill at base
            # difficulty, so it has to be discarded and re-planned for this
            # skill at a higher one.
            invalidate_queue=True,
            notes=[f"strong answer ({score}); escalating on the same skill"],
        )

    logger.info("mark %d: advancing to the next uncovered skill", score)
    return AdaptiveDecision(
        state=InterviewState.ADVANCED,
        action="advance",
        technical_score=score,
        assessed=True,
        focus_skill=focus_skill,
        reason=f"technical score {score} within the expected range",
        notes=[f"adequate answer ({score}); moving to the next uncovered skill"],
    )


@dataclass
class ScoreLedger:
    """Accumulates per-question marks for the overall score.

    The overall score is exactly what was specified: the sum of the marks for
    every question asked, divided by the number of questions asked. Follow-up
    questions are questions asked, so they count in both the sum and the
    denominator.
    """

    marks: list[float] = field(default_factory=list)

    def record(self, mark: float) -> None:
        self.marks.append(float(mark))

    @property
    def asked(self) -> int:
        """How many questions have been asked -- the denominator."""
        return len(self.marks)

    @property
    def total(self) -> float:
        """The sum of the marks -- the numerator."""
        return float(sum(self.marks))

    @property
    def overall(self) -> float:
        """sum of marks / number of questions asked; 0.0 when nothing is asked."""
        if not self.marks:
            return 0.0
        return self.total / float(len(self.marks))

    def as_dict(self) -> dict:
        return {
            "asked": self.asked,
            "total_marks": round(self.total, 2),
            "overall_score": round(self.overall, 2),
            "marks": [round(m, 2) for m in self.marks],
        }
