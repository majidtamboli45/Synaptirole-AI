from PySide6.QtCore import (
    Property,
    QObject,
    QMetaObject,
    QThread,
    QTimer,
    Signal,
    Slot,
    Qt,
    Q_ARG,
)
from uuid import uuid4
import json
import re
import sys
import threading
import time
from pathlib import Path

from app.authentication import authenticate_user, register_user
from app.authentication.jwt_manager import create_token, verify_token
from app import config
from app.database import init_db
from app.database.repository import UserRepository
from app.utils import get_logger
from app.utils.file_handler import save_upload, delete_file, get_file_info, get_file_size_mb
from app.resume.resume_analyzer import analyze_resume
from app.job.jd_parser import parse_job_description


logger = get_logger("app_controller")


def _get_data_dir() -> Path:
    """
    Returns the directory used for application data.

    When packaged:
        <application>/data

    During development:
        <project>/data
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "data"

    return Path(__file__).resolve().parent.parent / "data"


def _partial_question_text(buffer: str) -> str:
    """Best-effort question text from a partial ``{"question": "..."}`` stream.

    Returns "" until the key and its opening quote have arrived, so raw JSON
    fragments are never shown in the UI.
    """
    text = buffer or ""
    match = re.search(r'"question"\s*:\s*"(.*)$', text, re.S)
    if not match:
        return ""
    text = match.group(1)
    text = text.rsplit('"}', 1)[0]
    try:
        text = json.loads('"' + text)
    except Exception:
        pass
    return text.strip()


class AppController(QObject):

    # ---------------------------------------------------------
    # Signals
    # ---------------------------------------------------------

    loginSuccess = Signal()
    logoutRequested = Signal()

    toastMessage = Signal(
        str,
        arguments=["message"]
    )

    pageRequested = Signal(
        str,
        arguments=["page"]
    )

    currentPageChanged = Signal()

    skillAnalysisChanged = Signal()

    analysisBusyChanged = Signal()

    skillAnalysisReady = Signal(
        str,
        arguments=["json"]
    )

    skillAnalysisFailed = Signal(
        str,
        str,
        arguments=["title", "message"]
    )

    errorOccurred = Signal(
        str,
        str,
        arguments=["title", "message"]
    )

    userChanged = Signal()

    resumeUploaded = Signal()
    jdUploaded = Signal()
    resumeParsed = Signal()
    jdParsed = Signal()
    documentsChanged = Signal()

    interviewStateChanged = Signal()

    interviewFinished = Signal(
        int,
        arguments=["interviewId"]
    )

    # ---------------------------------------------------------
    # Constructor
    # ---------------------------------------------------------

    def __init__(self, parent=None):
        super().__init__(parent)

        self._currentPage = "login"
        self._user = None
        self._user_id = None
        self._remember_token = None
        self._skill_analysis_json = ""

        self._analysis_lock = threading.Lock()
        self._analysis_running = False
        self._analysis_rerun = False
        self._analysis_busy = False
        self._init_interview_state()

        self._resume_path = None
        self._resume_data = None
        self._jd_path = None
        self._jd_data = None

        init_db()
        self._load_remember_token()

        self.skillAnalysisReady.connect(self._apply_skill_analysis)
        self.skillAnalysisFailed.connect(self._handle_skill_analysis_error)

        self._start_background_warmup()

    # ---------------------------------------------------------
    # Background asset warm-up (latency fix)
    # ---------------------------------------------------------

    def _start_background_warmup(self):
        """Pre-load shared NLP / ontology assets off the GUI thread.

        spaCy (skill NER) and the ESCO/O*NET ontology index are needed as soon
        as the first resume or JD is parsed. Warming them in daemon threads at
        startup removes their load cost from the upload / analysis path. The
        threads never touch the GUI and never block it.
        """
        def _warm():
            try:
                from app.nlp.pipeline import get_nlp
                get_nlp()
            except Exception as exc:
                logger.warning("Background spaCy warm-up failed: %s", exc)
            try:
                from app.skills.ontology import load_ontology
                load_ontology()
            except Exception as exc:
                logger.warning("Background ontology warm-up failed: %s", exc)

        threading.Thread(target=_warm, daemon=True, name="asset-warmup").start()
        # The RAG embedding model costs ~14 s to cold-load and the FAISS indexes
        # are read on first use. Both sit on the answer-assessment path, so they
        # are warmed here too; until they are ready the assessment simply grades
        # from the model's own knowledge.
        #
        # The load is CPU-heavy, and at startup it would otherwise collide with
        # the first question's prefix warm - the one place where latency is
        # user-visible within seconds. Nothing needs RAG until the first answer
        # is submitted, by which time the candidate has read and answered a
        # question, so the warm-up waits briefly and loses no readiness.
        try:
            from app.rag.grounding import warm as warm_rag

            def _delayed_rag_warm():
                time.sleep(config.RAG_WARMUP_DELAY_SECONDS)
                warm_rag()

            threading.Thread(
                target=_delayed_rag_warm, daemon=True, name="rag-warmup"
            ).start()
        except Exception as exc:
            logger.warning("Background RAG warm-up failed: %s", exc)

    def _warm_sbert(self):
        """Pre-load the Sentence-BERT embedding model off the GUI thread.

        Called once both documents are parsed so the skill-analysis worker does
        not have to pay the multi-second model load when it starts.
        ``sbert_model.get_model`` is idempotent, exception-safe and
        lock-guarded, so overlapping with the worker thread is harmless.
        """
        def _warm():
            try:
                from app.skills import sbert_model
                sbert_model.get_model()
            except Exception as exc:
                logger.warning("Background SBERT warm-up failed: %s", exc)

        threading.Thread(target=_warm, daemon=True, name="sbert-warmup").start()

    @Slot()
    def prepareInterviewModel(self):
        """Prime the model's cache with the exact first-question prompt.

        Called when the interview **setup** screen becomes visible, before the
        candidate presses Start. This is the whole point: the first question is
        the slowest request in the interview because its ~1,500-token prompt is
        prefilled cold, and doing that prefill here overlaps it with the time the
        candidate spends reviewing the setup and choosing a duration. Measured
        locally, it takes a 24.9 s cold prefill down to 0.25 s.

        Doing it here rather than after Start is essential. If it ran after the
        Start button, the prefill would simply be paid a few seconds earlier and
        the total wait would be unchanged (measured 62.8 s either way).

        Safe to call repeatedly: it is guarded, and it is a background thread so
        the GUI never blocks. It also loads the model weights, so a subsequent
        ``startInterview`` is fast.
        """
        if not self._resume_data or not self._jd_data:
            return  # nothing to warm against yet; startInterview will warm it
        if (self._resume_data or {}).get("error") or (self._jd_data or {}).get("error"):
            return

        now = time.monotonic()
        with self._interview_lock:
            # Ollama keeps the cache for OLLAMA_KEEP_ALIVE; 120s of slack below
            # that bound keeps us from re-paying a prefill we can still use.
            if self._prefix_warmed_at and (now - self._prefix_warmed_at) < 120.0:
                return
            self._prefix_warmed_at = now
            self._prefix_warm_running = True

        def _warm():
            try:
                context = self._build_interview_context()
                from app.llm.question_generator import warm_question_prefix

                if not warm_question_prefix(context):
                    with self._interview_lock:
                        self._prefix_warmed_at = None  # allow a retry later
            except Exception as exc:
                logger.info("prefix warm-up skipped: %s", exc)
                with self._interview_lock:
                    self._prefix_warmed_at = None
            finally:
                with self._interview_lock:
                    self._prefix_warm_running = False

        threading.Thread(target=_warm, daemon=True, name="prefix-warmup").start()

    # ---------------------------------------------------------
    # Remember Me
    # ---------------------------------------------------------

    def _remember_token_file(self) -> Path:
        return _get_data_dir() / "remember_token.json"

    def _load_remember_token(self):
        import json

        token_file = self._remember_token_file()

        if not token_file.exists():
            return

        try:
            with open(token_file, "r", encoding="utf-8") as file:
                data = json.load(file)

            token = data.get("token")

            if not token:
                return

            payload = verify_token(token)

            if not payload:
                self._clear_remember_token()
                return

            user_id = payload.get("user_id")

            if not user_id:
                self._clear_remember_token()
                return

            user = UserRepository.get_by_id(user_id)

            if user:
                self._remember_token = token
                self._set_user(user)
                self._currentPage = "dashboard"

        except Exception as exc:
            logger.warning(
                "Failed to load remember token: %s",
                exc
            )

    def _save_remember_token(self, token: str):
        import json

        token_file = self._remember_token_file()

        try:
            token_file.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            with open(token_file, "w", encoding="utf-8") as file:
                json.dump(
                    {"token": token},
                    file
                )

            self._remember_token = token

        except Exception as exc:
            logger.warning(
                "Failed to save remember token: %s",
                exc
            )

    def _clear_remember_token(self):
        token_file = self._remember_token_file()

        try:
            if token_file.exists():
                token_file.unlink()

        except Exception as exc:
            logger.warning(
                "Failed to clear remember token: %s",
                exc
            )

        self._remember_token = None

    # ---------------------------------------------------------
    # User
    # ---------------------------------------------------------

    def _set_user(self, user):
        self._user = user
        self._user_id = user.id

        self.userChanged.emit()

    def _clear_user(self):
        self._user = None
        self._user_id = None

        self.userChanged.emit()

    # ---------------------------------------------------------
    # QML Properties
    # ---------------------------------------------------------

    @Property(str, notify=userChanged)
    def userName(self):
        return self._user.name if self._user else ""

    @Property(str, notify=userChanged)
    def userRole(self):
        return self._user.role if self._user else ""

    @Property(str, notify=userChanged)
    def userEmail(self):
        return self._user.email if self._user else ""

    @Property(str, notify=userChanged)
    def userPhone(self):
        return self._user.phone if self._user else ""

    @Property(str, notify=userChanged)
    def userLocation(self):
        return self._user.location if self._user else ""

    @Property(str, notify=userChanged)
    def memberSince(self):
        if (
            self._user
            and getattr(self._user, "created_at", None)
        ):
            return self._user.created_at.split(" ")[0]

        return ""

    @Property(str, notify=userChanged)
    def accountStatus(self):
        return "Active" if self._user else ""

    @Property(bool, notify=userChanged)
    def isLoggedIn(self):
        return self._user is not None

    # ---------------------------------------------------------
    # Current Page
    # ---------------------------------------------------------

    def _get_current_page(self):
        return self._currentPage

    def _set_current_page(self, page):
        if self._currentPage == page:
            return

        self._currentPage = page
        self.currentPageChanged.emit()
        self.pageRequested.emit(page)

    currentPage = Property(
        str,
        _get_current_page,
        _set_current_page,
        notify=currentPageChanged
    )

    # ---------------------------------------------------------
    # Navigation
    # ---------------------------------------------------------

    @Slot(str)
    def navigate(self, page):
        self.currentPage = page

    @Slot()
    def showSignup(self):
        """
        Used by QML when the user wants to open signup.

        The actual login/signup UI is handled by login.qml
        using signupMode, so we don't navigate to another
        page here.
        """
        self.toastMessage.emit(
            "Create your account to continue."
        )

    @Slot()
    def showLogin(self):
        self.currentPage = "login"

    # ---------------------------------------------------------
    # Skill Gap Analysis (Phase 5)
    # ---------------------------------------------------------

    def _set_analysis_busy(self, busy: bool):
        if self._analysis_busy != busy:
            self._analysis_busy = busy
            self.analysisBusyChanged.emit()

    @Property(bool, notify=analysisBusyChanged)
    def analysisBusy(self) -> bool:
        """True while a skill-gap analysis is running on the worker thread."""
        return self._analysis_busy

    @Slot()
    def refreshSkillAnalysis(self):
        """Run the skill-gap pipeline off the GUI thread.

        Only produces a result once a resume AND a job description have
        been parsed successfully (``documentsReady``). The SBERT model
        load + embedding pipeline can take many seconds, so it runs on a
        daemon worker thread and the result is delivered back on the GUI
        thread via ``skillAnalysisReady``. Re-entrant calls while a run
        is in flight collapse into a single follow-up.
        """
        if not self.documentsReady:
            return

        with self._analysis_lock:
            if self._analysis_running:
                self._analysis_rerun = True
                return
            self._analysis_running = True

        self._set_analysis_busy(True)

        threading.Thread(
            target=self._run_skill_analysis,
            args=(self._user_id,),
            daemon=True,
        ).start()

    def _run_skill_analysis(self, user_id):
        try:
            from app.recommendation.dashboard_service import dashboard_json_for_skills

            resume_skills: list[str] = []
            required_skills: list[str] = []
            preferred_skills: list[str] = []

            if self._resume_data and "error" not in self._resume_data:
                resume_skills = list(self._resume_data.get("skills") or [])

            if self._jd_data and "error" not in self._jd_data:
                from app.job.job_analyzer import extract_preferred_skills

                jd_skills = list(self._jd_data.get("skills") or [])
                preferred = list(
                    extract_preferred_skills(
                        self._jd_data.get("cleaned_text") or ""
                    ) or []
                )
                preferred_lower = {s.strip().lower() for s in preferred}

                pref_skills = [
                    s for s in jd_skills if s.lower() in preferred_lower
                ]

                if pref_skills:
                    preferred_skills = pref_skills
                    required_skills = [
                        s for s in jd_skills if s.lower() not in preferred_lower
                    ]
                else:
                    preferred_skills = []
                    required_skills = jd_skills

            self.skillAnalysisReady.emit(
                dashboard_json_for_skills(
                    resume_skills,
                    required_skills,
                    preferred_skills,
                    user_id,
                )
            )
        except Exception as exc:
            logger.exception("Skill analysis failed")
            self.skillAnalysisFailed.emit(
                "Skill Analysis Failed",
                "Unable to compute the skill gap analysis.",
            )
        finally:
            with self._analysis_lock:
                self._analysis_running = False
                rerun = self._analysis_rerun
                self._analysis_rerun = False
            self._set_analysis_busy(False)
            if rerun:
                self.refreshSkillAnalysis()

    def _clear_skill_analysis(self):
        if self._skill_analysis_json:
            self._skill_analysis_json = ""
            self.skillAnalysisChanged.emit()

    def _apply_skill_analysis(self, analysis_json):
        self._skill_analysis_json = analysis_json
        self.skillAnalysisChanged.emit()

    def _handle_skill_analysis_error(self, title, message):
        self._skill_analysis_json = ""
        self.skillAnalysisChanged.emit()
        self.showError(title, message)

    @Property(str, notify=skillAnalysisChanged)
    def skillAnalysisJson(self):
        return self._skill_analysis_json

    @Property(str, notify=skillAnalysisChanged)
    def jobFitPct(self):
        try:
            import json
            data = json.loads(self._skill_analysis_json or "{}")
            return str(data.get("job_fit_pct", 0))
        except Exception:
            return "0"

    @Property(str, notify=skillAnalysisChanged)
    def matchedPct(self):
        try:
            import json
            data = json.loads(self._skill_analysis_json or "{}")
            return str(data.get("matched_pct", 0))
        except Exception:
            return "0"

    @Property(int, notify=skillAnalysisChanged)
    def gapCount(self):
        try:
            import json
            data = json.loads(self._skill_analysis_json or "{}")
            return int(data.get("gap_count", 0))
        except Exception:
            return 0

    @Property(str, notify=skillAnalysisChanged)
    def skillGapSummary(self):
        try:
            import json
            data = json.loads(self._skill_analysis_json or "{}")
            return (
                f"{data.get('matched_count', 0)} matched, "
                f"{data.get('partial_count', 0)} partial, "
                f"{data.get('gap_count', 0)} gap"
            )
        except Exception:
            return ""

    @Property(bool, notify=skillAnalysisChanged)
    def hasAnalysis(self):
        return bool(self._skill_analysis_json)

    # ---------------------------------------------------------
    # Phase 6: time-based adaptive interview (local Ollama)
    # ---------------------------------------------------------
    def _init_interview_state(self):
        self._interview_lock = threading.Lock()
        self._interview_manager = None
        self._interview_running = False
        self._interview_active = False
        self._interview_busy = False
        self._interview_question = ""
        self._interview_partial = ""
        self._interview_index = 0
        self._interview_answered = 0
        self._interview_remaining = 0
        self._interview_budget = 0
        self._interview_status = ""
        self._interview_last_latency_ms = 0
        self._interview_partial_timer = None
        # Prefix-cache warm-up bookkeeping (see prepareInterviewModel).
        self._prefix_warmed_at = None
        self._prefix_warm_running = False
        self._interview_watchdog = None

    @Property(bool, notify=interviewStateChanged)
    def interviewActive(self) -> bool:
        return self._interview_active

    @Property(bool, notify=interviewStateChanged)
    def interviewBusy(self) -> bool:
        """True while the local model is producing the next question."""
        return self._interview_busy

    @Property(str, notify=interviewStateChanged)
    def interviewQuestion(self) -> str:
        return self._interview_question

    @Property(str, notify=interviewStateChanged)
    def interviewPartial(self) -> str:
        """Question text as it streams in, so the UI never shows a blank card."""
        return self._interview_partial

    @Property(int, notify=interviewStateChanged)
    def interviewQuestionIndex(self) -> int:
        return self._interview_index

    @Property(int, notify=interviewStateChanged)
    def interviewAnsweredCount(self) -> int:
        return self._interview_answered

    @Property(int, notify=interviewStateChanged)
    def interviewTimeRemaining(self) -> int:
        return self._interview_remaining

    @Property(int, notify=interviewStateChanged)
    def interviewBudgetSeconds(self) -> int:
        return self._interview_budget

    @Property(str, notify=interviewStateChanged)
    def interviewStatus(self) -> str:
        return self._interview_status

    @Property(int, notify=interviewStateChanged)
    def interviewLastLatencyMs(self) -> int:
        return self._interview_last_latency_ms

    @Property(str, notify=interviewStateChanged)
    def interviewModelStatus(self) -> str:
        """Human-readable model state, shown before starting."""
        from app.llm import provider as llm_provider

        backend = llm_provider.active_provider()
        status = backend.model_status()
        if status.get("error"):
            return str(status["error"])
        if not status.get("running"):
            if backend.name == "ollama":
                return "Ollama is not running. Start it with 'ollama serve'."
            return f"No usable {backend.name} model is configured."
        suffix = " (local)" if backend.name == "ollama" else f" ({backend.name})"
        return f"{status['resolved_model']}{suffix}"

    def _interview_emit_state(self):
        self.interviewStateChanged.emit()

    def _build_interview_context(self):
        """Resume + JD + Phase 4/5 skill matching -> InterviewContext."""
        from app.llm.question_prompt import InterviewContext

        resume = dict(self._resume_data or {})
        jd = dict(self._jd_data or {})
        resume.pop("error", None)
        jd.pop("error", None)

        matching: dict = {}
        try:
            analysis = json.loads(self._skill_analysis_json or "{}")
        except Exception:
            analysis = {}
        if analysis:
            matching = {
                "matched_skills": list(analysis.get("matched_skills") or []),
                "partial_skills": list(analysis.get("partial_skills") or []),
                "gap_skills": list(analysis.get("gap_skills") or []),
                "priority_rankings": list(analysis.get("priority_rankings") or []),
            }
        if not any(matching.values()):
            from app.recommendation.priority_ranking import compute_weighted_skill_gap

            try:
                result = compute_weighted_skill_gap(
                    list(resume.get("skills") or []),
                    list(jd.get("skills") or []),
                    [],
                )
            except Exception:
                result = {}
            matching = {
                "matched_skills": list(result.get("matched_skills") or []),
                "partial_skills": list(result.get("partial_skills") or []),
                "gap_skills": list(result.get("gap_skills") or []),
                "priority_rankings": list(result.get("priority_rankings") or []),
            }

        # The three status lists are what the focus planner reads, and they can
        # still be missing when the analysis payload is shaped differently. The
        # per-skill status is already present on `priority_rankings`, so derive
        # them rather than letting the whole interview run with no focus skill.
        if not (matching.get("matched_skills") or matching.get("partial_skills")
                or matching.get("gap_skills")):
            derived: dict[str, list[str]] = {"matched": [], "partial": [], "gap": []}
            for item in matching.get("priority_rankings") or []:
                skill = str((item or {}).get("skill") or "").strip()
                status = str((item or {}).get("status") or "").strip().lower()
                if skill and status in derived:
                    derived[status].append(skill)
            for status, key in (("matched", "matched_skills"), ("partial", "partial_skills"),
                                ("gap", "gap_skills")):
                if derived[status]:
                    matching[key] = derived[status]
            if any(derived.values()):
                logger.info(
                    "Focus planner: derived skill buckets from priority_rankings "
                    "(%d matched, %d partial, %d gap)",
                    len(derived["matched"]), len(derived["partial"]), len(derived["gap"]),
                )

        role = (
            jd.get("title")
            or self.jdTitle
            or resume.get("current_role")
            or "Software Developer"
        )
        return InterviewContext.from_documents(resume, jd, matching, target_role=role)

    @Slot(int, result=str)
    def startInterview(self, minutes: int = 0) -> str:
        """Start a **time-based** interview. Returns "" on success, else an error."""
        if self._interview_running:
            return "An interview is already starting."
        if self._interview_active:
            return "An interview is already in progress."
        if not self._user_id:
            # Fail here, on the GUI thread, so the dialog is actually shown.
            # Letting it reach the worker raised NOT NULL (interviews.user_id)
            # behind a success return value, leaving a blank interview screen
            # with no error and no question.
            message = "Sign in before starting an interview, then try again."
            self.showError("Not Signed In", message)
            return message

        from app.llm import provider as llm_provider

        backend = llm_provider.active_provider()
        status = backend.model_status()
        if not status.get("running"):
            if backend.name == "ollama":
                message = "Ollama is not running. Start it with 'ollama serve'."
            elif not status.get("configured_model"):
                message = f"No model configured for {backend.name}."
            else:
                message = f"Cannot reach the {backend.name} provider."
            self.showError("Model Unavailable", message)
            return message
        if status.get("error"):
            self.showError("Model Not Available", str(status["error"]))
            return str(status["error"])

        with self._interview_lock:
            self._interview_running = True
        self._interview_busy = True
        self._interview_question = ""
        self._interview_partial = ""
        self._interview_index = 0
        self._interview_answered = 0
        self._interview_status = "Preparing the interview..."
        self._interview_emit_state()

        # Start the countdown on the GUI thread: a QTimer created inside the
        # worker would not be driven by the Qt event loop, so the clock and the
        # automatic end-of-time would silently never fire.
        self._start_interview_watchdog()

        threading.Thread(target=self._run_interview, args=(int(minutes or 0),), daemon=True).start()
        return ""

    def _run_interview(self, minutes: int):
        try:
            from app.interview import InterviewManager
            from app.llm.question_generator import warm_question_prefix

            context = self._build_interview_context()

            # Warm the exact turn-1 prompt. This both loads the weights and
            # primes the prefix cache, so it replaces the old `warmup("hi")`:
            # "hi" is a different prefix, so sending it after this would evict
            # the cache we just paid ~25s to fill. If the setup screen already
            # warmed it, this returns in about two seconds.
            if not warm_question_prefix(context):
                logger.info("question prefix not warm; starting cold")

            manager = InterviewManager()
            interview = manager.start_interview(
                user_id=self._user_id,
                role=context.target_role or "Software Developer",
                skills=list(context.jd_skills or context.resume_skills),
                context=context,
                minutes=minutes or None,
            )
            with self._interview_lock:
                self._interview_manager = manager
                self._interview_active = True
                self._interview_budget = interview.duration_seconds
                self._interview_remaining = interview.duration_seconds
            self._request_next_question()
        except Exception as exc:
            logger.exception("Interview start failed")
            self._stop_interview_watchdog()
            self._interview_status = ""
            self._interview_busy = False
            self._interview_emit_state()
            self.showError("Interview Failed", f"Could not start the interview: {exc}")
        finally:
            # The start is no longer "in flight"; only _interview_active guards
            # the interview from here on, otherwise every later start is blocked.
            with self._interview_lock:
                self._interview_running = False

    def _request_next_question(self, status: str = ""):
        """Ask for the next question on a worker thread (never on the GUI thread).

        ``status`` lets the caller keep an accurate message on screen - a weak
        answer earns a follow-up, and saying so is better than a generic
        "generating" that overwrites whatever the candidate was just told.
        """
        manager = self._interview_manager
        if manager is None:
            return
        if not manager.should_continue():
            self._finish_interview()
            return
        self._interview_busy = True
        self._interview_partial = ""
        self._interview_status = (
            status or "Preparing your next question on your local model..."
        )
        self._interview_emit_state()
        threading.Thread(target=self._generate_next_question, daemon=True).start()

    def _generate_next_question(self):
        from app.interview import InterviewTimeUp

        manager = self._interview_manager
        if manager is None:
            return
        started = time.monotonic()
        buffer: list = []
        last_emit = [0.0]
        def on_delta(piece: str):
            """Runs on the worker thread; signals are queued onto the GUI thread."""
            buffer.append(piece)
            now = time.monotonic()
            if now - last_emit[0] < 0.1:
                return
            last_emit[0] = now
            partial = _partial_question_text("".join(buffer))
            if partial:
                self._interview_partial = partial
                self.interviewStateChanged.emit()

        try:
            question = manager.next_question(persist=True, on_delta=on_delta)
        except InterviewTimeUp:
            # The clock ran out while the model was generating: not an error.
            self._finish_interview()
            return
        except Exception as exc:
            logger.exception("Question generation failed")
            self._interview_busy = False
            self._interview_status = ""
            self._interview_partial = ""
            self._interview_emit_state()
            self.showError("Question Generation Failed", str(exc))
            return
        self._interview_last_latency_ms = int((time.monotonic() - started) * 1000)
        self._interview_question = question
        self._interview_partial = ""
        self._interview_index += 1
        self._interview_busy = False
        self._interview_status = ""
        self._interview_emit_state()
        # Warm the next question while the candidate answers this one.
        manager.prefetch_next()

    @Slot(str)
    def submitInterviewAnswer(self, answer: str):
        """Record the answer and move to the next question (or finish on time)."""
        manager = self._interview_manager
        if manager is None or not self._interview_active:
            return
        try:
            assessment = manager.submit_answer(
                answer or "", duration=manager.response_seconds()
            )
            if assessment is not None:
                logger.info(
                    "answer assessed: score=%d band=%s uncertain=%s signals=%s",
                    assessment.score,
                    assessment.band,
                    assessment.uncertain,
                    "; ".join(assessment.signals) or "-",
                )
        except Exception:
            logger.exception("Failed to store the interview answer")
        self._interview_answered += 1
        self._interview_emit_state()
        if not manager.should_continue():
            self._finish_interview()
            return
        self._start_answer_assessment()

    def _start_answer_assessment(self):
        """Grade the last answer on a worker thread, then ask the next question.

        The mark decides what comes next (follow-up on the same skill, advance,
        or escalate), so the next question cannot be requested until this lands.
        Both the assessment and the follow-up generation it may trigger are
        model calls, so the GUI stays responsive throughout.
        """
        manager = self._interview_manager
        if manager is None or not manager.has_pending_assessment():
            self._request_next_question()
            return
        self._interview_busy = True
        self._interview_status = (
            "Answer received. Please wait - we are evaluating your answer..."
        )
        self._interview_emit_state()
        threading.Thread(target=self._run_answer_assessment, daemon=True).start()

    def _run_answer_assessment(self):
        """Worker thread: grade, apply the decision, then move on."""
        manager = self._interview_manager
        if manager is None:
            return
        try:
            decision = manager.assess_pending_answer()
        except Exception:
            logger.exception("Answer assessment failed; advancing normally")
            self._interview_busy = False
            self._interview_status = ""
            self._interview_emit_state()
            self._request_next_question()
            return

        if decision is not None:
            logger.info(
                "adaptive decision: state=%s score=%s reason=%s",
                decision.state,
                decision.technical_score if decision.assessed else "n/a",
                decision.reason,
            )
        # Say what happens next rather than going blank for a beat: a weak answer
        # earns a follow-up, so the candidate is told they are about to be
        # asked something harder on the same topic instead of being left waiting.
        if decision is not None and not manager.should_continue():
            self._interview_busy = False
            self._interview_status = "Evaluation complete. Wrapping up your interview..."
            self._interview_emit_state()
            self._finish_interview()
            return

        followup = bool(
            decision is not None
            and str(getattr(decision.state, "value", decision.state)) == "followup"
        )
        moving_on = (
            "Evaluation complete. Writing a follow-up question on the same topic..."
            if followup
            else "Evaluation complete. Preparing your next question..."
        )
        self._interview_busy = False
        self._interview_emit_state()
        if manager.should_continue():
            self._request_next_question(status=moving_on)

    @Slot()
    def _end_interview_requested(self):
        """Stop the interview itself; QML navigates away separately."""
        self._finish_interview()

    @Slot(int)
    def addInterviewMinutes(self, minutes: int):
        manager = self._interview_manager
        if manager is None:
            return
        with self._interview_lock:
            self._interview_remaining = manager.add_time(minutes)
        self._interview_emit_state()

    def _finish_interview(self, reason: str = "time"):
        manager = self._interview_manager
        with self._interview_lock:
            if not self._interview_active:
                return
            self._interview_active = False
            self._interview_busy = False
            self._interview_status = "Time is up - wrapping up your interview."
        self._stop_interview_watchdog()
        try:
            if manager is not None:
                interview = manager.end_interview()
                self.interviewFinished.emit(interview.id if interview else 0)
        except Exception:
            logger.exception("Failed to finalise the interview")
        self._interview_emit_state()
        if reason == "time":
            # A time-based interview ends itself; take the user to the report.
            self.toastMessage.emit(
                "Time is up. Your answers were saved and a partial report is ready."
            )
            self.currentPage = "reports"

    def _start_interview_watchdog(self):
        self._stop_interview_watchdog()
        timer = QTimer(self)
        timer.setInterval(500)
        timer.timeout.connect(self._tick_interview)
        timer.start()
        self._interview_watchdog = timer

    def _stop_interview_watchdog(self):
        timer = self._interview_watchdog
        self._interview_watchdog = None
        if timer is not None:
            timer.stop()
            try:
                timer.deleteLater()
            except RuntimeError:
                pass

    @Slot()
    def _tick_interview(self):
        """Countdown tick: refresh the clock and stop when the budget is spent."""
        manager = self._interview_manager
        if manager is None:
            return
        remaining = manager.time_remaining()
        if remaining != self._interview_remaining:
            self._interview_remaining = remaining
            self.interviewStateChanged.emit()
        if self._interview_busy:
            # Never cut a generation short; it is cancelled by ending instead.
            return
        if not manager.should_continue():
            self._finish_interview()

    @Slot()
    def refreshInterviewClock(self):
        self._tick_interview()

    # ---------------------------------------------------------
    # Login
    # ---------------------------------------------------------

    @Slot(str, str, bool)
    def login(
        self,
        email: str,
        password: str,
        remember_me: bool = False
    ):
        email = (email or "").strip().lower()

        logger.info("Login request received: email=%s", email)

        if not email:
            self.showError(
                "Login Failed",
                "Please enter your email address."
            )
            return

        if not password:
            self.showError(
                "Login Failed",
                "Please enter your password."
            )
            return

        logger.info("Login password length=%d", len(password))

        logger.info("Calling authenticate_user for %s", email)

        try:
            success, message, user = authenticate_user(
                email,
                password
            )

            logger.info(
                "authenticate_user result: success=%s user_exists=%s message=%s",
                success,
                bool(user),
                message
            )

        except Exception as exc:
            logger.exception("Login error")

            self.showError(
                "Login Failed",
                "An unexpected error occurred while logging in."
            )
            return

        if not success or not user:
            logger.warning(
                "Login failed for %s: %s",
                email,
                message
            )
            self.showError(
                "Login Failed",
                message
            )
            return

        logger.info("Login succeeded for email=%s user_id=%s", email, user.id)

        self._set_user(user)

        try:
            token = create_token(
                user.id,
                user.email
            )

            if remember_me:
                self._save_remember_token(token)
            else:
                self._clear_remember_token()

        except Exception as exc:
            logger.warning(
                "Failed to create login token: %s",
                exc
            )

        logger.info("Navigating to dashboard after login")
        self.currentPage = "dashboard"

        self.loginSuccess.emit()

        self.toastMessage.emit(
            f"Welcome back, {user.name}!"
        )

    # ---------------------------------------------------------
    # Signup
    # ---------------------------------------------------------

    @Slot(str, str, str, bool, str)
    def signup(
        self,
        name: str,
        email: str,
        password: str,
        remember_me: bool = False,
        role: str = ""
    ):
        name = (name or "").strip()
        email = (email or "").strip().lower()
        role = (role or "").strip()

        logger.info(
            "Signup request received: email=%s role=%s",
            email,
            role
        )

        if not name:
            self.showError(
                "Signup Failed",
                "Please enter your full name."
            )
            return

        if not email:
            self.showError(
                "Signup Failed",
                "Please enter your email address."
            )
            return

        if not password:
            self.showError(
                "Signup Failed",
                "Please enter a password."
            )
            return

        logger.info("Signup password length=%d", len(password))

        if not role:
            self.showError(
                "Signup Failed",
                "Please select your role."
            )
            return

        logger.info("Creating user account for %s", email)

        try:
            success, message = register_user(
                name,
                email,
                password,
                role
            )

        except Exception as exc:
            logger.exception("Signup error")

            self.showError(
                "Signup Failed",
                "An unexpected error occurred while creating your account."
            )
            return

        if not success:
            self.showError(
                "Signup Failed",
                message
            )
            return

        logger.info("User account created successfully: %s", email)

        # Automatically login after successful signup
        try:
            success, message, user = authenticate_user(
                email,
                password
            )
        except Exception as exc:
            logger.exception(
                "Signup auto-login error"
            )

            self.showError(
                "Signup Successful",
                "Your account was created. Please login manually."
            )
            return

        if not success or not user:
            self.showError(
                "Signup Successful",
                "Your account was created. Please login manually."
            )
            return

        logger.info("Signup auto-login successful: %s", email)

        self._set_user(user)

        try:
            token = create_token(
                user.id,
                user.email
            )

            if remember_me:
                self._save_remember_token(token)
            else:
                self._clear_remember_token()

        except Exception as exc:
            logger.warning(
                "Failed to create signup token: %s",
                exc
            )

        logger.info("Navigating to dashboard after signup")
        self.currentPage = "dashboard"

        self.loginSuccess.emit()

        self.toastMessage.emit(
            f"Account created! Welcome, {user.name}!"
        )

    # ---------------------------------------------------------
    # Forgot Password
    # ---------------------------------------------------------

    @Slot()
    def showForgotPassword(self):
        self.toastMessage.emit(
            "Password reset flow coming soon."
        )

    # ---------------------------------------------------------
    # Social Login
    # ---------------------------------------------------------

    @Slot()
    def loginWithGoogle(self):
        self._social_login("google")

    @Slot()
    def loginWithGitHub(self):
        self._social_login("github")

    def _social_login(self, provider: str):

        email = (
            f"{provider}_{uuid4().hex[:8]}"
            "@example.com"
        )

        name = f"{provider.capitalize()} User"
        password = "social123"

        try:
            success, message = register_user(
                name,
                email,
                password
            )

            if not success:
                user = UserRepository.get_by_email(email)

                if not user:
                    self.showError(
                        "Social Login Failed",
                        message
                    )
                    return

            success, message, user = authenticate_user(
                email,
                password
            )

        except Exception as exc:
            logger.exception(
                "Social login error"
            )

            self.showError(
                "Social Login Failed",
                "Unable to complete social login."
            )
            return

        if not success or not user:
            self.showError(
                "Login Failed",
                message
            )
            return

        self._set_user(user)

        try:
            token = create_token(
                user.id,
                user.email
            )

            self._save_remember_token(token)

        except Exception as exc:
            logger.warning(
                "Failed to create social login token: %s",
                exc
            )

        self.currentPage = "dashboard"

        self.loginSuccess.emit()

        self.toastMessage.emit(
            f"Welcome back, {user.name}!"
        )

    # ---------------------------------------------------------
    # Logout
    # ---------------------------------------------------------

    @Slot()
    def logout(self):
        self._clear_remember_token()
        self._clear_user()

        self.logoutRequested.emit()

        self.currentPage = "login"

        self.toastMessage.emit(
            "Logged out successfully."
        )

    # ---------------------------------------------------------
    # Utility
    # ---------------------------------------------------------

    @Slot(str)
    def notify(self, message):
        self.toastMessage.emit(message)

    @Slot()
    def downloadData(self):
        self.toastMessage.emit(
            "Preparing your data archive. "
            "Download will start shortly."
        )

    @Slot(str)
    def exportReport(self, fmt):
        self.toastMessage.emit(
            "Report exported as " + fmt + "."
        )

    @Slot()
    def updatePassword(self):
        self.toastMessage.emit(
            "Password updated successfully."
        )

    # ---------------------------------------------------------
    # Profile
    # ---------------------------------------------------------

    @Slot()
    def saveProfile(self):

        if not self._user:
            self.showError(
                "Error",
                "Not logged in."
            )
            return

        try:
            UserRepository.update(self._user)

            self.userChanged.emit()

            self.toastMessage.emit(
                "Profile changes saved successfully."
            )

        except Exception as exc:
            logger.exception(
                "Failed to save profile"
            )

            self.showError(
                "Error",
                "Unable to save profile changes."
            )

    @Slot()
    def saveAccount(self):
        self.saveProfile()

    # ---------------------------------------------------------
    # Delete Account
    # ---------------------------------------------------------

    @Slot()
    def deleteAccount(self):

        if not self._user:
            self.showError(
                "Error",
                "Not logged in."
            )
            return

        try:
            UserRepository.delete(
                self._user.id
            )

            self._clear_remember_token()
            self._clear_user()

            self.logoutRequested.emit()

            self.currentPage = "login"

            self.toastMessage.emit(
                "Account deleted. You have been logged out."
            )

        except Exception as exc:
            logger.exception(
                "Failed to delete account"
            )

            self.showError(
                "Error",
                "Unable to delete account."
            )

    # ---------------------------------------------------------
    # Resume & JD
    # ---------------------------------------------------------

    @Property(bool, notify=documentsChanged)
    def hasResume(self):
        return self._resume_path is not None

    @Property(str, notify=documentsChanged)
    def resumeFileName(self):
        if self._resume_path:
            return self._resume_data.get("file_name", self._resume_path.name) if self._resume_data else self._resume_path.name
        return ""

    @Property(str, notify=documentsChanged)
    def resumeFileSize(self):
        if self._resume_path and self._resume_path.exists():
            size_mb = get_file_size_mb(self._resume_path)
            if size_mb < 1:
                return f"{size_mb * 1024:.0f} KB"
            return f"{size_mb:.2f} MB"
        return ""

    @Property(str, notify=documentsChanged)
    def resumeName(self):
        if self._resume_data:
            return self._resume_data.get("name", "")
        return ""

    @Property(str, notify=documentsChanged)
    def resumeRole(self):
        if self._resume_data:
            return self._resume_data.get("current_role", "")
        return ""

    @Property(str, notify=documentsChanged)
    def resumeExperience(self):
        if self._resume_data:
            return self._resume_data.get("experience_years", "")
        return ""

    @Property(str, notify=documentsChanged)
    def resumeSkills(self):
        if self._resume_data:
            skills = self._resume_data.get("skills", [])
            return ", ".join(skills[:7])
        return ""

    @Property(str, notify=documentsChanged)
    def resumeRawText(self):
        if self._resume_data:
            return self._resume_data.get("raw_text", "")
        return ""

    @Property(str, notify=documentsChanged)
    def resumeStatus(self):
        if self._resume_data and "error" not in self._resume_data:
            return "parsed"
        elif self._resume_data and "error" in self._resume_data:
            return "error"
        elif self._resume_path:
            return "uploaded"
        return "none"

    @Property(bool, notify=documentsChanged)
    def hasJd(self):
        return self._jd_path is not None

    @Property(str, notify=documentsChanged)
    def jdFileName(self):
        if self._jd_path:
            return self._jd_data.get("file_name", self._jd_path.name) if self._jd_data else self._jd_path.name
        return ""

    @Property(str, notify=documentsChanged)
    def jdFileSize(self):
        if self._jd_path and self._jd_path.exists():
            size_mb = get_file_size_mb(self._jd_path)
            if size_mb < 1:
                return f"{size_mb * 1024:.0f} KB"
            return f"{size_mb:.2f} MB"
        return ""

    @Property(str, notify=documentsChanged)
    def jdTitle(self):
        if self._jd_data:
            return self._jd_data.get("title", "")
        return ""

    @Property(str, notify=documentsChanged)
    def jdCompany(self):
        if self._jd_data:
            return self._jd_data.get("company", "")
        return ""

    @Property(str, notify=documentsChanged)
    def jdExperienceRequired(self):
        if self._jd_data:
            return self._jd_data.get("experience_required", "")
        return ""

    @Property(str, notify=documentsChanged)
    def jdEmploymentType(self):
        if self._jd_data:
            return self._jd_data.get("employment_type", "")
        return ""

    @Property(str, notify=documentsChanged)
    def jdSkills(self):
        if self._jd_data:
            skills = self._jd_data.get("skills", [])
            return ", ".join(skills[:7])
        return ""

    @Property(str, notify=documentsChanged)
    def jdRawText(self):
        if self._jd_data:
            return self._jd_data.get("raw_text", "")
        return ""

    @Property(str, notify=documentsChanged)
    def jdStatus(self):
        if self._jd_data and "error" not in self._jd_data:
            return "parsed"
        elif self._jd_data and "error" in self._jd_data:
            return "error"
        elif self._jd_path:
            return "uploaded"
        return "none"

    @Property(bool, notify=documentsChanged)
    def documentsReady(self):
        return (
            self._resume_data is not None
            and "error" not in self._resume_data
            and self._jd_data is not None
            and "error" not in self._jd_data
        )

    @Slot(str, str)
    def uploadResume(self, file_url: str, original_name: str):
        logger.info("Resume upload requested: %s", original_name)

        try:
            from PySide6.QtCore import QUrl
            local_path = QUrl(file_url).toLocalFile()
            file_path = Path(local_path)

            if not file_path.exists():
                self.showError("Upload Failed", f"File not found: {original_name}")
                return

            doc_type = self._classify_file(file_path)

            if doc_type == "jd":
                self.showError(
                    "Wrong File Type",
                    "This looks like a Job Description, not a Resume. "
                    "Please upload your Resume in the Resume section.",
                )
                return
            if doc_type == "unknown":
                self.showError(
                    "Wrong File Type",
                    "Could not identify this document as a Resume. "
                    "Please upload a valid Resume (PDF, DOCX, DOC, TXT).",
                )
                return

            file_bytes = file_path.read_bytes()

            saved_path = save_upload(file_bytes, original_name, subfolder="resumes")

            self._resume_path = saved_path
            self.resumeUploaded.emit()
            self.documentsChanged.emit()

            logger.info("Resume saved: %s", saved_path.name)

            self._clear_skill_analysis()
            self._parse_resume()

        except Exception as exc:
            logger.exception("Resume upload error")
            self.showError("Upload Failed", f"Could not upload resume: {exc}")

    def _classify_file(self, file_path: Path) -> str:
        try:
            from app.resume.text_extractor import extract_text
            from app.utils.document_classifier import classify_document

            extraction = extract_text(file_path)
            return classify_document(extraction.get("cleaned_text", ""))
        except Exception as exc:
            logger.warning(
                "Could not classify file %s: %s",
                file_path.name,
                exc,
            )
            return "unknown"

    def _parse_resume(self):
        if not self._resume_path:
            return

        logger.info("Parsing resume: %s", self._resume_path.name)

        try:
            self._resume_data = analyze_resume(self._resume_path)

            if "error" in self._resume_data:
                self.showError("Parse Error", self._resume_data["error"])
            else:
                self.resumeParsed.emit()
                self.toastMessage.emit(
                    f"Resume parsed: {self._resume_data.get('char_count', 0)} chars, "
                    f"{len(self._resume_data.get('skills', []))} skills found"
                )
            self.documentsChanged.emit()

            if self.documentsReady:
                self._warm_sbert()
                self.refreshSkillAnalysis()

        except Exception as exc:
            logger.exception("Resume parse error")
            self.showError("Parse Error", f"Could not parse resume: {exc}")
            self._resume_data = {"error": str(exc)}
            self.documentsChanged.emit()

    @Slot(str, str)
    def uploadJd(self, file_url: str, original_name: str):
        logger.info("JD upload requested: %s", original_name)

        try:
            from PySide6.QtCore import QUrl
            local_path = QUrl(file_url).toLocalFile()
            file_path = Path(local_path)

            if not file_path.exists():
                self.showError("Upload Failed", f"File not found: {original_name}")
                return

            doc_type = self._classify_file(file_path)

            if doc_type == "resume":
                self.showError(
                    "Wrong File Type",
                    "This looks like a Resume, not a Job Description. "
                    "Please upload the Job Description in the JD section.",
                )
                return
            if doc_type == "unknown":
                self.showError(
                    "Wrong File Type",
                    "Could not identify this document as a Job Description. "
                    "Please upload a valid Job Description (PDF, DOCX, DOC, TXT).",
                )
                return

            file_bytes = file_path.read_bytes()

            saved_path = save_upload(file_bytes, original_name, subfolder="job_descriptions")

            self._jd_path = saved_path
            self.jdUploaded.emit()
            self.documentsChanged.emit()

            logger.info("JD saved: %s", saved_path.name)

            self._clear_skill_analysis()
            self._parse_jd()

        except Exception as exc:
            logger.exception("JD upload error")
            self.showError("Upload Failed", f"Could not upload job description: {exc}")

    def _parse_jd(self):
        if not self._jd_path:
            return

        logger.info("Parsing JD: %s", self._jd_path.name)

        try:
            self._jd_data = parse_job_description(self._jd_path)

            if "error" in self._jd_data:
                self.showError("Parse Error", self._jd_data["error"])
            else:
                self.jdParsed.emit()
                self.toastMessage.emit(
                    f"JD parsed: {len(self._jd_data.get('skills', []))} skills found"
                )
            self.documentsChanged.emit()

            if self.documentsReady:
                self._warm_sbert()
                self.refreshSkillAnalysis()

        except Exception as exc:
            logger.exception("JD parse error")
            self.showError("Parse Error", f"Could not parse JD: {exc}")
            self._jd_data = {"error": str(exc)}
            self.documentsChanged.emit()

    @Slot()
    def clearResume(self):
        if self._resume_path:
            delete_file(self._resume_path)
        self._resume_path = None
        self._resume_data = None
        self._clear_skill_analysis()
        self.resumeUploaded.emit()
        self.documentsChanged.emit()
        self.toastMessage.emit("Resume cleared. You can upload a new resume.")

    @Slot()
    def clearJd(self):
        if self._jd_path:
            delete_file(self._jd_path)
        self._jd_path = None
        self._jd_data = None
        self._clear_skill_analysis()
        self.jdUploaded.emit()
        self.documentsChanged.emit()
        self.toastMessage.emit("Job Description cleared. You can upload a new JD.")

    # ---------------------------------------------------------
    # Interview
    # ---------------------------------------------------------

    @Slot()
    def endInterview(self):
        # Finalise the time-based interview (DB row + prefetch cancellation)
        # before leaving the page.
        self._finish_interview(reason="early")

        self.currentPage = "reports"

        self.toastMessage.emit(
            "Interview ended early. "
            "A partial report was generated."
        )

    # ---------------------------------------------------------
    # Errors
    # ---------------------------------------------------------

    @Slot(str, str)
    def showError(self, title, message):
        """Show an error dialog, from any thread.

        Most interview work happens on worker threads. Opening a dialog is a GUI
        operation, so emitting the signal straight from a worker was unsafe and
        silently swallowed the message; it is queued onto the GUI thread instead.
        """
        if QThread.currentThread() == self.thread():
            self.errorOccurred.emit(str(title), str(message))
            return

        QMetaObject.invokeMethod(
            self,
            "_emitError",
            Qt.ConnectionType.QueuedConnection,
            Q_ARG(str, str(title)),
            Q_ARG(str, str(message)),
        )

    @Slot(str, str)
    def _emitError(self, title: str, message: str):
        self.errorOccurred.emit(title, message)