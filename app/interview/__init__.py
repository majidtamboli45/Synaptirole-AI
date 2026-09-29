import threading
import time
from datetime import datetime

from app.utils import get_logger
from app.llm.question_generator import AdaptiveQuestionGenerator, context_from_legacy
from app.llm.question_prompt import InterviewContext
from app.database.models import Interview, InterviewQuestion
from app.database.repository import InterviewRepository, InterviewQuestionRepository
from app.interview.answer_assessment import AnswerAssessment, assess_answer
from app.interview.adaptive_state import (
    AdaptiveDecision,
    InterviewState,
    ScoreLedger,
    decide,
)
from app.llm.answer_evaluator import (
    AnswerEvaluation,
    evaluate_answer,
    evaluate_details,
    evaluate_score_fast,
)
from app.interview.followup_question import generate_followup
from app.config import (
    ASSESS_DISCARD_QUEUE_ON_ESCALATE,
    FOLLOWUP_THRESHOLD,
    INTERVIEW_DEFAULT_MINUTES,
    INTERVIEW_MAX_MINUTES,
    INTERVIEW_MIN_MINUTES,
    INTERVIEW_MIN_REMAINING_SECONDS,
)

logger = get_logger("interview")


class InterviewTimeUp(RuntimeError):
    """Raised when the interview's time budget cannot fit another question."""


class InterviewManager:
    """Drives a **time-based** interview: no fixed question count.

    The interview ends when ``duration_seconds`` runs out (or when the candidate
    ends it), so ``total_questions`` is stored as 0 - an "unbounded" marker - and
    the number of questions asked falls out of how fast the candidate answers.
    Every question is generated on the local Ollama model, and the next one is
    prefetched in the background while the candidate answers the current one.
    """

    def __init__(self):
        self.current_interview: Interview | None = None
        self.questions: list[InterviewQuestion] = []
        self.current_index: int = 0
        self.generator: AdaptiveQuestionGenerator | None = None
        self.last_assessment: AnswerAssessment | None = None
        self.last_evaluation: AnswerEvaluation | None = None
        self.last_decision: AdaptiveDecision | None = None
        self.ledger = ScoreLedger()
        self._pending_assessment: dict | None = None
        self._monotonic_start: float = 0.0
        self._question_started_at: float = 0.0
        self._details_running: bool = False
        self._deferred_details: tuple | None = None

    # -- lifecycle --------------------------------------------------------- #
    def start_interview(
        self,
        user_id: int,
        role: str,
        skills: list[str],
        difficulty: str = "Medium",
        total_questions: int = 0,
        resume_id: int = 0,
        jd_id: int = 0,
        context: InterviewContext | None = None,
        prefill: int | None = None,
        minutes: int | None = None,
    ) -> Interview:
        """Create the interview and start its time budget.

        ``minutes`` is the interview length (defaults to
        ``CP_INTERVIEW_MINUTES``). ``context`` carries the resume / JD /
        skill-matching payload; without it a minimal context is built from
        ``role`` + ``skills`` so older callers keep working. ``prefill`` is only
        used by callers that want questions generated up front - the UI asks for
        one question at a time and lets the background prefetch do the work.
        """
        budget_minutes = self._clamp_minutes(minutes)
        duration_seconds = budget_minutes * 60

        interview = Interview(
            user_id=user_id,
            role=role,
            difficulty=difficulty,
            total_questions=int(total_questions or 0),
            resume_id=resume_id,
            jd_id=jd_id,
            title=f"{role} Mock Interview",
            status="active",
            duration_seconds=duration_seconds,
            started_at=datetime.now().isoformat(timespec="seconds"),
        )
        interview.id = InterviewRepository.create(interview)
        interview.total_questions = int(total_questions or 0)
        InterviewRepository.update(interview)

        if context is None:
            context = context_from_legacy(role, skills, difficulty)
        self.generator = AdaptiveQuestionGenerator(
            context,
            total_questions=total_questions,
            duration_seconds=duration_seconds,
        )

        self.questions = []
        self.current_interview = interview
        self.current_index = 0
        self._monotonic_start = time.monotonic()
        self._question_started_at = 0.0

        if prefill:
            for _ in range(max(0, min(int(prefill), 3))):
                if not self.generator.should_continue():
                    break
                self.next_question(persist=True)

        logger.info(
            "Interview started: id=%d role=%s budget=%dmin prefilled=%d",
            interview.id, role, budget_minutes, len(self.questions),
        )
        return interview

    @staticmethod
    def _clamp_minutes(minutes: int | None) -> int:
        try:
            value = int(minutes or INTERVIEW_DEFAULT_MINUTES)
        except (TypeError, ValueError):
            value = int(INTERVIEW_DEFAULT_MINUTES)
        return max(INTERVIEW_MIN_MINUTES, min(INTERVIEW_MAX_MINUTES, value))

    # -- time budget ------------------------------------------------------- #
    def elapsed_seconds(self) -> int:
        if self.generator is not None:
            return self.generator.elapsed_seconds()
        return int(time.monotonic() - self._monotonic_start) if self._monotonic_start else 0

    def time_remaining(self) -> int:
        if self.generator is not None:
            remaining = self.generator.time_remaining()
            if remaining is not None:
                return remaining
        if self.current_interview and self.current_interview.duration_seconds:
            return max(0, self.current_interview.duration_seconds - self.elapsed_seconds())
        return 0

    def should_continue(self) -> bool:
        if self.generator is None:
            return False
        return self.generator.should_continue()

    def add_time(self, minutes: int) -> int:
        """Give the candidate extra time (keeps the DB row in sync)."""
        if self.generator is None or self.current_interview is None:
            return 0
        seconds = max(0, int(float(minutes) * 60))
        self.generator.extend(seconds)
        self.current_interview.duration_seconds += seconds
        InterviewRepository.update(self.current_interview)
        logger.info("Interview extended by %ds; %ds left", seconds, self.time_remaining())
        return self.time_remaining()

    # -- questions --------------------------------------------------------- #
    def next_question(self, persist: bool = False, on_delta=None) -> str:
        """Generate the next adaptive question (history-aware, non-repeating)."""
        if self.generator is None:
            raise RuntimeError("Interview not started; call start_interview() first")
        if not self.generator.should_continue():
            raise InterviewTimeUp(
                f"Interview time is up ({self.time_remaining()}s remaining, "
                f"minimum {INTERVIEW_MIN_REMAINING_SECONDS}s needed for another question)"
            )
        question = self.generator.next_question(on_delta=on_delta)
        self._question_started_at = time.monotonic()
        # The candidate is no longer waiting for a question, so any detail call
        # held back for this generation can go ahead on the free model time.
        self._release_deferred_details()
        if persist and self.current_interview is not None:
            record = InterviewQuestion(
                interview_id=self.current_interview.id,
                question_index=len(self.questions) + 1,
                question_text=question,
                difficulty=self.current_interview.difficulty,
            )
            record.id = InterviewQuestionRepository.create(record)
            self.questions.append(record)
        return question

    def prefetch_next(self) -> bool:
        """Make sure the background pre-generation queue is running and topped up.

        Non-blocking. With the default depth of 3, questions N+1..N+3 are being
        generated while the candidate answers question N.
        """
        if self.generator is None or not self.generator.should_continue():
            return False
        self.generator.prefetch_next()
        return True

    def enqueue_followup(self, question: str, parent_question: str = "") -> bool:
        """Ask a follow-up to the current answer **before** the queued questions.

        Already-generated questions are kept and asked after the follow-up, so
        drilling into the answer to question N does not throw away the questions
        already prepared for N+1..N+3.
        """
        if self.generator is None:
            return False
        return self.generator.enqueue_followup(question, parent_question=parent_question)

    def queue_depth(self) -> int:
        """How many questions are pre-generated and waiting."""
        return self.generator.queue_depth() if self.generator is not None else 0

    def queued_questions(self) -> list[str]:
        return self.generator.queued_questions() if self.generator is not None else []

    def cancel_prefetch(self) -> None:
        """Stop background pre-generation and drop everything still queued."""
        if self.generator is not None:
            self.generator.cancel_prefetch()

    def pause_prefetch(self) -> None:
        """Suspend background pre-generation, keeping queued questions.

        The local model serves one request at a time, so a prefetch running
        during the assessment roughly doubles the candidate's wait. Queued
        questions are kept, so a question that was ready to serve instantly
        still is.
        """
        if self.generator is not None:
            self.generator.pause_prefetch()

    def resume_prefetch(self) -> None:
        """Restart a suspended prefetch worker."""
        if self.generator is not None:
            self.generator.resume_prefetch()

    def get_current_question(self) -> InterviewQuestion | None:
        if self.questions and self.current_index < len(self.questions):
            return self.questions[self.current_index]
        return None

    def submit_answer(self, answer: str, audio_path: str = "", video_path: str = "", transcript: str = "", score: float = 0.0, audio_score: float = 0.0, video_score: float = 0.0, rag_verification: str = "", duration: int = 0):
        """Store the answer and queue it for LLM assessment.

        This returns immediately. Marking the answer is a model call, and the
        next question depends on the mark, so it is graded on a worker thread via
        :meth:`assess_pending_answer`; the caller must not request the next
        question until that has reported back.
        """
        q = self.get_current_question()
        if not q:
            return None

        focus = self.generator.current_focus_skill() if self.generator else ""

        q.candidate_answer = answer
        q.answer_audio_path = audio_path
        q.answer_video_path = video_path
        q.transcript = transcript
        q.answer_score = score
        q.audio_score = audio_score
        q.video_score = video_score
        q.rag_verification = rag_verification
        q.response_duration_seconds = duration
        InterviewQuestionRepository.update_answer(q)
        if self.generator is not None:
            self.generator.record_answer(q.question_text, answer, score=score)

        self.last_assessment = assess_answer(
            q.question_text, answer or transcript or "", [focus] if focus else []
        )
        self._pending_assessment = {
            "question": q.question_text,
            "answer": answer or transcript or "",
            "focus_skill": focus,
        }
        self.current_index += 1
        # Stop speculating the moment the answer is in hand. The mark is the next
        # thing the candidate waits on, and the local model serves one request at
        # a time, so every second of pre-generation now in flight is a second
        # added to that wait. Pausing here (rather than when
        # :meth:`assess_pending_answer` runs) gives an in-flight generation the
        # longest possible window to drain before the score call is issued.
        self.pause_prefetch()
        return self.last_assessment

    def has_pending_assessment(self) -> bool:
        """True while an answer is waiting to be graded."""
        return self._pending_assessment is not None

    def assess_pending_answer(self) -> AdaptiveDecision:
        """Grade the last submitted answer and apply the resulting decision.

        Runs the LLM assessment, records the mark in the score ledger, and acts
        on the decision:

        - **follow-up** (mark below the threshold): generate a follow-up on the
          same skill and put it at the head of the queue.
        - **escalate** (strong mark): discard the queued question and re-plan the
          next one onto the same skill at a higher difficulty.
        - **advance**: leave the queue alone; the pre-fetched question is already
          planned for the next uncovered skill.

        A failed assessment advances on the ordinary plan rather than stalling
        the interview, and records no mark.

        Phase 7 §5.2: the verdict is split. The blocking call only asks for the
        technical score (~6 s) because that is the only part the decision reads;
        the strengths/weaknesses/feedback are produced afterwards on a daemon
        thread (:meth:`_start_details`) so they never delay the next question.
        """
        pending = self._pending_assessment
        self._pending_assessment = None
        if pending is None:
            return decide(None, assessed=False)

        # The score call (and, for a weak answer, the follow-up generation) is
        # the critical path: the candidate is staring at "we are evaluating your
        # answer" until it returns. A background prefetch running alongside it is
        # competing for the same local model and roughly doubles the call, so the
        # worker is suspended for its duration and restarted straight after.
        # Queued questions are preserved.
        self.pause_prefetch()
        try:
            evaluation = evaluate_score_fast(
                pending["question"],
                pending["answer"],
                expected_skills=[pending["focus_skill"]] if pending["focus_skill"] else [],
                focus_skill=pending["focus_skill"],
            )
            self.last_evaluation = evaluation

            if not evaluation.ok:
                decision = decide(None, focus_skill=pending["focus_skill"], assessed=False)
                self.last_decision = decision
                return decision

            self.ledger.record(evaluation.technical_score)
            self._persist_mark(evaluation)

            decision = decide(
                evaluation.technical_score, focus_skill=pending["focus_skill"]
            )
            self.last_decision = decision
            self._apply_decision(decision, pending)
            # Async strengths/weaknesses/feedback. Runs on a daemon thread; it
            # must never gate the next question.
            self._start_details(pending)
            return decision
        finally:
            self.resume_prefetch()

    def _next_question_is_ready(self) -> bool:
        """True when the next question can be served without a model call.

        Deliberately ``prefetch_ready`` and not ``queue_depth > 0``: escalation
        discards the queue, so a non-zero depth says nothing about whether the
        next question is actually ready.
        """
        if self.generator is None:
            return False
        return bool(self.generator.prefetch_ready())

    def _start_details(self, pending: dict) -> None:
        """Kick off the non-blocking strengths/weaknesses/feedback call.

        A single detail worker at a time: the previous one is either done or
        dropped, and the flag is released in the worker's ``finally`` so the next
        submission can spawn a fresh one. The worker mutates the *current*
        ``last_evaluation`` object it captured at start time; a later submission
        replaces ``last_evaluation`` with a new object, so the two can never
        overwrite each other.

        If the next question still has to be generated, that generation is the
        candidate's wait and this commentary is not - so the call is held until
        :meth:`next_question` has served. Measured running both at once: the
        question took 26.9 s instead of 0.0 s.
        """
        evaluation = self.last_evaluation
        if not (evaluation and evaluation.ok):
            return
        if self._details_running:
            return
        if not self._next_question_is_ready():
            # Held, not dropped: the next question arriving releases it.
            self._deferred_details = (pending, evaluation)
            return
        self._spawn_details(pending, evaluation)

    def _spawn_details(self, pending: dict, evaluation: AnswerEvaluation) -> None:
        self._details_running = True
        try:
            thread = threading.Thread(
                target=self._run_details,
                args=(pending, evaluation),
                name="evaluation-details",
                daemon=True,
            )
            thread.start()
        except Exception:
            self._details_running = False
            self._deferred_details = None
            logger.warning("could not start details worker", exc_info=True)

    def _release_deferred_details(self) -> None:
        """Start any held detail call now the next question is on screen."""
        if not self._deferred_details or self._details_running:
            return
        pending, evaluation = self._deferred_details
        self._deferred_details = None
        self._spawn_details(pending, evaluation)

    def _run_details(self, pending: dict, evaluation: AnswerEvaluation) -> None:
        try:
            evaluate_details(
                pending["question"],
                pending["answer"],
                evaluation,
                focus_skill=pending["focus_skill"],
                expected_skills=[pending["focus_skill"]] if pending["focus_skill"] else [],
            )
        except Exception:
            logger.warning("background details evaluation failed", exc_info=True)
        finally:
            self._details_running = False

    def _persist_mark(self, evaluation: AnswerEvaluation) -> None:
        """Write the technical mark and the RAG provenance onto the answer.

        ``rag_verification`` is what makes a disputed mark auditable: it records
        whether the mark was grounded on knowledge-base material and which
        documents were used. The column has existed in the schema since it was
        added but nothing ever wrote to it.
        """
        if self.current_index <= 0 or not self.questions:
            return
        record = self.questions[self.current_index - 1]
        if record is None:
            return
        record.answer_score = float(evaluation.technical_score)
        record.rag_verification = self._rag_note(evaluation)
        try:
            InterviewQuestionRepository.update_answer(record)
        except Exception:
            logger.warning("could not persist the technical mark", exc_info=True)

    @staticmethod
    def _rag_note(evaluation: AnswerEvaluation) -> str:
        """A short, human-readable provenance note for the report."""
        mode = "rag" if evaluation.grounded else "model-knowledge"
        note = f"{mode}: {evaluation.grounding_reason or 'n/a'}"
        if evaluation.sources:
            note += " | sources: " + ", ".join(evaluation.sources[:3])
        if evaluation.retrieval_ms:
            note += f" | retrieval {evaluation.retrieval_ms}ms"
        return note[:1000]

    def _apply_decision(self, decision: AdaptiveDecision, pending: dict) -> None:
        if decision.is_followup:
            try:
                followup = generate_followup(
                    pending["question"],
                    pending["answer"],
                    focus_skill=pending["focus_skill"],
                    prior_questions=list(self.generator.asked) if self.generator else None,
                    gap_hints=list(self.last_evaluation.weaknesses) if self.last_evaluation else None,
                )
            except Exception:
                logger.warning("follow-up generation failed", exc_info=True)
                return
            if followup:
                self.enqueue_followup(followup, parent_question=pending["question"])
            return

        if decision.should_escalate:
            if not ASSESS_DISCARD_QUEUE_ON_ESCALATE:
                return
            try:
                self.generator.escalate_turn(decision.focus_skill)
            except Exception:
                logger.warning("escalation failed; keeping the queued question", exc_info=True)

    # -- scoring ------------------------------------------------------------ #
    @property
    def overall_score(self) -> float:
        """Sum of the per-question marks / number of questions asked."""
        return self.ledger.overall

    def score_summary(self) -> dict:
        summary = self.ledger.as_dict()
        summary["threshold"] = FOLLOWUP_THRESHOLD
        summary["followups"] = sum(
            1 for m in self.ledger.marks if m < FOLLOWUP_THRESHOLD
        )
        return summary



    def response_seconds(self) -> int:
        """Seconds the candidate spent on the current question."""
        if not self._question_started_at:
            return 0
        return int(time.monotonic() - self._question_started_at)

    def end_interview(self) -> Interview | None:
        if self.current_interview:
            if self.generator is not None:
                self.generator.cancel_prefetch()
            self.current_interview.status = "completed"
            self.current_interview.completed_at = datetime.now().isoformat(timespec="seconds")
            # The interview is time-bounded while it runs, so total_questions stays 0.
            # Once it is over, freeze the real count for the report.
            self.current_interview.total_questions = len(self.questions)
            scores = [q.answer_score for q in self.questions if q.answer_score > 0]
            self.current_interview.score = sum(scores) / len(scores) if scores else 0.0
            InterviewRepository.update(self.current_interview)
            logger.info(
                "Interview ended: id=%d questions=%d elapsed=%ds score=%.1f",
                self.current_interview.id, len(self.questions),
                self.elapsed_seconds(), self.current_interview.score,
            )
            return self.current_interview
        return None

    def get_progress(self) -> dict:
        """Progress by **time** (the interview is time-bounded, not count-bounded)."""
        total = len(self.questions)
        completed = self.current_index
        duration = self.current_interview.duration_seconds if self.current_interview else 0
        elapsed = self.elapsed_seconds()
        percentage = round(min(100.0, elapsed / duration * 100), 1) if duration else 0.0
        return {
            "total": total,
            "completed": completed,
            "percentage": percentage,
            "current_question": completed + 1 if not self._time_is_up() else completed,
            "duration_seconds": duration,
            "elapsed_seconds": elapsed,
            "time_remaining": self.time_remaining(),
            "time_is_up": self._time_is_up(),
        }

    def _time_is_up(self) -> bool:
        if self.generator is None:
            return False
        return not self.generator.should_continue()
