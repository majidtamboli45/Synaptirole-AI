"""Phase 6 adaptive interview question generation on a local Ollama model.

Public contract
---------------
* ``generate_question(context)`` returns **only the question text** (a ``str``).
* The model is asked for a strict JSON object ``{"question": "..."}``; the
  returned value never carries ``difficulty``, ``skill``, ``role`` or any other
  field, and is never an array, Markdown or prose.
* Difficulty is decided internally (experience level + role + JD + skill
  status) and never leaves this module.
* Generation runs against the locally installed Ollama model. No cloud provider
  is used.
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Callable

from app.config import (
    INTERVIEW_MIN_REMAINING_SECONDS,
    INTERVIEW_SECONDS_PER_QUESTION,
    OLLAMA_TEMPERATURE,
    QUESTION_MAX_CHARS,
    QUESTION_MIN_LENGTH,
    QUESTION_MAX_RETRIES,
    QUESTION_SOFT_RETRY_LIMIT,
    QUESTION_PREFETCH_DEPTH,
    QUESTION_PREFETCH_MAX_FAILURES,
    QUESTION_WARM_PREFIX,
)
from app.llm import ollama_client
from app.llm import provider as llm_provider
from app.llm.ollama_client import OllamaError
from app.llm.question_prompt import (
    DIFFICULTY_ORDER,
    InterviewContext,
    TurnPlan,
    _related_tokens,
    build_focus_plan,
    build_question_messages,
    classify_question_category,
    is_duplicate_question,
    is_on_focus,
    next_turn_plan,
    question_opener,
    repeated_opener,
    select_few_shot,
    unused_opening_frames,
)
from app.utils import get_logger

logger = get_logger("question_generator")

#: The only field the model is allowed to return, and the only field we expose.
QUESTION_CONTRACT_FIELDS = ("question",)

BANNED_PHRASES = (
    "walk me through your resume",
    "walk me through your cv",
    "tell me about yourself",
    "tell me about your",
    "describe yourself",
    "what are your strengths",
    "what are your weakness",
    "why should we hire you",
    "why should we choose you",
    "why do you want to join",
    "why do you want to work",
    "where do you see yourself in five years",
    "where do you see yourself in 5 years",
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

_INVALID = object()

# Problems that describe a successful repair rather than a contract violation.
# A repair is logged and accepted; a violation is sent back to the model.
_REPAIR_MARKERS = (
    "was wrapped in a Markdown code fence",
    "reasoning block",
    "prose or extra text around the JSON object was removed",
    "the question text was recovered",
)

_INTERROGATIVE_STARTS = (
    "what", "why", "how", "when", "which", "who", "where", "describe", "explain",
    "tell", "name", "list", "can", "could", "would", "do", "does", "did", "is",
    "are", "if", "suppose", "imagine", "in",
)


def _is_blocking(problem: str) -> bool:
    return not any(marker in problem for marker in _REPAIR_MARKERS)


#: Soft quality gates. A question that fails one of these is sent back to the
#: model for a corrective retry, but if every retry fails we still prefer it
#: over aborting the interview - see ``_soft_problem`` and ``generate_question``.
#:
#: These markers describe the corrective messages ``_soft_problem`` produces.
#: Note that the fallback is actually driven by the ``relaxed`` list in
#: ``generate_question``; ``_is_soft`` is retained only for external callers
#: that classify a problem string.
_SOFT_MARKERS = (
    "did not test the planned focus skill",
    "was unrelated to the focus skill",
    "was planned as a behavioural question",
    "already opened a recent question",
)


def _is_soft(problem: str) -> bool:
    return any(marker in problem for marker in _SOFT_MARKERS)


class QuestionGenerationError(RuntimeError):
    """Raised when no valid question could be produced."""


# --------------------------------------------------------------------------- #
# strict output parsing
# --------------------------------------------------------------------------- #
def extract_question(raw: str) -> tuple[str, list[str]]:
    """Parse a model response into a question string.

    Returns ``(question, problems)``. ``question`` is empty when the payload
    could not be repaired; ``problems`` describes every contract violation found
    so the caller can ask the model to correct itself.
    """
    problems: list[str] = []
    text = _THINK_BLOCK_RE.sub("", raw or "").strip()
    if not text:
        return "", ["the response was empty"]
    if _THINK_BLOCK_RE.search(raw or ""):
        problems.append("the response contained a reasoning block that was removed")

    if _FENCE_RE.search(text):
        problems.append("the response was wrapped in a Markdown code fence")
        fenced = _FENCE_RE.search(text)
        text = fenced.group(1).strip() if fenced else text

    data = _loads(text)
    if data is _INVALID:
        payload = _first_json_object(text)
        if payload:
            data = _loads(payload)
            if data is not _INVALID:
                problems.append("prose or extra text around the JSON object was removed")
    if data is _INVALID:
        salvaged = _strip_wrapping_prose(text)
        if salvaged:
            problems.append("the response was not a JSON object; the question text was recovered")
            return salvaged, problems
        return "", problems + ["the response was not a JSON object"]

    if isinstance(data, list):
        problems.append(
            "the response was a JSON array; exactly one object with a single \"question\" field is required"
        )
        first = next(
            (item for item in data if isinstance(item, dict) and isinstance(item.get("question"), str)),
            None,
        )
        if not first:
            return "", problems
        return _finalise(str(first["question"]).strip(), problems)

    if not isinstance(data, dict):
        return "", problems + ["the response was not a JSON object"]

    extra = [key for key in data if key not in QUESTION_CONTRACT_FIELDS]
    if extra:
        problems.append(
            "the response contained fields that are not allowed: "
            + ", ".join(sorted(extra))
            + " (only \"question\" is allowed)"
        )
    if "question" not in data:
        return "", problems + ["the JSON object had no \"question\" field"]
    value = data["question"]
    if not isinstance(value, str):
        return "", problems + ["the \"question\" field was not a string"]
    return _finalise(value.strip(), problems)


def _loads(text: str):
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return _INVALID



def _finalise(question: str, problems: list[str]) -> tuple[str, list[str]]:
    if not question:
        return "", problems + [
            'the "question" field was empty - write the full interview question inside it'
        ]
    if len(question) < QUESTION_MIN_LENGTH:
        return "", problems + [
            f'the "question" field was too short ("{question.strip()}") - write a complete question'
        ]
    if len(question) > QUESTION_MAX_CHARS:
        return "", problems + [f"the question is too long ({len(question)} characters)"]
    lowered = question.lower()
    for phrase in BANNED_PHRASES:
        if phrase in lowered:
            return "", problems + [f"the question used banned generic phrasing (\"{phrase}\")"]
    if question.lstrip().startswith(("{", "[")):
        return "", problems + ["the question field contained JSON instead of question text"]
    return question, problems


def _first_json_object(text: str) -> str | None:
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return text[start : index + 1]
        start = text.find("{", start + 1)
    return None


def _strip_wrapping_prose(text: str) -> str:
    candidate = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    candidate = candidate.replace("\n", " ").strip()
    candidate = re.sub(r"^(here (is|are)[^:]*:|question\s*:|answer\s*:)\s*", "", candidate, flags=re.IGNORECASE)
    candidate = candidate.strip().strip('"').strip()
    if not candidate or len(candidate) > QUESTION_MAX_CHARS:
        return ""
    if not re.search(r"[a-zA-Z]", candidate):
        return ""
    if not _looks_like_question(candidate):
        return ""
    return candidate


def _looks_like_question(text: str) -> bool:
    """Guard against promoting arbitrary prose to an interview question."""
    text = text.strip()
    if len(text) < 12 or len(text.split()) < 4:
        return False
    if text.endswith("?"):
        return True
    return text.lower().startswith(_INTERROGATIVE_STARTS)



def _soft_problem(
    question: str,
    turn: TurnPlan | None,
    context: InterviewContext | None,
    asked: list[str],
) -> str:
    """Return a corrective instruction when a valid question misses a soft gate.

    The gates are deliberately asymmetric, because every rejection costs another
    20-60s on a local 4B model:

    * behavioural turns are exempt from the focus gate - a "describe a time
      when..." story must not name the tool, so requiring the skill name would
      reject every good answer - but they are *not* exempt from the category
      gate, otherwise a technical question silently passes a behavioural turn
      and the 80/20 mix drifts towards technical;
    * ``gap`` skills are enforced, since covering the missing skills is the whole
      point of the interview;
    * ``partial``/``matched`` skills get the lenient related-token check only, so
      an obvious JD-adjacent question is not thrown away.

    Every focus rejection names the literal word the question must contain. A
    small model routinely answers *about* a skill without writing its name, and
    telling it exactly which token to use turns a wasted three-retry spiral
    into a first-attempt success.
    """
    if turn is not None and turn.category == "behavioral":
        if classify_question_category(question) != "behavioral":
            return (
                "this turn was planned as a behavioural question about the candidate's real "
                "work, but the question is a technical knowledge question. Rewrite it as a "
                "past-tense story question about something the candidate actually did, "
                'starting with a phrase such as "Tell me about a time when you..." or '
                '"Describe a situation where...".'
            )
    if turn is not None and turn.category != "behavioral":
        status = (turn.focus_status or "").lower()
        skill_name = (turn.focus_skill or "").strip()
        if status == "gap" and not is_on_focus(question, turn, context):
            return (
                f"the question did not test the planned focus skill \"{skill_name}\" "
                f"({turn.focus_status}). Rewrite it so the question is about {skill_name}, "
                f"and include the exact word \"{skill_name}\" in the question text."
            )
        if status in {"partial", "matched"}:
            skill = skill_name.lower()
            related = _related_tokens(skill_name, context)
            low = question.lower()
            if skill and skill not in low and not any(token in low for token in related):
                return (
                    f"the question was unrelated to the focus skill \"{skill_name}\" "
                    f"({turn.focus_status}). Rewrite it so the question covers {skill_name}, "
                    f"and include the exact word \"{skill_name}\" in the question text."
                )
    if repeated_opener(question, asked):
        frame = question_opener(question)
        used = {q for q in (question_opener(previous) for previous in asked[-6:]) if q}
        # Exclude the rejected frame and every near-synonym of it, otherwise the
        # model is handed "what is the difference" after being told to stop
        # opening with "what is the difference between" and the retry fails too.
        options = unused_opening_frames(used=used, rejected=frame, limit=3)
        suggestion = (
            " Begin it with one of these unused phrasings: "
            + ", ".join(f'"{item}"' for item in options)
            + "."
            if options
            else " Rephrase the opening words."
        )
        return (
            f'the question began with "{frame}", which already opened a recent question, '
            f"so the interview sounds repetitive." + suggestion
        )
    return ""


def question_payload(question: str) -> dict:
    """The exact shape the model was asked to produce."""
    return {"question": question}


def warm_question_prefix(context: InterviewContext, model: str | None = None) -> bool:
    """Prime the provider's cache with the exact prompt turn 1 will send.

    The first question is the slowest request in the interview because its whole
    ~1,500-token prompt must be prefilled cold. For a local provider that prefill
    populates a prefix cache, so doing it once ahead of time, from the same
    message bytes, makes the real first question skip it entirely
    (measured: 24.9 s of prefill down to 0.25 s).

    It also loads the weights, because this is a real generation request, so it
    replaces the old ``"hi"`` warmup rather than running alongside it — calling
    both would evict the prefix this just cached.

    Returns False if the provider could not be warmed; the interview then simply
    starts cold, so this must never raise.
    """
    if not QUESTION_WARM_PREFIX:
        return False
    try:
        turn = next_turn_plan(context, 1, [])
        messages = build_question_messages(context, turn, asked_questions=[])
        return bool(llm_provider.active_provider().warm_prompt_prefix(messages, model=model))
    except Exception as exc:  # warming is an optimisation, never a gate
        logger.info("question prefix warmup skipped: %s", exc)
        return False


# --------------------------------------------------------------------------- #
# generation
# --------------------------------------------------------------------------- #
def generate_question(
    context: InterviewContext,
    turn: TurnPlan | None = None,
    asked_questions: list[str] | None = None,
    model: str | None = None,
    few_shot: list[dict] | None = None,
    on_delta: Callable[[str], None] | None = None,
) -> str:
    """Generate exactly one adaptive question. Returns the question text only.

    ``on_delta`` receives the question text as it is decoded, so a UI can paint
    the question within a second instead of waiting for the whole completion
    (a local 4B model needs tens of seconds per question).
    """
    if not isinstance(context, InterviewContext):
        context = InterviewContext.from_dict({"resume": {}, "jd": {}, "target_role": str(context)})

    asked = list(asked_questions or [])
    if turn is None:
        turn = next_turn_plan(context, len(asked) + 1)

    selected = few_shot if few_shot is not None else select_few_shot(context, turn, asked)
    problems: list[str] = []
    transport_errors: list[str] = []
    last_raw = ""
    relaxed: list[str] = []
    duplicates: list[str] = []
    attempts = max(1, int(QUESTION_MAX_RETRIES or 1))

    for attempt in range(1, attempts + 1):
        messages = build_question_messages(
            context,
            turn,
            asked_questions=asked,
            few_shot=selected,
            validation_problems=problems,
        )
        try:
            # Provider-neutral: `active_provider()` is the configured backend
            # (local Ollama by default). For the Ollama preset it returns the
            # `ollama_client` module itself, so the existing test hooks that
            # patch `ollama_client._request` still intercept these calls.
            backend = llm_provider.active_provider()
            if on_delta is not None:
                last_raw = backend.chat_stream(
                    messages, on_delta=on_delta, model=model,
                    temperature=OLLAMA_TEMPERATURE + 0.1 * (attempt - 1),
                )
            else:
                last_raw = backend.chat(
                    messages,
                    model=model,
                    temperature=OLLAMA_TEMPERATURE + 0.1 * (attempt - 1),
                )
        except (llm_provider.LLMModelNotFoundError, llm_provider.LLMUnavailableError):
            # Missing model / unreachable server: retrying only wastes time, and
            # the actionable message must reach the caller untouched.
            raise
        except llm_provider.LLMResponseError as exc:
            # e.g. "prediction aborted, token repeat limit reached" (HTTP 500) -
            # a real failure mode of a 4B model on long structured prompts.
            transport_errors.append(str(exc))
            last_raw = ""
            problems = [f"the previous request failed on the model server: {exc}"]
            logger.warning("Ollama transport error (attempt %d/%d): %s", attempt, attempts, exc)
            continue
        question, found_problems = extract_question(last_raw)
        blocking = [problem for problem in found_problems if _is_blocking(problem)]
        if question and not blocking:
            if found_problems:
                logger.warning("Model response needed repair (%s)", "; ".join(found_problems))
            if is_duplicate_question(question, asked):
                problems = [f"the question repeats one already asked: \"{question}\""]
                # Keep the candidate: a 4B model can fall into a repetition loop,
                # and ending the interview is worse than one repeated question.
                duplicates.append(question)
                logger.warning("Duplicate question rejected (attempt %d/%d)", attempt, attempts)
                continue
            # Soft quality gates: verified, not assumed, because a 4B model
            # drifts off the focus skill and reuses openers.
            soft = _soft_problem(question, turn, context, asked)
            if soft:
                relaxed.append(question)
                if attempt >= QUESTION_SOFT_RETRY_LIMIT:
                    # One retry only. Every attempt is a full local inference
                    # call, and the focus gate fires now that the focus plan is
                    # populated (§4.1 of the Phase 6 notes), so retrying three
                    # times could add ~45 s to a single question. A near-miss
                    # question is far better than the candidate waiting.
                    logger.info(
                        "Accepting near-miss question after %d attempt(s): %s",
                        attempt, soft,
                    )
                    return question
                problems = [soft]
                logger.warning("Rejected model response (attempt %d/%d): %s", attempt, attempts, soft)
                continue
            logger.info(
                "Generated question (turn %d, internal difficulty %s, focus %s/%s): %s",
                len(asked) + 1,
                turn.difficulty,
                turn.focus_skill or "-",
                turn.focus_status,
                question,
            )
            return question
        problems = blocking or found_problems or ["the response did not contain a valid question"]
        logger.warning(
            "Rejected model response (attempt %d/%d): %s", attempt, attempts, "; ".join(problems)
        )

    if relaxed and not is_duplicate_question(relaxed[0], asked):
        logger.warning(
            "Using the best near-miss question after %d attempts (soft gate not met)", attempts
        )
        return relaxed[0]
    if duplicates:
        # The model looped on an earlier question. Returning it beats failing the
        # whole interview, and the caller can see it happened from the log.
        logger.warning(
            "Using a repeated question after %d attempts (the model looped); "
            "the next turn will move on to a different focus skill",
            attempts,
        )
        return duplicates[0]
    salvaged = _strip_wrapping_prose(_THINK_BLOCK_RE.sub("", last_raw or ""))
    if salvaged and not is_duplicate_question(salvaged, asked):
        logger.warning("Using recovered question text after %d failed attempts", attempts)
        return salvaged
    if transport_errors and not last_raw:
        raise llm_provider.LLMResponseError(
            f"{llm_provider.active_provider().name} request failed on all "
            f"{attempts} attempts: " + "; ".join(transport_errors)
        )
    raise QuestionGenerationError(
        f"{llm_provider.active_provider().name} did not return a valid "
        f"{list(QUESTION_CONTRACT_FIELDS)} object after {attempts} attempts: "
        + "; ".join(problems)
    )


def generate_questions(
    context: InterviewContext,
    count: int = 10,
    model: str | None = None,
) -> list[str]:
    """Generate a non-repeating list of questions for one interview."""
    generator = AdaptiveQuestionGenerator(context, total_questions=count, model=model)
    return generator.generate_all()

def context_from_legacy(
    role: str,
    skills: list[str] | None = None,
    difficulty: str = "",
    context_text: str = "",
) -> InterviewContext:
    """Build an :class:`InterviewContext` for callers that only have a role+skills."""
    skills = [s for s in (skills or []) if s]
    return InterviewContext(
        target_role=role or "Software Developer",
        jd_title=role or "",
        jd_required_skills=skills,
        resume_skills=skills,
        jd_text=context_text,
        resume_text=context_text,
        seniority=difficulty or "",
        gap_skills=[],
        partial_skills=[],
        matched_skills=skills,
    )


class _QueueItem:
    """One pre-generated question and the turn it was planned for.

    ``event`` is always set exactly once, in the worker's ``finally``, so a
    consumer waiting on an in-flight item can never block forever even if
    generation raises.
    """

    __slots__ = (
        "question", "error", "latency_ms", "ready", "turn",
        "is_followup", "parent_question", "event",
    )

    def __init__(
        self,
        turn: TurnPlan | None = None,
        is_followup: bool = False,
        parent_question: str = "",
    ):
        self.question: str = ""
        self.error: str = ""
        self.latency_ms: int = 0
        self.ready: bool = False
        self.turn = turn
        self.is_followup = is_followup
        self.parent_question = parent_question
        self.event = threading.Event()

    def as_dict(self) -> dict:
        return {
            "question": self.question,
            "error": self.error,
            "latency_ms": self.latency_ms,
            "ready": self.ready,
        }


class AdaptiveQuestionGenerator:
    """History-aware generator: one fresh, non-repeating question per turn.

    A time-based interview has **no fixed question count**: the interview ends
    when its time budget runs out, and the focus plan is derived from history
    for every turn (``next_turn_plan``). ``total_questions`` is only kept as a
    soft cap for callers that still use a fixed-length interview.

    Upcoming questions are **pre-generated in a rolling queue** while the
    candidate answers the current one, so the UI never waits for a local 4B
    model. With the default depth of 3, question N is on screen while N+1..N+3
    are already computed; serving a pre-generated question costs no model call
    at all.

    Two properties make a rolling queue safe rather than a quality regression:

    * **Projected planning state.** Queue entry *i* is planned against
      ``asked + everything already queued``, and its turn is derived from the
      projected focus history. Without this, N+1..N+3 would all be planned
      against the same history and would repeat each other.
    * **Time-aware depth.** The queue never holds more questions than the
      remaining interview time could actually consume, so a long interview does
      not burn minutes of model time on questions that are never asked.

    A follow-up question can be pushed to the **front** of the queue with
    ``enqueue_followup()``; already-generated questions stay queued behind it and
    are served afterwards.
    """

    def __init__(
        self,
        context: InterviewContext,
        total_questions: int = 0,
        model: str | None = None,
        duration_seconds: int | None = None,
        started_at: float | None = None,
    ):
        if not isinstance(context, InterviewContext):
            context = InterviewContext.from_dict({"resume": {}, "jd": {}, "target_role": str(context)})
        self.context = context
        #: 0 = unlimited (time-based interview)
        self.total_questions = max(0, int(total_questions or 0))
        self.model = model
        self.duration_seconds = int(duration_seconds or 0)
        self.started_at = float(started_at if started_at is not None else time.monotonic())
        self.asked: list[str] = []
        self.answers: list[dict] = []
        self._failed_turns: list[str] = []
        self._focus_history: list[tuple[str, str]] = []
        self._turn_override: TurnPlan | None = None
        self._last_latency_ms: int = 0

        # -- rolling pre-generation queue ---------------------------------- #
        self._queue: list[_QueueItem] = []
        # Reentrant: the legacy `_prefetch` view is read under `_prefetch_lock`
        # by existing callers, so the lock must tolerate being taken twice.
        self._queue_lock = threading.RLock()
        self._queue_cond = threading.Condition(self._queue_lock)
        self._worker: threading.Thread | None = None
        self._worker_stop = False
        self._prefetch_paused = False
        self._queue_failures = 0
        self._prefetch_error: str = ""
        self._last_prefetch_latency_ms: int = 0

        #: Backwards-compatible alias: older callers/tests guarded the old
        #: single-slot prefetch with this name.
        self._prefetch_lock = self._queue_lock

    # -- plan -------------------------------------------------------------- #
    def current_turn(self) -> TurnPlan:
        return next_turn_plan(self.context, len(self.asked) + 1, self._focus_history)

    def peek_turn(self) -> TurnPlan:
        """The turn the *prefetched* question belongs to."""
        return next_turn_plan(self.context, len(self.asked) + 1, self._focus_history)

    def current_focus_skill(self) -> str:
        """The focus skill of the question most recently asked.

        Phase 7 assesses the answer against what the question was actually
        about, so this is the subject matter rather than the whole JD skill
        list -- penalising an answer for omitting a skill the question never
        mentioned would be a false negative.
        """
        if not self._focus_history:
            return ""
        return self._focus_history[-1][0] or ""

    @property
    def questions(self) -> list[str]:
        return list(self.asked)

    @property
    def progress(self) -> float:
        """Progress in percent - by time for a time-based interview."""
        remaining = self.time_remaining()
        if self.duration_seconds and remaining is not None:
            elapsed = self.duration_seconds - remaining
            return round(max(0.0, min(100.0, elapsed / self.duration_seconds * 100)), 1)
        if self.total_questions:
            return round(len(self.asked) / self.total_questions * 100, 1)
        return 0.0

    # -- time budget ------------------------------------------------------- #
    def elapsed_seconds(self) -> int:
        return max(0, int(time.monotonic() - self.started_at))

    def time_remaining(self) -> int | None:
        """Seconds left in the interview, or ``None`` when it is untimed."""
        if not self.duration_seconds:
            return None
        return max(0, self.duration_seconds - self.elapsed_seconds())

    def is_expired(self) -> bool:
        remaining = self.time_remaining()
        if remaining is None:
            return False
        return remaining <= 0

    def out_of_questions(self) -> bool:
        if self.is_expired():
            return True
        if self.duration_seconds:
            # Do not start a question the candidate cannot finish.
            return self.time_remaining() <= max(0, int(INTERVIEW_MIN_REMAINING_SECONDS or 0))
        if self.total_questions and len(self.asked) >= self.total_questions:
            return True
        return False

    def should_continue(self) -> bool:
        return not self.out_of_questions()

    def extend(self, seconds: int) -> None:
        """Add time (used when the candidate asks for more time)."""
        if self.duration_seconds:
            self.duration_seconds += max(0, int(seconds))

    # -- generation -------------------------------------------------------- #
    def next_question(self, on_delta: Callable[[str], None] | None = None) -> str:
        """Return the next question, preferring one that is already generated.

        A pre-generated question is returned without touching the model, so the
        gap between two questions is a memory read instead of 20-60s of local
        inference. ``on_delta`` streaming only applies to the synchronous
        fallback (the first question, or one that had to be generated on
        demand) - a queued question is already complete, so there is nothing to
        stream.

        A plan set by :meth:`set_next_turn` (Phase 7 escalation) takes priority
        over the queue and over the ordinary plan, and is consumed once.
        """
        override = self._turn_override
        if override is not None:
            self._turn_override = None
            queued = self._take_queued()
            if queued is not None:
                return queued
            turn = override
        else:
            queued = self._take_queued()
            if queued is not None:
                return queued

            # Nothing usable was queued. A stored prefetch failure is raised here so
            # a dead model surfaces as a normal error instead of a silent stall.
            if self._prefetch_error:
                self._failed_turns.append(self._prefetch_error)
                raise QuestionGenerationError(self._prefetch_error)

            turn = self.current_turn()
        started = time.monotonic()
        try:
            question = generate_question(
                self.context,
                turn=turn,
                asked_questions=self.asked,
                model=self.model,
                on_delta=on_delta,
            )
        except (OllamaError, QuestionGenerationError) as exc:
            self._failed_turns.append(str(exc))
            raise
        self._accept(question, int((time.monotonic() - started) * 1000), turn)
        self.prefetch_next()
        return question

    def set_next_turn(self, turn: TurnPlan) -> None:
        """Force the plan for the very next question, discarding the queue.

        Phase 7 uses this when a strong answer escalates difficulty on the same
        skill: the pre-fetched question was planned for the *next* skill at base
        difficulty, so serving it would ignore the mark. The discarded question
        is the cost of honouring the mark immediately.
        """
        self.cancel_prefetch()
        self._turn_override = turn

    def clear_next_turn(self) -> None:
        """Drop any forced plan and return to the ordinary one."""
        self._turn_override = None

    def escalate_turn(self, skill: str = "") -> TurnPlan | None:
        """Force the next question onto ``skill`` at a higher difficulty.

        Used when a strong answer earns an escalation. Returns the plan that was
        applied, or ``None`` when there is no focus skill to escalate on, in
        which case the ordinary plan stands.
        """
        base = self.current_turn()
        focus = (skill or base.focus_skill or "").strip()
        if not focus:
            return None
        ladder = list(DIFFICULTY_ORDER)
        try:
            index = ladder.index(base.difficulty)
        except ValueError:
            index = 0
        harder = ladder[min(index + 1, len(ladder) - 1)]
        plan = TurnPlan(
            focus_skill=focus,
            focus_status=base.focus_status,
            focus_type=base.focus_type,
            difficulty=harder,
            category=base.category,
            question_type=base.question_type,
        )
        self.set_next_turn(plan)
        logger.info(
            "escalating to %s on %s (was %s)", harder, focus, base.difficulty
        )
        return plan

    def _accept(
        self,
        question: str,
        latency_ms: int = 0,
        turn: TurnPlan | None = None,
        is_followup: bool = False,
    ) -> None:
        """Record a served question and the focus it covered.

        The turn is taken from the queue entry when there is one, so the focus
        history reflects the question actually asked rather than a re-derived
        guess.
        """
        if is_followup:
            # A follow-up drills the skill of the question it follows, so it must
            # not consume a slot in the skill rotation.
            if self._focus_history:
                focus = self._focus_history[-1]
            else:
                focus = next_turn_plan(self.context, 1, []).focus_pair()
        else:
            plan = turn or next_turn_plan(self.context, len(self.asked) + 1, self._focus_history)
            focus = plan.focus_pair()
        self.asked.append(question)
        self._focus_history.append(focus)
        self._last_latency_ms = latency_ms

    # -- rolling pre-generation queue --------------------------------------- #
    def _target_depth(self) -> int:
        """How many upcoming questions should be ready.

        Capped twice: by the remaining interview time, so a long interview never
        burns minutes of CPU on questions the candidate cannot reach, and by the
        question cap for the legacy fixed-count mode.
        """
        depth = max(1, int(QUESTION_PREFETCH_DEPTH or 1))
        if self.total_questions:
            outstanding = self.total_questions - len(self.asked) - len(self._queue)
            if outstanding <= 0:
                return 0
            depth = min(depth, outstanding)
        if not self.duration_seconds:
            return depth
        remaining = self.time_remaining()
        if remaining is None:
            return depth
        if remaining <= max(0, int(INTERVIEW_MIN_REMAINING_SECONDS or 0)):
            return 0
        per_question = max(30, int(INTERVIEW_SECONDS_PER_QUESTION or 150))
        usable = int(remaining // per_question) + 1
        return max(1, min(depth, usable))

    def _projected_state(self) -> tuple[list[str], TurnPlan]:
        """Planning inputs for the next queued question.

        Includes questions that are already queued but not yet asked, so a queue
        of N questions behaves like N sequential turns instead of N copies of the
        same turn. Without this, a rolling queue would generate repeats and
        lose the skill rotation.
        """
        asked = list(self.asked)
        history = list(self._focus_history)
        for item in self._queue:
            if item.question:
                asked.append(item.question)
            if item.turn is not None:
                history.append(item.turn.focus_pair())
        turn = next_turn_plan(self.context, len(asked) + 1, history)
        return asked, turn

    def prefetch_next(self) -> None:
        """Make sure the background queue is running and topped up.

        Non-blocking: this only wakes the worker, which fills the queue up to
        ``_target_depth()`` on its own thread. Calling this is an explicit request
        for pre-generation, so it also revives a worker that a previous
        ``cancel_prefetch()`` stopped - otherwise the queue could never restart
        once cancelled.
        """
        with self._queue_cond:
            self._worker_stop = False
            self._queue_failures = 0
        self._start_worker()

    def pause_prefetch(self) -> None:
        """Stop background generation without discarding queued questions.

        The local model serves one request at a time, so a prefetch running
        while the candidate is waiting on their mark roughly doubles the wait:
        measured 41 s for an assessment with the worker running against 13-18 s
        with the machine to itself. The assessment is the critical path, so the
        worker is suspended for its duration and restarted by
        :meth:`resume_prefetch`.

        Unlike :meth:`cancel_prefetch` this keeps everything already generated,
        so a question that is ready to serve instantly stays ready.
        """
        with self._queue_cond:
            self._prefetch_paused = True
            self._queue_cond.notify_all()

    def resume_prefetch(self) -> None:
        """Restart a paused prefetch worker."""
        with self._queue_cond:
            self._prefetch_paused = False
            self._queue_cond.notify_all()
        self.prefetch_next()

    @property
    def prefetch_paused(self) -> bool:
        return bool(self._prefetch_paused)

    def _start_worker(self) -> None:
        with self._queue_cond:
            self._queue_cond.notify_all()
            if self._worker_stop:
                return
            if self._worker is not None and self._worker.is_alive():
                return
        worker = threading.Thread(
            target=self._worker_loop, daemon=True, name="question-prefetch"
        )
        self._worker = worker
        worker.start()

    def _worker_loop(self) -> None:
        """Fill the queue one question at a time until it is full or stopped.

        A single worker is deliberate: the local model serves one request at a
        time, so parallel workers would not generate faster, they would only
        queue behind each other and waste the ordering guarantees.
        """
        while True:
            with self._queue_cond:
                while True:
                    if self._worker_stop:
                        return
                    if self._prefetch_paused:
                        # Suspended (an assessment is on the critical path). Wait
                        # to be resumed rather than burning a model call the
                        # candidate is currently blocked on.
                        self._queue_cond.wait(timeout=0.2)
                        continue
                    target = self._target_depth()
                    if target > 0 and len(self._queue) < target:
                        break
                    # Queue is full (or the clock ran out): idle briefly, then
                    # re-check the stop flag and the remaining time.
                    self._queue_cond.wait(timeout=0.5)
                if self._worker_stop:
                    return
                asked_snapshot, turn = self._projected_state()
                item = _QueueItem(turn=turn)
                self._queue.append(item)

            started = time.monotonic()
            question = ""
            error = ""
            # One generation attempt per slot, deliberately. ``generate_question``
            # may already have spent up to QUESTION_MAX_RETRIES model calls
            # before returning a near-miss repeat, so retrying the *slot* on top
            # of that multiplies the cost: a looping model burned nine calls and
            # ~99s for a single question. A repeat is therefore dropped and the
            # loop simply generates another slot.
            try:
                question = generate_question(
                    self.context,
                    turn=turn,
                    asked_questions=asked_snapshot,
                    model=self.model,
                )
            except (OllamaError, QuestionGenerationError) as exc:
                error = str(exc)
                self._failed_turns.append(error)
            except Exception as exc:  # never let a worker thread kill the interview
                error = f"prefetch failed: {exc}"
            if not error and is_duplicate_question(question, asked_snapshot):
                error = f"the pre-generated question repeated an earlier question: {question}"
                logger.warning("%s (slot dropped)", error)
                question = ""

            if error:
                # A failed item must never sit in the queue: drop it and let the
                # loop try again. Sustained failure stops the worker instead of
                # spinning forever, because a worker that keeps regenerating a
                # question nobody can use is worse than no worker at all:
                # ``next_question`` falls back to generating on demand, so the
                # interview continues, just without the latency hiding.
                #
                # Repeats count towards the same budget as transport errors. Once
                # the model has looped this many times, pre-generated questions
                # have no value, so keeping the worker alive only burns CPU. A
                # single success resets the counter, and ``cancel_prefetch()``
                # clears it, so a temporary bad stretch is recoverable.
                with self._queue_cond:
                    if item in self._queue:
                        self._queue.remove(item)
                    self._queue_failures += 1
                    give_up = self._queue_failures >= max(
                        1, int(QUESTION_PREFETCH_MAX_FAILURES or 3)
                    )
                    if give_up:
                        self._prefetch_error = error
                        self._worker_stop = True
                    self._queue_cond.notify_all()
                item.error = error
                item.ready = True
                item.event.set()
                if give_up:
                    logger.error(
                        "Prefetch worker stopped after %d consecutive failures: %s",
                        self._queue_failures,
                        error,
                    )
                    return
                time.sleep(0.5)
                continue

            with self._queue_cond:
                item.question = question
                item.latency_ms = int((time.monotonic() - started) * 1000)
                item.ready = True
                self._queue_failures = 0
                self._last_prefetch_latency_ms = item.latency_ms
                self._queue_cond.notify_all()
            item.event.set()
            logger.info(
                "Pre-generated queued question (%d/%d, focus %s/%s) in %d ms",
                len(self._queue),
                max(1, self._target_depth()),
                turn.focus_skill or "-",
                turn.focus_status,
                item.latency_ms,
            )

    def _take_queued(self) -> str | None:
        """Pop and serve the head of the queue, or ``None`` to generate on demand.

        Waits for an in-flight head rather than starting a second model call for
        the same question: the local model serialises requests, so a parallel
        attempt would only queue behind the worker and double the wait.
        """
        # Bound the number of discarded entries. Without this the loop can spin
        # forever: the worker refills each slot it empties, so a model that keeps
        # producing repeats would never let the queue run dry and the interview
        # would hang instead of falling back to generating on demand.
        discard_budget = max(2, int(QUESTION_PREFETCH_DEPTH or 1))
        discarded = 0
        while True:
            with self._queue_cond:
                if not self._queue:
                    return None
                item = self._queue[0]

            if not item.ready:
                item.event.wait(timeout=1.0)
                if not item.ready:
                    with self._queue_cond:
                        worker_alive = self._worker is not None and self._worker.is_alive()
                        if not worker_alive and item in self._queue:
                            # Worker died without filling this slot: take it over
                            # rather than waiting for an event nobody will set.
                            self._queue.remove(item)
                            self._queue_cond.notify_all()
                    if not item.ready:
                        continue

            with self._queue_cond:
                if not self._queue or self._queue[0] is not item:
                    continue
                self._queue.pop(0)
                self._queue_cond.notify_all()
            served = self._serve(item)
            if served is not None:
                return served
            # A duplicate or empty entry: drop it and try the next, but give up
            # and generate on demand once too many have been discarded.
            discarded += 1
            if discarded > discard_budget:
                logger.warning(
                    "Discarded %d unusable queued questions; generating on demand",
                    discarded,
                )
                return None

    def _serve(self, item: _QueueItem) -> str | None:
        """Validate and record a dequeued item. ``None`` means "try the next"."""
        question = (item.question or "").strip()
        if not question:
            return None
        if is_duplicate_question(question, self.asked):
            # Safety net: the projected plan should already prevent this, but a
            # 4B model can still loop, and a repeat is worse than a fresh ask.
            logger.info("Discarding pre-generated duplicate question: %s", question[:60])
            return None
        self._accept(
            question,
            item.latency_ms,
            item.turn,
            is_followup=item.is_followup,
        )
        self.prefetch_next()
        return question

    def enqueue_followup(self, question: str, parent_question: str = "") -> bool:
        """Queue a follow-up so it is asked **next**, ahead of pre-generated work.

        Already-generated questions are not discarded: they stay queued and are
        asked after the follow-up. This is what lets an interviewer drill into
        the candidate's answer to question N without throwing away the questions
        already prepared for N+1..N+3.
        """
        text = (question or "").strip()
        if not text:
            return False
        item = _QueueItem(turn=None, is_followup=True, parent_question=parent_question or "")
        item.question = text
        item.ready = True
        with self._queue_cond:
            self._queue.insert(0, item)
            # A follow-up re-opens the queue even if the worker had given up.
            self._worker_stop = False
            self._prefetch_error = ""
            self._queue_failures = 0
            self._queue_cond.notify_all()
        self._start_worker()
        logger.info(
            "Queued follow-up ahead of %d pre-generated question(s): %s",
            len(self.queued_questions()) - 1,
            text[:60],
        )
        return True

    def queue_depth(self) -> int:
        with self._queue_cond:
            return len(self._queue)

    def queued_questions(self) -> list[str]:
        with self._queue_cond:
            return [item.question for item in self._queue if item.question]

    def prefetch_ready(self) -> bool:
        """True when the next question can be served without a model call."""
        with self._queue_cond:
            return bool(self._queue and self._queue[0].ready)

    def prefetch_error(self) -> str:
        with self._queue_cond:
            return self._prefetch_error

    def cancel_prefetch(self) -> None:
        """Stop the worker and drop all queued work (interview ended/reset)."""
        with self._queue_cond:
            self._worker_stop = True
            pending = list(self._queue)
            self._queue.clear()
            self._queue_cond.notify_all()
        # Release anything blocked on an in-flight item so no thread is stranded.
        for item in pending:
            if not item.ready:
                item.error = "prefetch cancelled"
                item.ready = True
                item.event.set()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        with self._queue_cond:
            self._worker = None

    @property
    def _prefetch(self) -> dict | None:
        """Head of the queue as a dict, for older callers/tests."""
        with self._queue_lock:
            return self._queue[0].as_dict() if self._queue else None

    def generate_all(self) -> list[str]:
        """Legacy helper: generate until the time budget or soft cap is reached."""
        questions: list[str] = []
        while self.should_continue():
            questions.append(self.next_question())
        return questions

    def record_answer(self, question: str, answer: str = "", score: float | None = None) -> None:
        """Store an answer so later turns can avoid repeating the same ground.

        Phase 7 owns answer assessment and follow-up selection; this only keeps
        the question/answer history that Phase 6 needs for de-duplication.
        """
        self.answers.append({"question": question, "answer": answer, "score": score})

    def reset(self) -> None:
        self.asked.clear()
        self.answers.clear()
        self._failed_turns.clear()
        self._focus_history.clear()
        self._turn_override = None
        self.cancel_prefetch()
        self.started_at = time.monotonic()

    def status(self) -> dict:
        """Diagnostics for the UI/logs (no question content beyond the count)."""
        remaining = self.time_remaining()
        return {
            "model": self.model or "",
            "timed": bool(self.duration_seconds),
            "duration_seconds": self.duration_seconds,
            "elapsed_seconds": self.elapsed_seconds(),
            "time_remaining_seconds": remaining,
            "total_questions": self.total_questions,
            "generated": len(self.asked),
            "answered": len(self.answers),
            "progress_pct": self.progress,
            "last_latency_ms": self._last_latency_ms,
            "prefetch_ready": self.prefetch_ready(),
            "queue_depth": self.queue_depth(),
            "queue_target": self._target_depth(),
            "last_prefetch_latency_ms": self._last_prefetch_latency_ms,
            "failures": len(self._failed_turns),
        }
