"""Prompt construction for Phase 6 adaptive question generation.

The rules live in ``data/prompts/question_generation_system.md`` and the style
references live in ``data/prompts/few_shot_examples.json``. Both are runtime
resources: the rules are sent as the system message, and only a small, relevant
slice of the few-shot examples is injected per request.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from app.config import (
    FEW_SHOT_MAX,
    FEW_SHOT_MAX_CHARS,
    FEW_SHOT_PATH,
    QUESTION_BEHAVIORAL_EVERY,
    QUESTION_CONTEXT_MAX_CHARS,
    QUESTION_DUPLICATE_THRESHOLD,
    QUESTION_PROMPT_PATH,
    QUESTION_TOPIC_THRESHOLD,
)
from app.utils import get_logger

logger = get_logger("question_prompt")

DIFFICULTY_ORDER = ("entry", "mid", "senior")

# Only these roles may appear in the injected few-shot examples.
ALLOWED_ROLES = (
    "Software Developer",
    "Data Scientist",
    "Machine Learning Engineer",
    "AI Engineer",
    "Frontend Developer",
    "Backend Developer",
    "DevOps Engineer",
)

# Turn-by-turn difficulty offsets so depth is mixed instead of fixed.
_DIFFICULTY_ROTATION = (0, 1, 0, -1, 1, 0)

# Suggested question types, cycled to keep the pool varied.
_TYPE_CYCLE = (
    "definition or core concept",
    "comparison or difference",
    "technical implementation",
    "logical / DSA reasoning",
    "practical scenario",
    "troubleshooting or debugging",
    "architecture or system design",
    "trade-offs or optimisation",
)

_STATUS_WEIGHTS = {"gap": 0.45, "partial": 0.35, "matched": 0.20}
_PRIORITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}

_ROLE_KEYWORDS = (
    ("data scientist", "Data Scientist"),
    ("data science", "Data Scientist"),
    ("statistician", "Data Scientist"),
    ("machine learning", "Machine Learning Engineer"),
    ("ml engineer", "Machine Learning Engineer"),
    ("deep learning", "Machine Learning Engineer"),
    ("nlp engineer", "AI Engineer"),
    ("ai engineer", "AI Engineer"),
    ("llm", "AI Engineer"),
    ("generative ai", "AI Engineer"),
    ("genai", "AI Engineer"),
    ("prompt engineer", "AI Engineer"),
    ("frontend", "Frontend Developer"),
    ("front end", "Frontend Developer"),
    ("ui developer", "Frontend Developer"),
    ("ux engineer", "Frontend Developer"),
    ("react", "Frontend Developer"),
    ("backend", "Backend Developer"),
    ("back end", "Backend Developer"),
    ("api engineer", "Backend Developer"),
    ("devops", "DevOps Engineer"),
    ("sre", "DevOps Engineer"),
    ("site reliability", "DevOps Engineer"),
    ("cloud engineer", "DevOps Engineer"),
    ("platform engineer", "DevOps Engineer"),
)

_SENIOR_WORDS = ("senior", "lead", "staff", "principal", "architect", "head of", "director", "iii", "8+ years")
_MID_WORDS = ("mid", "intermediate", "experienced", "3-5 years", "4 years", "5 years")
_ENTRY_WORDS = ("junior", "jr", "entry", "fresher", "graduate", "intern", "trainee", "0-1 years", "1 year")

_system_prompt_cache: str | None = None
_few_shot_cache: list[dict] | None = None
_allowed_roles_cache: tuple[str, ...] | None = None
_schema_enforced_cache: bool | None = None


# --------------------------------------------------------------------------- #
# resource loading
# --------------------------------------------------------------------------- #
def provider_enforces_schema() -> bool:
    """Does the active provider constrain decoding to the JSON schema?

    ``True`` only for a backend that compiles the schema into a *grammar*
    (Ollama). Cloud providers validate afterwards, or not at all, so the output
    contract has to be restated in the prompt for them. Kept as a function, not
    a module constant, so switching ``CP_LLM_PROVIDER`` takes effect without a
    reload, and cached because it sits on the per-question path.

    Defaults to ``True`` on an import or lookup failure: the safe direction
    here is the one that costs prompt text, not the one that risks a malformed
    response reaching a validator.
    """
    global _schema_enforced_cache
    if _schema_enforced_cache is not None:
        return _schema_enforced_cache
    try:
        from app.llm import provider as _provider

        _schema_enforced_cache = bool(
            getattr(_provider.active_provider(), "enforces_schema", True)
        )
    except Exception:  # a broken provider registry must not break prompt building
        logger.debug("could not determine provider schema enforcement", exc_info=True)
        _schema_enforced_cache = True
    return _schema_enforced_cache


def reset_provider_cache() -> None:
    """Forget the cached provider capability (validator, tests, provider switch)."""
    global _schema_enforced_cache
    _schema_enforced_cache = None


def load_system_prompt() -> str:
    global _system_prompt_cache
    if _system_prompt_cache is not None:
        return _system_prompt_cache
    try:
        text = QUESTION_PROMPT_PATH.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(
            f"Phase 6 prompt template missing at {QUESTION_PROMPT_PATH}: {exc}"
        ) from exc
    _system_prompt_cache = text
    return text


def load_few_shot_examples() -> list[dict]:
    global _few_shot_cache, _allowed_roles_cache
    if _few_shot_cache is not None:
        return _few_shot_cache
    try:
        payload = json.loads(FEW_SHOT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Phase 6 few-shot resource missing or invalid at {FEW_SHOT_PATH}: {exc}"
        ) from exc

    allowed = tuple(payload.get("allowed_roles") or ALLOWED_ROLES)
    examples = [ex for ex in payload.get("examples", []) if ex.get("role") in allowed]
    dropped = len(payload.get("examples", [])) - len(examples)
    if dropped:
        logger.warning("Dropped %d few-shot examples with a disallowed role", dropped)

    _allowed_roles_cache = allowed
    _few_shot_cache = examples
    logger.info("Loaded %d few-shot style examples (roles: %s)", len(examples), ", ".join(allowed))
    return examples


def allowed_roles() -> tuple[str, ...]:
    load_few_shot_examples()
    return _allowed_roles_cache or ALLOWED_ROLES


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in re.split(r"[,;\n]", value)]
        return [p for p in parts if p]
    if isinstance(value, dict):
        return [str(v) for v in value.values() if v]
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if isinstance(item, dict):
                label = item.get("skill") or item.get("name") or item.get("context") or ""
                if label:
                    out.append(str(label))
            elif item:
                out.append(str(item).strip())
        return [item for item in out if item]
    return [str(value)]


def _dedupe(values: list[str], limit: int | None = None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = value.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(value.strip())
        if limit and len(out) >= limit:
            break
    return out


def _get(source, *keys, default=""):
    """Read a field from a dataclass instance or a dict."""
    for key in keys:
        if source is None:
            return default
        if isinstance(source, dict):
            if key in source and source[key] not in (None, ""):
                return source[key]
        else:
            value = getattr(source, key, None)
            if value not in (None, "", [], {}):
                return value
    return default


def _truncate(text: str, limit: int) -> str:
    text = re.sub(r"[ \t]+", " ", (text or "").strip())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _cap(text: str) -> str:
    return _truncate(text, max(400, QUESTION_CONTEXT_MAX_CHARS // 2))


def normalize_role(role: str) -> str:
    """Map any target-role text onto one of the seven allowed few-shot roles."""
    low = (role or "").lower()
    for keyword, mapped in _ROLE_KEYWORDS:
        if keyword in low:
            return mapped
    return "Software Developer"


# --------------------------------------------------------------------------- #
# interview context
# --------------------------------------------------------------------------- #
@dataclass
class InterviewContext:
    """Everything the model is allowed to see for one question."""

    target_role: str = ""
    jd_title: str = ""
    jd_required_skills: list[str] = field(default_factory=list)
    jd_preferred_skills: list[str] = field(default_factory=list)
    jd_text: str = ""
    candidate_role: str = ""
    experience_years: str = ""
    seniority: str = ""
    resume_skills: list[str] = field(default_factory=list)
    resume_projects: list[str] = field(default_factory=list)
    education: list[str] = field(default_factory=list)
    resume_text: str = ""
    matched_skills: list[str] = field(default_factory=list)
    partial_skills: list[str] = field(default_factory=list)
    gap_skills: list[str] = field(default_factory=list)
    priority_skills: list[dict] = field(default_factory=list)

    # -- construction ------------------------------------------------------ #
    @classmethod
    def from_dict(cls, data: dict) -> "InterviewContext":
        resume = data.get("resume") or {}
        jd = data.get("jd") or data.get("job_description") or {}
        matching = data.get("matching") or data.get("skill_matching") or {}

        experience = _get(resume, "experience_years", "experience", default="")
        if isinstance(experience, list):
            experience = ", ".join(str(e) for e in experience[:5])
        seniority = _get(resume, "seniority", "level", "experience_level", default="")

        context = cls(
            target_role=str(
                data.get("target_role")
                or data.get("role")
                or _get(jd, "title", "role", default="")
                or _get(resume, "current_role", default="")
                or "Software Developer"
            ),
            jd_title=str(_get(jd, "title", "role", default="")),
            jd_required_skills=_dedupe(_as_list(_get(jd, "required_skills", "skills"))),
            jd_preferred_skills=_dedupe(_as_list(_get(jd, "preferred_skills"))),
            jd_text=str(_get(jd, "raw_text", "cleaned_text", "text", default="")),
            candidate_role=str(_get(resume, "current_role", "role", default="")),
            experience_years=str(experience),
            seniority=str(seniority),
            resume_skills=_dedupe(_as_list(_get(resume, "skills"))),
            resume_projects=_dedupe(_as_list(_get(resume, "projects", "experience")), 8),
            education=_dedupe(_as_list(_get(resume, "education")), 6),
            resume_text=str(_get(resume, "cleaned_text", "raw_text", "text", default="")),
            matched_skills=_dedupe(_as_list(_get(matching, "matched_skills", "matched"))),
            partial_skills=_dedupe(_as_list(_get(matching, "partial_skills", "partial"))),
            gap_skills=_dedupe(
                _as_list(_get(matching, "gap_skills", "missing_skills", "gap", "gaps"))
            ),
            priority_skills=_normalise_priorities(
                _get(matching, "priority_rankings", default=[])
            ),
        )
        return context

    @classmethod
    def from_documents(
        cls,
        resume=None,
        jd=None,
        matching: dict | None = None,
        target_role: str = "",
    ) -> "InterviewContext":
        return cls.from_dict(
            {"resume": resume, "jd": jd, "matching": matching or {}, "target_role": target_role}
        )

    # -- derived ----------------------------------------------------------- #
    @property
    def jd_skills(self) -> list[str]:
        return _dedupe(self.jd_required_skills + self.jd_preferred_skills)

    @property
    def few_shot_role(self) -> str:
        return normalize_role(self.target_role or self.jd_title)

    def experience_level(self) -> str:
        """Entry / Mid / Senior, derived from explicit level, years, role or text."""
        explicit = (self.seniority or "").strip().lower()
        if explicit:
            for level in DIFFICULTY_ORDER:
                if level in explicit:
                    return level
            if re.search(r"\b(0|1|less than a year|fresh)\b", explicit):
                return "entry"
            if re.search(r"\b([2-5])\b", explicit):
                return "mid"
            if re.search(r"\b([6-9]|\d{2,})\b", explicit):
                return "senior"

        years = _max_years(self.experience_years)
        if years is not None:
            if years <= 1:
                return "entry"
            if years <= 5:
                return "mid"
            return "senior"

        haystack = " ".join(
            [self.target_role or "", self.candidate_role or "", self.jd_title or "", self.resume_text[:1500]]
        ).lower()
        if any(word in haystack for word in _ENTRY_WORDS):
            return "entry"
        if any(word in haystack for word in _SENIOR_WORDS):
            return "senior"
        if any(word in haystack for word in _MID_WORDS):
            return "mid"
        return "mid"

    def focus_candidates(self) -> list[dict]:
        """JD skills ordered by status weight, then gap priority.

        When the matching data carries no status buckets at all, the JD's own
        skill list is used instead. A focus plan built from an empty candidate
        list leaves every question with no focus skill, which in turn left the
        assessment, the follow-up and the RAG index routing with nothing to
        work from - so the JD list is a better source than nothing.
        """
        ranked = {entry["skill"].lower(): entry for entry in self.priority_skills if entry.get("skill")}
        out: list[dict] = []
        seen: set[str] = set()
        for status, skills in (
            ("gap", self.gap_skills),
            ("partial", self.partial_skills),
            ("matched", self.matched_skills),
        ):
            for skill in skills:
                key = skill.lower()
                if key in seen:
                    continue
                seen.add(key)
                info = ranked.get(key, {})
                out.append(
                    {
                        "skill": skill,
                        "status": status,
                        "type": info.get("type", "required"),
                        "priority": info.get("priority", ""),
                        "order": len(out),
                    }
                )
        if not out:
            # No matching data: treat the JD's required skills as gaps, since
            # they are what the interview must cover, and preferred as matched.
            for skill in self.jd_required_skills:
                key = skill.lower()
                if key in seen:
                    continue
                seen.add(key)
                info = ranked.get(key, {})
                out.append(
                    {
                        "skill": skill,
                        "status": "gap",
                        "type": info.get("type", "required"),
                        "priority": info.get("priority", ""),
                        "order": len(out),
                    }
                )
            for skill in self.jd_preferred_skills:
                key = skill.lower()
                if key in seen:
                    continue
                seen.add(key)
                info = ranked.get(key, {})
                out.append(
                    {
                        "skill": skill,
                        "status": "matched",
                        "type": info.get("type", "preferred"),
                        "priority": info.get("priority", ""),
                        "order": len(out),
                    }
                )
        out.sort(key=lambda item: (_STATUS_WEIGHTS.get(item["status"], 0.0), _PRIORITY_ORDER.get(item["priority"], 3)))
        return out

    def prompt_sections(self) -> list[str]:
        lines: list[str] = []
        lines.append("=== TARGET ROLE ===")
        lines.append(self.target_role or "Software Developer")

        lines.append("")
        lines.append("=== CANDIDATE ===")
        lines.append(f"Experience level: {self.experience_level()} (from: {self.experience_years or 'not stated'})")
        if self.candidate_role:
            lines.append(f"Current role: {self.candidate_role}")
        lines.append(f"Resume skills: {_join(self.resume_skills, 20)}")
        if self.education:
            lines.append(f"Education: {_join(self.education, 5)}")
        if self.resume_projects:
            lines.append(f"Projects / experience: {_join(self.resume_projects, 6)}")
        if self.resume_text:
            lines.append(f"Resume excerpt: {_cap(self.resume_text)}")

        lines.append("")
        lines.append("=== JOB DESCRIPTION ===")
        lines.append(f"Title: {self.jd_title or self.target_role or 'not stated'}")
        lines.append(f"Required skills: {_join(self.jd_required_skills, 20)}")
        lines.append(f"Preferred skills: {_join(self.jd_preferred_skills, 15)}")
        if self.jd_text:
            lines.append(f"JD excerpt: {_cap(self.jd_text)}")

        lines.append("")
        lines.append("=== SKILL MATCHING (resume vs JD) ===")
        lines.append(f"MATCHED: {_join(self.matched_skills, 20)}")
        lines.append(f"PARTIAL: {_join(self.partial_skills, 20)}")
        lines.append(f"GAP: {_join(self.gap_skills, 20)}")
        if self.priority_skills:
            # The status is already given by the group above, so only the JD type
            # and the priority are new information here; re-printing the status
            # repeated every skill name a fourth time in the same prompt.
            # Unprioritised skills are omitted because their type is already in
            # the required/preferred lists, so nothing is lost.
            ranked = ", ".join(
                f"{item['skill']}={item['type'] or 'unspecified'}"
                + (f"/{item['priority']}" if item.get("priority") else "")
                for item in self.priority_skills[:15]
            )
            lines.append(f"Priority ranking: {ranked}")
        return lines


def _normalise_priorities(raw) -> list[dict]:
    out: list[dict] = []
    for item in raw or []:
        if isinstance(item, dict):
            skill = item.get("skill") or item.get("name")
            if not skill:
                continue
            out.append(
                {
                    "skill": str(skill),
                    "type": str(item.get("type", "required")),
                    "status": str(item.get("status", "")).lower(),
                    "priority": str(item.get("priority", "") or ""),
                    "similarity": item.get("similarity", 0.0),
                }
            )
    return out


def _join(values: list[str], limit: int) -> str:
    values = [v for v in values if v]
    if not values:
        return "none provided"
    shown = values[:limit]
    suffix = f", ... (+{len(values) - limit} more)" if len(values) > limit else ""
    return ", ".join(shown) + suffix


def _max_years(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    numbers = [int(n) for n in re.findall(r"\d+", str(value))]
    if not numbers:
        return None
    if "+" in str(value):
        return max(numbers)
    return max(numbers)


# --------------------------------------------------------------------------- #
# per-interview plan: focus skill + internal difficulty + question type
# --------------------------------------------------------------------------- #
@dataclass
class TurnPlan:
    focus_skill: str
    focus_status: str
    focus_type: str
    difficulty: str
    category: str
    question_type: str

    def as_lines(self) -> list[str]:
        status = self.focus_status
        if status == "behavioral":
            focus = f"the candidate's real work on {self.focus_skill or self.focus_type or 'their JD stack'}"
        else:
            focus = f"{self.focus_skill} — status {status.upper()}"
        return [
            f"Internal difficulty for this turn: {self.difficulty} "
            "(derived from experience level, role, JD requirements and skill status — never output it)",
            f"Focus skill: {focus}",
            f"Suggested question type: {self.question_type} (adapt if the JD demands it, but keep the overall mix varied)",
            f"Category: {self.category} (aim for roughly 80% technical and 20% behavioral across the interview)",
        ]

    def focus_pair(self) -> tuple[str, str]:
        """``(focus_skill, focus_status)`` - the form the focus history stores."""
        return (self.focus_skill, self.focus_status)


# --------------------------------------------------------------------------- #
# sub-aspect rotation
# --------------------------------------------------------------------------- #
# The focus rotation only tracks *whether* a skill was asked, so several turns
# can target the same skill with the same angle. That is the main source of
# semantic repeats, and every repeat costs a full ~20s retry on a local 4B
# model. This map lets the prompt name, compactly, which facets of the *current*
# focus skill are already covered so the model prefers an uncovered one.
#
# Deliberately small and matched by substring, so an unseen skill ("Celery",
# "dbt") simply has no entry and the block is omitted - the prompt never grows
# a generic "think about other angles" paragraph. Only the facets of the one
# focus skill are ever sent (four short words), not the whole table.
# Each facet is a tuple of trigger forms: the first is what the prompt shows,
# the rest are the words a question would plausibly use instead. Matching on
# the display name alone missed real coverage - a model asked about
# "inheritance" is covering OOP, but the facet string "OOP" never appears in
# that question, so the rotation would keep re-offering OOP as uncovered.
_ASPECT_FACETS: dict[str, tuple[tuple[str, ...], ...]] = {
    "python": (
        ("OOP", "oop", "inheritance", "polymorph", "class", "encapsulation"),
        ("exceptions", "exception", "error handling", "try/except", "raise"),
        ("decorators", "decorator"),
        ("concurrency", "concurren", "thread", "async", "multiprocess"),
        ("packaging", "packaging", "pip", "venv", "setup.py", "pyproject"),
        ("data frames", "dataframe", "pandas", "numpy"),
    ),
    "sql": (
        ("joins", "join"),
        ("window functions", "window function", "over (", "row_number"),
        ("indexing", "index"),
        ("query plans", "query plan", "explain", "execution plan"),
        ("CTEs", "cte", "common table expression"),
        ("performance tuning", "slow quer", "tuning", "optimis", "optimiz"),
    ),
    "airflow": (
        ("DAG design", "dag"),
        ("scheduling", "schedul", "cron", "interval"),
        ("retries", "retry", "re-try"),
        ("sensors", "sensor"),
        ("XComs", "xcom"),
        ("backfill", "backfill"),
    ),
    "spark": (
        ("partitioning", "partition"),
        ("shuffling", "shuffle"),
        ("DataFrames", "dataframe", "spark dataframe"),
        ("window functions", "window function"),
        ("cluster sizing", "cluster", "executor", "partitions and skew"),
        ("streaming", "streaming", "structured streaming"),
    ),
    "kafka": (
        ("partitioning", "partition"),
        ("consumer groups", "consumer group"),
        ("offsets", "offset"),
        ("exactly-once", "exactly once", "idempot", "transaction"),
        ("schema registry", "schema registry", "avro", "schema evolution"),
        ("tuning", "tuning", "throughput", "optimis", "optimiz"),
    ),
    "aws": (
        ("S3", "s3", "simple storage"),
        ("EC2", "ec2"),
        ("Lambda", "lambda"),
        ("IAM", "iam", "role", "permission"),
        ("VPC networking", "vpc", "subnet", "security group"),
        ("cost", "cost", "spend", "budget"),
    ),
    "docker": (
        ("images vs containers", "image", "container"),
        ("layering", "layer"),
        ("networking", "network", "bridge", "host mode"),
        ("volumes", "volume", "mount"),
        ("compose", "compose", "dockerfile"),
        ("resource limits", "resource limit", "cpu limit", "memory limit"),
    ),
    "kubernetes": (
        ("pods", "pod"),
        ("services", "service", "ingress"),
        ("scheduling", "schedul", "affinity", "taint"),
        ("autoscaling", "autoscal", "hpa", "scale"),
        ("config and secrets", "configmap", "secret"),
        ("rollouts", "rollout", "deployment", "helm"),
    ),
    "terraform": (
        ("modules", "module"),
        ("state", "state file", "terraform.tfstate"),
        ("providers", "provider"),
        ("drift", "drift"),
        ("workspaces", "workspace"),
        ("plan and apply", "plan", "apply"),
    ),
    "jenkins": (
        ("pipelines", "pipeline", "jenkinsfile"),
        ("agents", "agent", "node", "executor"),
        ("credentials", "credential", "secret"),
        ("shared libraries", "shared librar"),
        ("scheduling", "schedul", "cron", "trigger"),
        ("artifacts", "artifact"),
    ),
    "snowflake": (
        ("warehouses", "warehouse"),
        ("time travel", "time travel", "clone", "failover"),
        ("data sharing", "sharing", "share"),
        ("cost", "cost", "credit", "spend"),
        ("streams and tasks", "stream", "task"),
    ),
    "dbt": (
        ("models", "model"),
        ("materialisations", "materialis", "materializ", "incremental", "view"),
        ("tests", "test", "singular test", "generic test"),
        ("macros", "macro", "hook"),
        ("lineage", "lineage", "graph"),
    ),
    "java": (
        ("collections", "collection", "hashmap", "list", "set "),
        ("concurrency", "concurren", "thread", "executor"),
        ("JVM memory", "jvm", "garbage collect", "heap"),
        ("exceptions", "exception", "error handling"),
        ("streams", "stream api", "lambda expression"),
        ("serialisation", "serializ", "serialis", "jackson"),
    ),
    "javascript": (
        ("closures", "closure"),
        ("promises", "promise"),
        ("event loop", "event loop", "microtask"),
        ("modules", "module", "esm", "commonjs"),
        ("async/await", "async", "await"),
    ),
    "typescript": (
        ("types", "type annotation", "interface", "type narrowing"),
        ("generics", "generic"),
        ("modules", "module"),
        ("decorators", "decorator"),
    ),
    "go": (
        ("goroutines", "goroutine"),
        ("channels", "channel"),
        ("interfaces", "interface"),
        ("error handling", "error handling", "err != nil"),
        ("contexts", "context", "context.cancel"),
    ),
    "react": (
        ("hooks", "hook", "usestate", "useeffect"),
        ("state", "state", "store", "redux"),
        ("rendering", "render", "rerender", "memo"),
        ("props", "prop"),
        ("performance", "performance", "virtualis", "virtualiz"),
    ),
    "etl": (
        ("extraction", "extract", "ingest"),
        ("transformation", "transform"),
        ("loading", "load"),
        ("incremental loads", "incremental", "watermark", "cdc"),
        ("data quality", "data quality", "validation", "schema drift"),
    ),
    "linux": (
        ("processes", "process", "thread"),
        ("networking", "network", "port", "socket"),
        ("permissions", "permission", "chmod", "chown"),
        ("systemd", "systemd", "service"),
        ("shell scripting", "bash", "shell", "script"),
    ),
    "git": (
        ("branching", "branch"),
        ("rebasing", "rebase"),
        ("merge conflicts", "merge conflict", "conflict"),
        ("CI hooks", "hook", "pre-commit", "pipeline"),
        ("history", "history", "log", "bisect"),
    ),
    "testing": (
        ("unit tests", "unit test"),
        ("integration tests", "integration test", "e2e"),
        ("mocking", "mock", "stub", "fake"),
        ("fixtures", "fixture"),
        ("coverage", "coverage"),
        ("flakiness", "flaky", "flake"),
    ),
}
# "k8s" and "ci/cd" and friends resolve through substring matching below.
_ASPECT_FACETS["k8s"] = _ASPECT_FACETS["kubernetes"]


def aspects_for_skill(skill: str) -> tuple[tuple[str, ...], ...]:
    """Sub-aspect facets worth rotating through for ``skill`` (() when unmapped)."""
    low = (skill or "").strip().lower()
    if not low:
        return ()
    if low in _ASPECT_FACETS:
        return _ASPECT_FACETS[low]
    for key, facets in _ASPECT_FACETS.items():
        if key in low or low in key:
            return facets
    return ()


def covered_aspects(
    skill: str, asked_questions: list[str] | None = None
) -> tuple[list[str], list[str]]:
    """Split a skill's facets into ``(covered, still_open)`` for asked questions.

    Matching is on the facet's trigger forms appearing in an already-asked
    question, which is enough to steer a 4B model and costs no extra model call.
    An aspect the questions do not mention stays "open" - that is the point: an
    unmentioned aspect is the one the model has not demonstrably covered.
    """
    facets = aspects_for_skill(skill)
    if not facets:
        return [], []
    haystack = " \n".join(q or "" for q in (asked_questions or [])).lower()
    covered = [f[0] for f in facets if any(t in haystack for t in f)]
    open_facets = [f[0] for f in facets if not any(t in haystack for t in f)]
    return covered, open_facets


def aspect_rotation_line(skill: str, asked_questions: list[str] | None = None) -> str:
    """One compact prompt line steering the model to an uncovered facet.

    Returns "" when there is nothing useful to say: no mapped facets, nothing
    covered yet, or nothing left open. Keeping it silent in those cases stops
    the prompt from carrying a header that tells the model nothing.
    """
    if not (skill or "").strip():
        return ""
    covered, open_facets = covered_aspects(skill, asked_questions)
    if not covered or not open_facets:
        return ""
    return (
        f"Facets of {skill} already asked about: {', '.join(covered)}. "
        f"Prefer an uncovered facet instead: {', '.join(open_facets)}."
    )


def next_turn_plan(
    context: InterviewContext,
    turn: int,
    asked_focus: list[tuple[str, str]] | None = None,
) -> TurnPlan:
    """Plan the next turn without knowing how many questions will be asked.

    Time-based interviews have no fixed question count, so the focus/status
    rotation is derived from the *history* instead of a pre-computed quota:
    the status with the largest "shortfall against its 45/35/20 weight" wins,
    ties are broken by weight, and the same status is never used twice in a
    row when another status is available.
    """
    turn = max(1, int(turn or 1))
    history = [tuple(item) for item in (asked_focus or []) if item]
    candidates = context.focus_candidates()
    if not candidates:
        # No resume/JD skill data at all. Leave the focus skill empty rather
        # than substituting the target role: "focus skill: Software Developer"
        # is not a skill, and the focus gate then rejected valid answers three
        # times in a row, adding roughly a minute to the first question.
        # With an empty skill no focus gate applies and the model simply draws
        # on the JD and resume text that is still in the prompt.
        return TurnPlan(
            focus_skill="",
            focus_status="behavioral" if _is_behavioral_turn(turn) else "matched",
            focus_type="required",
            difficulty=_difficulty_for(context, turn, "matched"),
            category="behavioral" if _is_behavioral_turn(turn) else "technical",
            question_type=(
                "behavioral, tied to real technical work the candidate did"
                if _is_behavioral_turn(turn)
                else _TYPE_CYCLE[(turn - 1) % len(_TYPE_CYCLE)]
            ),
        )

    by_status: dict[str, list[dict]] = {"gap": [], "partial": [], "matched": []}
    for item in candidates:
        by_status.setdefault(item["status"], []).append(item)

    counts = {status: 0 for status in by_status}
    for _, status in history:
        if status in counts:
            counts[status] += 1
    used_skills = {skill.strip().lower() for skill, _ in history if skill}
    asked = max(1, len(history) + 1)

    # Score each available status: how far behind its weighted share it is.
    scored: list[tuple[float, float, str]] = []
    for status, weight in _STATUS_WEIGHTS.items():
        if not by_status.get(status):
            continue
        share = weight * asked
        scored.append((share - counts[status], weight, status))
    scored.sort(key=lambda item: (-item[0], -item[1]))

    last_status = history[-1][1] if history else ""
    status = next((item[2] for item in scored if item[2] != last_status), scored[0][2])

    pool = by_status.get(status) or candidates
    # Rotate through the skills of the chosen status, skipping ones already used.
    fresh = [item for item in pool if item["skill"].strip().lower() not in used_skills]
    same_status_count = counts.get(status, 0)
    item = (fresh or pool)[same_status_count % len(fresh or pool)]

    is_behavioral = _is_behavioral_turn(turn)
    return TurnPlan(
        focus_skill=item.get("skill", ""),
        focus_status="behavioral" if is_behavioral else item.get("status", status),
        focus_type=item.get("type", "required"),
        difficulty=_difficulty_for(context, turn, "behavioral" if is_behavioral else item.get("status", status)),
        category="behavioral" if is_behavioral else "technical",
        question_type=(
            "behavioral, tied to real technical work the candidate did"
            if is_behavioral
            else _TYPE_CYCLE[(turn - 1) % len(_TYPE_CYCLE)]
        ),
    )


def build_focus_plan(context: InterviewContext, total_questions: int) -> list[TurnPlan]:
    """Interleave gap / partial / matched skills into a per-question plan."""
    total_questions = max(1, int(total_questions or 1))
    plan: list[TurnPlan] = []
    history: list[tuple[str, str]] = []
    for turn in range(1, total_questions + 1):
        item = next_turn_plan(context, turn, history)
        history.append((item.focus_skill, item.focus_status))
        plan.append(item)
    return plan


def _is_behavioral_turn(turn: int) -> bool:
    every = max(2, int(QUESTION_BEHAVIORAL_EVERY or 5))
    return turn % every == 0


def _difficulty_for(context: InterviewContext, turn: int, status: str) -> str:
    base_index = DIFFICULTY_ORDER.index(context.experience_level())
    jd_signal = " ".join(
        [context.jd_title or "", context.jd_text[:1500], " ".join(context.jd_required_skills)]
    ).lower()
    if any(word in jd_signal for word in _SENIOR_WORDS):
        base_index += 1

    index = base_index + _DIFFICULTY_ROTATION[(max(1, turn) - 1) % len(_DIFFICULTY_ROTATION)]
    if status == "gap":
        index = min(index, base_index)
    elif status == "partial":
        index = min(index, base_index + 1)
    else:
        index = max(index, base_index)
    index = max(0, min(len(DIFFICULTY_ORDER) - 1, index))
    return DIFFICULTY_ORDER[index]


# --------------------------------------------------------------------------- #
# few-shot selection + rendering
# --------------------------------------------------------------------------- #
_BEHAVIORAL_STARTS = (
    "tell me about a time",
    "tell me about a situation",
    "tell me about an incident",
    "describe a time",
    "describe an instance",
    "describe a situation",
    "describe an incident",
    "describe a scenario",
    "describe a specific instance",
    "give me an example of a time",
    "give an example of a time",
    "walk me through a time",
    "walk me through a project",
    "can you describe a specific instance",
    "can you describe a time",
    "can you tell me about a time",
    "have you ever",
    "share an example of",
)


def classify_question_category(question: str) -> str:
    """Classify a question as ``"behavioral"`` or ``"technical"``.

    The stored few-shot examples predate the question-category concept, so the
    category is derived from the phrasing rather than from a data field. This
    matters because a behavioural turn shown three "What is X?" examples produces
    a weak, repetitive behavioural question.
    """
    lowered = re.sub(r"[^a-z ]+", " ", (question or "").lower()).strip()
    lowered = re.sub(r"\s+", " ", lowered)
    for frame in _BEHAVIORAL_STARTS:
        if lowered.startswith(frame):
            return "behavioral"
    return "technical"


def select_few_shot(
    context: InterviewContext,
    turn: TurnPlan | None,
    asked_questions: list[str] | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Pick a small, relevant slice of the stored examples for this turn."""
    examples = load_few_shot_examples()
    if not examples:
        return []
    limit = max(0, min(int(limit or FEW_SHOT_MAX), 12))
    if not limit:
        return []

    allowed = allowed_roles()
    role = context.few_shot_role
    focus_skill = (turn.focus_skill if turn else "") or ""
    focus_tokens = set(_tokens(focus_skill))
    asked = [q.lower() for q in (asked_questions or [])]
    asked_tokens = [set(_tokens(q)) for q in asked]

    scored: list[tuple[float, int, dict]] = []
    wanted_category = (turn.category if turn else "") or ""
    for index, example in enumerate(examples):
        if example.get("role") not in allowed:
            continue
        if _near_any(example.get("question", ""), asked, asked_tokens):
            continue
        score = 0.0
        # Show the model examples of the kind of question actually being asked.
        # Without this a behavioural turn is illustrated by technical definitions
        # and the model answers it with one anyway, near-identically each time.
        if wanted_category:
            example_category = str(example.get("category") or "").strip().lower()
            if not example_category:
                example_category = classify_question_category(
                    str(example.get("question") or "")
                )
            if example_category == wanted_category:
                score += 2.5
            elif wanted_category == "behavioral":
                # A behavioural turn has no room for unrelated technical examples.
                continue
        if example.get("role") == role:
            score += 3.0
        elif _family(example.get("role", "")) == _family(role):
            score += 1.5
        if turn and example.get("target") == turn.focus_status:
            score += 2.0
        if turn and example.get("internal_difficulty") == turn.difficulty:
            score += 1.0
        example_tokens = set(_tokens(example.get("target_skill", "")))
        if focus_tokens and example_tokens:
            overlap = len(focus_tokens & example_tokens) / len(focus_tokens | example_tokens)
            score += 2.0 * overlap
        if _jd_overlap(example, context):
            score += 1.0
        scored.append((score, index, example))

    scored.sort(key=lambda item: (-item[0], item[1]))

    chosen: list[dict] = []
    status_counts: dict[str, int] = {}
    skill_counts: dict[str, int] = {}
    per_status_cap = max(2, limit // 2)
    for score, _index, example in scored:
        if len(chosen) >= limit:
            break
        if score <= 0:
            break
        target = str(example.get("target", ""))
        target_skill = str(example.get("target_skill", "")).lower()
        if status_counts.get(target, 0) >= per_status_cap:
            continue
        if skill_counts.get(target_skill, 0) >= 2:
            continue
        status_counts[target] = status_counts.get(target, 0) + 1
        skill_counts[target_skill] = skill_counts.get(target_skill, 0) + 1
        chosen.append(example)

    if not chosen and scored:
        chosen = [scored[0][2]]
    return chosen


def _family(role: str) -> str:
    role = (role or "").lower()
    if "developer" in role and "machine" not in role:
        return role
    if "scientist" in role:
        return "data"
    if "machine learning" in role:
        return "ml"
    if "ai" in role:
        return "ai"
    return role


def _jd_overlap(example: dict, context: InterviewContext) -> bool:
    tokens = set(_tokens(" ".join(context.jd_skills + context.resume_skills)))
    if not tokens:
        return False
    example_tokens = set(_tokens(" ".join(_as_list(example.get("resume_skills")))))
    return bool(example_tokens & tokens)


def render_few_shot(examples: list[dict]) -> str:
    """Render style examples, question text only.

    The ``ideal_answer_key_points`` of each example are deliberately not sent.
    They were two thirds of the block (312 of 468 chars across a typical slice)
    and answer a question this model is never asked: it emits a *question*, not an
    answer. They were costing prefill on every call and, worse, invited the
    model to aim the question at points the candidate has not been asked about
    yet. The example questions alone carry the style signal.
    """
    if not examples:
        return ""
    lines = [
        "=== STYLE EXAMPLES (reference only - generate new questions, never copy) ===",
    ]
    used = 0
    for number, example in enumerate(examples, start=1):
        skills = ", ".join(_as_list(example.get("resume_skills")))
        block = (
            f"[{number}] role={example.get('role')} | resume_skills={skills} | "
            f"target={example.get('target')}: {example.get('target_skill')} | "
            f"internal_difficulty={example.get('internal_difficulty')}\n"
            f"    Q: {example.get('question')}"
        )
        if used + len(block) > FEW_SHOT_MAX_CHARS:
            break
        lines.append(block)
        used += len(block)
    return "\n".join(lines) if len(lines) > 1 else ""



# --------------------------------------------------------------------------- #
# message assembly
# --------------------------------------------------------------------------- #
_STOPWORDS = {
    "what", "which", "how", "why", "does", "do", "is", "are", "the", "a", "an",
    "of", "and", "or", "in", "to", "for", "you", "your", "would", "could", "when",
    "where", "tell", "me", "about", "difference", "between", "use", "using",
}

# Question-frame words carry no topic signal, so they are ignored when two
# questions are compared for "same question, different wording".
_FRAME_WORDS = {
    "can", "could", "would", "explain", "describe", "walk", "give", "provide",
    "please", "one", "way", "also", "any", "some", "into", "from", "that", "this",
    "with", "have", "has", "been", "they", "them", "their", "there", "than",
}



def _tokens(text: str) -> list[str]:
    return [
        token
        for token in re.findall(r"[a-z0-9+#.]+", (text or "").lower())
        if token not in _STOPWORDS and len(token) > 2
    ]


def _topic_tokens(text: str) -> set[str]:
    return {token for token in _tokens(text) if token not in _FRAME_WORDS}



def _near_any(question: str, asked_lower: list[str], asked_tokens: list[set[str]]) -> bool:
    low = (question or "").strip().lower()
    if not low:
        return True
    if low in asked_lower:
        return True
    tokens = set(_tokens(question))
    if not tokens:
        return False
    for previous in asked_tokens:
        if not previous:
            continue
        if len(tokens & previous) / len(tokens | previous) >= 0.75:
            return True
    return False


def is_duplicate_question(
    question: str,
    asked_questions: list[str] | None,
    threshold: float | None = None,
    topic_threshold: float | None = None,
) -> bool:
    """True when ``question`` repeats something already asked.

    Three signals are used, because a 4B model rewords rather than copies:
    exact match, token Jaccard, and topic-token overlap (which catches
    "What is Docker?" vs "Can you explain what Docker is?").
    """
    asked = [q for q in (asked_questions or []) if q and q.strip()]
    if not asked:
        return False
    limit = QUESTION_DUPLICATE_THRESHOLD if threshold is None else threshold
    topic_limit = QUESTION_TOPIC_THRESHOLD if topic_threshold is None else topic_threshold
    tokens = set(_tokens(question))
    topics = _topic_tokens(question)
    for previous in asked:
        if (question or "").strip().lower() == previous.strip().lower():
            return True
        previous_tokens = set(_tokens(previous))
        if tokens and previous_tokens:
            if len(tokens & previous_tokens) / len(tokens | previous_tokens) >= limit:
                return True
        previous_topics = _topic_tokens(previous)
        shared = topics & previous_topics
        if topics and previous_topics:
            smaller = min(len(topics), len(previous_topics))
            # Identical content words, different wording ("What is Docker?" vs
            # "Can you explain what Docker is?") is the same question.
            if topics == previous_topics:
                return True
            # Full containment of the shorter question's content words also means the
            # same thing is being asked again ("What is the difference between
            # sharding and partitioning?" vs "Explain how partitioning differs from
            # sharding in a data pipeline.").
            if len(shared) >= 2 and len(shared) == smaller:
                return True
            # Partial overlap needs three content words before it counts as a repeat:
            # with a fixed focus skill, two shared words are usually just the skill
            # name plus one incidental term, and flagging those would reject most
            # legitimate follow-up questions.
            if len(shared) >= 3 and len(shared) / smaller >= topic_limit:
                return True
    return False


# --------------------------------------------------------------------------- #
# quality gates: is the question actually about the planned skill, and does it
# open differently from the questions already asked?
# --------------------------------------------------------------------------- #
# The model reaches for these openers far too often; a 4B model asked for
# "varied phrasing" still answers every third question with one of them.
_OPENER_FRAMES = (
    # Specific frames first: question_opener() returns the first match, so a
    # generic prefix such as "what is" must never shadow a longer frame.
    "what is the difference between",
    "what are the differences between",
    "how do you differentiate",
    "what is the difference",
    "can you explain the difference between",
    "explain the difference between",
    "what are the trade-offs",
    "what are the tradeoffs",
    "what are the trade offs",
    "what are the advantages",
    "what are the disadvantages",
    "what are the benefits",
    "what are the challenges",
    "what is the purpose of",
    "what is the primary purpose of",
    "what is the role of",
    "what is the main",
    "what trade-offs",
    "what tradeoffs",
    "what trade offs",
    "what would you",
    "what could",
    "what might",
    "what happens if",
    "what happens when",
    "what would happen",
    "what logic would you use",
    "which approach would you",
    "which of",
    "when would you",
    "when should",
    "when you",
    "how does",
    "how do you",
    "how did you",
    "how have you",
    "how can you",
    "how would you",
    "how has",
    "why is",
    "why does",
    "why do",
    "why would",
    "why are",
    "explain the",
    "explain how",
    "explain why",
    "describe how",
    "describe a",
    "describe an",
    "describe the",
    "tell me about a",
    "tell me about an",
    "tell me about the",
    "tell me about",
    "can you describe",
    "can you explain",
    "in what way",
    "on what",
    "if you",
    "suppose",
    "imagine",
    "what is",
    "what are",
)

#: Public alias: other modules offer unused openings from this same list.
OPENING_FRAMES = _OPENER_FRAMES


def _frame_words(frame: str) -> list[str]:
    return [word for word in re.split(r"[^a-z0-9]+", (frame or "").lower()) if word]


def frame_conflicts(candidate: str, used) -> bool:
    """True when ``candidate`` is too close to an opening that was already used.

    ``_OPENER_FRAMES`` contains many near-duplicates: "what is the difference
    between", "what is the difference" and "what is" are all separate entries.
    Treating them as distinct made the retry suggestion useless - the model was
    told to stop opening with one phrasing and handed a synonym for it, so the
    retry was rejected the same way and cost another 10-20s of generation. Two
    frames are considered the same when one is a prefix of the other with at
    least two words.
    """
    words = _frame_words(candidate)
    if not words:
        return True
    for other in used or ():
        other_words = _frame_words(other)
        if not other_words:
            continue
        if words == other_words:
            return True
        shorter, longer = (words, other_words) if len(words) <= len(other_words) else (other_words, words)
        if len(shorter) >= 2 and longer[: len(shorter)] == shorter:
            return True
    return False


def unused_opening_frames(used=None, rejected: str = "", limit: int = 5) -> list[str]:
    """Openings that are genuinely unused, not merely spelled differently.

    ``rejected`` is the frame that was just turned down, so it is treated as
    used and the model is steered to a real alternative.
    """
    taken = {frame for frame in (used or ()) if frame}
    if rejected:
        taken.add(rejected)
    fresh: list[str] = []
    for frame in _OPENER_FRAMES:
        # Also reject against the frames already picked: otherwise the menu
        # offers "what is the difference between" and "what is the difference"
        # as two of its three suggestions, and the model burns a retry on the
        # synonym of the phrasing it was just told to avoid.
        if frame_conflicts(frame, taken) or frame_conflicts(frame, fresh):
            continue
        fresh.append(frame)
        if len(fresh) >= max(1, int(limit or 1)):
            break
    return fresh


def question_opener(question: str) -> str:
    """Normalised opening frame of a question ("" when it cannot be matched)."""
    lowered = re.sub(r"[^a-z0-9 ]+", " ", (question or "").lower()).strip()
    for frame in _OPENER_FRAMES:
        if lowered.startswith(frame):
            return frame
    return ""


def repeated_opener(
    question: str,
    asked_questions: list[str] | None,
    lookback: int = 6,
    skip_behavioral: bool = True,
) -> bool:
    """True when the question opens the same way as a recent question.

    The window covers the last several questions rather than the immediately
    previous one, because "How would you..." repeating three questions apart is
    exactly the monotonous rhythm a candidate notices.

    Behavioral questions are exempt by default: there are only a handful of
    natural frames for a real-experience story ("Tell me about a time when..."),
    so two behavioral turns five questions apart are expected to share one.
    Forcing them apart only produces awkward or off-format questions.
    """
    frame = question_opener(question)
    if not frame:
        return False
    if skip_behavioral and classify_question_category(question) == "behavioral":
        return False
    recent = [q for q in (asked_questions or []) if q and q.strip()][-max(1, lookback):]
    return any(question_opener(previous) == frame for previous in recent)


def _related_tokens(skill: str, context: InterviewContext | None) -> set[str]:
    """Tokens that legitimately indicate the question is about ``skill``.

    A question about "Pandas" does not have to contain the literal word (a
    "mean vs median" question *is* a statistics question), so the gate accepts
    the skill tokens plus any JD/resume skill from the same family.
    """
    tokens = set(_tokens(skill))
    if context is None or not tokens:
        return tokens
    family = _family(skill)
    pool = list(context.jd_skills) + list(context.resume_skills)
    for other in pool:
        if _family(other) != family:
            continue
        shared = set(_tokens(other))
        if shared & tokens or other.strip().lower() in tokens:
            tokens |= shared
    return tokens


def is_on_focus(
    question: str,
    turn: TurnPlan | None,
    context: InterviewContext | None = None,
) -> bool:
    """True when the question actually targets the planned skill.

    A 4B model drifts off the focus skill often enough that this has to be
    verified rather than assumed; the generator turns a ``False`` into a
    corrective retry instead of shipping an off-skill question.
    """
    if turn is None or not turn.focus_skill:
        return True
    skill_tokens = _related_tokens(turn.focus_skill, context)
    if not skill_tokens:
        return True
    question_tokens = set(_tokens(question))
    if not question_tokens:
        return False
    shared = question_tokens & skill_tokens
    if shared:
        return True
    # Second chance: a high token overlap with the skill name itself.
    compact = set(re.split(r"[^a-z0-9+#]+", turn.focus_skill.lower()))
    compact = {token for token in compact if token}
    if compact and len(question_tokens & compact) / len(compact) >= 0.5:
        return True
    return False


def build_question_messages(
    context: InterviewContext,
    turn: TurnPlan,
    asked_questions: list[str] | None = None,
    few_shot: list[dict] | None = None,
    validation_problems: list[str] | None = None,
) -> list[dict]:
    """Assemble the system + user messages for one question request."""
    system = load_system_prompt()
    asked = list(asked_questions or [])

    user_lines = context.prompt_sections()

    user_lines.append("")
    user_lines.append("=== QUESTIONS ALREADY ASKED IN THIS INTERVIEW (do not repeat) ===")
    if asked:
        for number, question in enumerate(asked[-15:], start=max(1, len(asked) - 14)):
            user_lines.append(f"{number}. {question}")
    else:
        user_lines.append("none yet — this is the first question")

    used_openers = {q for q in (question_opener(previous) for previous in asked) if q}
    if used_openers:
        # Offer unused openings rather than listing the banned ones. Telling a
        # small model "do not start with X" makes X more salient, and it copies
        # the very phrase it was told to avoid; a positive menu steers it away
        # without naming the repeated phrasing.
        #
        # "Unused" means genuinely different, not a re-spelling: the frame list
        # holds near-duplicates such as "what is the difference between" and
        # "what is the difference", and offering those would steer the model
        # straight back into the phrasing that was just used.
        unused = unused_opening_frames(used=used_openers, limit=5)
        if unused:
            user_lines.append("")
            user_lines.append("=== SUGGESTED OPENINGS NOT USED YET ===")
            user_lines.append(
                "Start this question with one of these unused phrasings: "
                + ", ".join(f'"{item}"' for item in unused)
                + ". Any of them is fine as long as the question fits."
            )

    rendered_few_shot = render_few_shot(
        few_shot if few_shot is not None else select_few_shot(context, turn, asked)
    )
    if rendered_few_shot:
        user_lines.append("")
        user_lines.append(rendered_few_shot)

    user_lines.append("")
    user_lines.append("=== THIS TURN ===")
    user_lines.extend(turn.as_lines())
    if turn.focus_type and turn.focus_status != "behavioral":
        user_lines.append(
            f"JD importance of the focus skill: {turn.focus_type} "
            f"({'weight it higher' if turn.focus_type == 'required' else 'nice-to-have'})"
        )
    # Sub-aspect rotation, last so it stays in the variable suffix. Supplements
    # the duplicate gate: the gate catches a question that was actually asked,
    # this steers the model away from re-asking the same angle in the first
    # place, which is what turns a 20s retry into a first-attempt success.
    # Behavioral turns are skipped - a story question is not about a facet.
    if turn.focus_status != "behavioral":
        rotation = aspect_rotation_line(turn.focus_skill, asked)
        if rotation:
            user_lines.append(rotation)
    user_lines.append(
        "Generate one NEW question for this turn. It must be specific to this JD and this candidate, "
        "must not repeat the questions listed above, and must respect the output contract."
    )
    user_lines.append(
        "Do not repeat, reformat or summarise any candidate, job description or matching data. "
        "Never leave the field empty: \"question\" must contain the complete question text "
        "(a full sentence a candidate can read aloud)."
    )
    user_lines.append('Reply with exactly one JSON object: {"question":"..."}')
    if not provider_enforces_schema():
        # Only paid for on providers that do not constrain decoding. On Ollama
        # the JSON schema is compiled to a grammar, so the decoder cannot emit a
        # second field and this text is pure prefill cost (it was 374 chars of
        # the system prompt before this split). On OpenAI/Mistral the schema is
        # validated after generation, and Llama 3 / Groq / Together may not even
        # accept one, so the contract has to be stated in prose.
        user_lines.append(
            "Output contract: exactly one JSON object, exactly one field named "
            '"question", its value a non-empty string. Emit no other field '
            "(no difficulty, skill, role, answer, category or metadata) and no "
            "text outside the JSON object."
        )

    if validation_problems:
        user_lines.append("")
        user_lines.append("=== YOUR PREVIOUS RESPONSE WAS REJECTED ===")
        for problem in validation_problems:
            user_lines.append(f"- {problem}")
        user_lines.append(
            "Fix these problems and return only the corrected JSON object with the single field \"question\"."
        )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(user_lines)},
    ]
