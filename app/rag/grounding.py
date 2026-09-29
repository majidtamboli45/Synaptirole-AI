"""Knowledge grounding for Phase 7 answer assessment.

Two jobs, both about keeping the answer path fast and honest:

1. **Retrieve fast.** The embedding model costs ~14 s to cold-load and the FAISS
   indexes are read from disk on first use, so both are warmed off the answer
   path on a daemon thread. Retrieval itself is ~16 ms once warm - far cheaper
   than the ~30 s model call it feeds.
2. **Refuse to ground on nothing.** A nearest-neighbour search always returns
   *something*, even for a topic the corpus has never heard of. Grading a
   Postgres answer against an unrelated cooking paragraph would be worse than
   not grounding at all, so results beyond
   :data:`app.config.RAG_ASSESS_MAX_DISTANCE` are discarded and the caller is
   told to grade from the model's own knowledge instead.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

from app import config
from app.utils import get_logger

logger = get_logger("rag_grounding")

_warm_lock = threading.Lock()
_warm_state = {"ready": False, "failed": False, "at": 0.0}
_known_skills: set[str] | None = None
_skill_lock = threading.Lock()


@dataclass
class Grounding:
    """What the knowledge base could tell us about this question."""

    grounded: bool = False
    reason: str = ""
    chunks: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    best_distance: float | None = None
    elapsed_ms: int = 0

    def context(self, max_chars: int | None = None) -> str:
        limit = max_chars or config.RAG_ASSESS_MAX_CONTEXT_CHARS
        return "\n".join(self.chunks)[:limit]


# --------------------------------------------------------------------------- #
# Warm-up
# --------------------------------------------------------------------------- #
def is_warm() -> bool:
    return bool(_warm_state["ready"])


def warm(skills: list[str] | None = None) -> bool:
    """Load the embedding model and the relevant indexes on a background thread.

    Returns immediately. Safe to call repeatedly and from any thread.
    """
    with _warm_lock:
        if _warm_state["ready"] or _warm_state["failed"]:
            return bool(_warm_state["ready"])

    def _run() -> None:
        started = time.monotonic()
        try:
            from app.rag.embedding_model import get_embedding_model

            if get_embedding_model() is None:
                _warm_state["failed"] = True
                logger.warning("RAG warm-up aborted: no embedding model available")
                return
            from app.rag.vector_database import load_index

            targets = skills or _candidate_skills(["python"])
            loaded = [s for s in targets if load_index(s)]
            if not loaded:
                logger.info("RAG warm-up: no indexes matched %s", targets)
            else:
                logger.info(
                    "RAG warm-up ready in %.1fs (%d indexes: %s)",
                    time.monotonic() - started, len(loaded), ", ".join(loaded),
                )
            _warm_state["ready"] = True
        except Exception:
            _warm_state["failed"] = True
            logger.warning("RAG warm-up failed; grading will use model knowledge", exc_info=True)

    threading.Thread(target=_run, daemon=True, name="rag-warmup").start()
    return False


def wait_ready(timeout: float | None = None) -> bool:
    """Block until warm. Only for tests and CLI paths - never the answer path."""
    limit = config.RAG_ASSESS_WARM_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if _warm_state["ready"]:
            return True
        if _warm_state["failed"]:
            return False
        time.sleep(0.05)
    return bool(_warm_state["ready"])


# --------------------------------------------------------------------------- #
# Skill resolution
# --------------------------------------------------------------------------- #
def available_skills() -> set[str]:
    """Index names present on disk, resolved once."""
    global _known_skills
    with _skill_lock:
        if _known_skills is None:
            try:
                root = config.RAG_INDEX_ROOT
                if root.exists():
                    _known_skills = {p.name for p in root.iterdir() if p.is_dir()}
                else:
                    _known_skills = set()
            except Exception:
                _known_skills = set()
    return _known_skills


def resolve_skills(skills: list[str] | None, question: str = "") -> list[str]:
    """Map JD skills onto indexes that actually exist.

    A skill like "postgres" has no directory of its own but "postgresql" does.
    When no usable skill is supplied the topic is inferred from the question
    text, because the live path frequently supplies nothing (see
    :func:`infer_skills`). Only if both fail do we fall back to the general
    indexes.
    """
    present = available_skills()
    out: list[str] = []
    for raw in skills or []:
        name = (raw or "").strip().lower()
        if not name:
            continue
        mapped = config.RAG_SKILL_INDEX_MAP.get(name)
        for candidate in (mapped, name, name.replace(" ", "_"), name.replace("-", "_")):
            if candidate and candidate in present and candidate not in out:
                out.append(candidate)
                break
    if out:
        return out
    inferred = infer_skills(question)
    if inferred:
        return inferred
    for fallback in config.RAG_SKILL_FALLBACKS:
        if fallback in present:
            out.append(fallback)
    return out


def _candidate_skills(skills: list[str]) -> list[str]:
    return resolve_skills(skills) or ["python"]


# --------------------------------------------------------------------------- #
# Skill inference
# --------------------------------------------------------------------------- #
# `current_focus_skill()` returns '' on most live turns (a pre-existing Phase 6
# planner quirk), and the manager therefore passes an empty skill list. Falling
# straight back to the general indexes in that case would grade, say, a neural
# network question against Postgres material - and report `grounded=True`, which
# is worse than not grounding. So when no usable skill is supplied the topic is
# inferred from the question text.
INDEX_KEYWORDS: dict[str, tuple[str, ...]] = {
    "machine_learning": ("machine learning", "gradient boost", "random forest",
                         "overfit", "overfitting", "regulariz", "cross validation",
                         "feature engineering", "hyperparameter", "svc", "classifier"),
    "deep_learning": ("neural network", "deep learning", "cnn", "rnn", "lstm",
                      "transformer", "backpropagation", "epoch", "gradient descent",
                      "embedding layer", "dropout"),
    "nlp": ("nlp", "natural language", "tokeniz", "tokenizer", "bag of words",
            "word embedding", "sentiment", "ner", "named entity", "language model"),
    "llm": ("llm", "large language model", "gpt", "prompt engineering", "fine tun",
            "fine-tun", "rag", "retrieval augmented", "transformer", "token context"),
    "mlops": ("mlops", "model deployment", "model serving", "mlflow", "feature store",
              "model registry", "drift", "canary deploy", "model monitoring"),
    "data_science": ("data science", "pandas", "numpy", "matplotlib", "eda",
                     "exploratory data", "dataframe", "jupyter"),
    "statistics": ("statistic", "hypothesis test", "p-value", "confidence interval",
                   "regression model", "bayesian", "variance", "distribution",
                   "standard deviation", "correlation", "a/b test"),
    "dsa": ("algorithm", "data structure", "big-o", "complexity", "binary search",
            "linked list", "binary tree", "hash table", "dynamic programming",
            "sorting", "stack", "queue", "recursion", "graph traversal"),
    "system_design": ("system design", "scalab", "load balanc", "microservice",
                      "distributed", "sharding", "replication", "throughput",
                      "latency", "caching", "high availability", "rate limit",
                      "message queue", "kafka", "service mesh", "architect"),
    "dbms": ("database", "sql", "query optimiz", "normalization", "normalisation",
             "join", "index", "transaction", "acid", "schema", "foreign key",
             "primary key", "stored procedure", "dbms"),
    "postgresql": ("postgres", "postgresql", "psql", "jsonb", "mvcc",
                   "explain analyze", "vacuum", "btree", "gin index"),
    "mysql": ("mysql", "innodb", "myisam", "mariadb"),
    "mongodb": ("mongo", "mongodb", "nosql", "document database", "aggregation pipeline"),
    "kubernetes": ("kubernetes", "k8s", "pod", "kubectl", "helm", "namespace",
                   "deployment", "service mesh", "container orchestr", "hpa",
                   "statefulset", "daemonset", "ingress"),
    "docker": ("docker", "container", "dockerfile", "image layer", "compose"),
    "devops": ("ci/cd", "pipeline", "jenkins", "github action", "deployment",
               "infrastructure", "ansible", "terraform", "provision"),
    "ci_cd": ("ci/cd", "continuous integration", "continuous delivery", "build pipeline",
              "github action", "jenkins", "workflow"),
    "github_actions": ("github action", "workflow file", "self-hosted runner"),
    "jenkins": ("jenkins", "jenkinsfile", "declarative pipeline"),
    "terraform": ("terraform", "hcl", "infrastructure as code", "iac",
                  "provisioner", "state file"),
    "aws": ("aws", "amazon web services", "s3", "ec2", "lambda", "iam",
            "cloudformation", "rds", "dynamodb"),
    "gcp": ("gcp", "google cloud", "bigquery", "cloud run", "gke", "cloud storage"),
    "linux": ("linux", "kernel", "bash", "systemd", "cron", "grep", "shell script",
              "file descriptor", "process"),
    "git": ("git", "branch", "merge conflict", "rebase", "commit", "cherry pick"),
    "python": ("python", "decorator", "generator", "asyncio", "pytest", "django",
               "flask", "list comprehension", "gil", "iterable", "metaclass"),
    "java": ("java", "jvm", "spring", "hibernate", "maven", "gradle", "servlet"),
    "spring": ("spring", "spring boot", "autowired", "bean", "spring mvc"),
    "javascript": ("javascript", "typescript", "closure", "prototype", "async await",
                   "event loop", "react", "node", "hoisting"),
    "nodejs": ("node", "express", "npm", "middleware", "nodejs"),
    "react": ("react", "jsx", "component", "hook", "useeffect", "rerender", "redux"),
    "django": ("django", "orm", "template tag", "wagtail", "rest framework"),
    "fastapi": ("fastapi", "pydantic", "asgi", "uvicorn", "dependency injection"),
    "cpp": ("c++", "cpp", "pointer", "template", "virtual function", "std::", "raii"),
    "oops": ("oop", "object oriented", "inheritance", "polymorphism", "encapsulation",
            "solid principle", "design pattern", "abstract class"),
    "html_css": ("html", "css", "flexbox", "grid layout", "dom", "selector",
                 "responsive design"),
}

_WORD = re.compile(r"[a-z0-9+#.]+")


def infer_skills(question: str, limit: int = 2) -> list[str]:
    """Pick the indexes a question is about, from its own text.

    Scores each index by how many of its keywords appear in the question, so
    "how do you regularize an overfit model" lands on ``machine_learning``
    without ever being told the skill.
    """
    if not question:
        return []
    tokens = set(_WORD.findall((question or "").lower()))
    text = (question or "").lower()
    present = available_skills()

    scored: list[tuple[int, str]] = []
    for index, keywords in INDEX_KEYWORDS.items():
        if present and index not in present:
            continue
        score = 0
        for kw in keywords:
            if " " in kw or "+" in kw or "." in kw:
                if kw in text:
                    score += 2  # multi-word phrases are strong evidence
            elif kw in tokens:
                score += 1
        if score:
            scored.append((score, index))

    if not scored:
        return []
    scored.sort(key=lambda p: (-p[0], p[1]))
    best = scored[0][0]
    # Only take ties, so an unrelated weak match cannot dilute the real one.
    return [idx for score, idx in scored[:limit] if score >= best]


# --------------------------------------------------------------------------- #
# Retrieval
# --------------------------------------------------------------------------- #
def ground(question: str, skills: list[str] | None = None) -> Grounding:
    """Retrieve reference material for ``question``, or explain why it could not.

    Never raises and never blocks for long: if the embedding model is not warm,
    or no index matches, the result is ``grounded=False`` with a reason, and the
    caller grades from the model's own knowledge.
    """
    started = time.perf_counter()
    if not config.RAG_ASSESS_ENABLED:
        return Grounding(reason="RAG grounding disabled by configuration")
    if not (question or "").strip():
        return Grounding(reason="no question text")
    if not is_warm():
        warm(skills)
        return Grounding(
            reason="embedding model still loading; grading from model knowledge",
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )

    resolved = resolve_skills(skills, question=question)
    if not resolved:
        return Grounding(
            reason="no RAG index covers this skill; grading from model knowledge",
            skills=[],
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )

    try:
        from app.rag.retriever import retrieve_context

        hits = retrieve_context(
            question,
            skills=resolved,
            top_k=config.RAG_ASSESS_TOP_K,
        )
    except Exception:
        logger.warning("retrieval failed; grading from model knowledge", exc_info=True)
        return Grounding(
            reason="retrieval failed; grading from model knowledge",
            skills=resolved,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )

    elapsed = int((time.perf_counter() - started) * 1000)
    if not hits:
        return Grounding(
            reason="no matches in the RAG index; grading from model knowledge",
            skills=resolved,
            elapsed_ms=elapsed,
        )

    # A nearest-neighbour search always returns something, so distance is the
    # only signal that says whether the corpus actually covers the topic.
    best = min(float(h.get("distance", 99.0)) for h in hits)
    if best > config.RAG_ASSESS_MAX_DISTANCE:
        logger.info(
            "no RAG coverage (best distance %.3f > %.2f); using model knowledge",
            best, config.RAG_ASSESS_MAX_DISTANCE,
        )
        return Grounding(
            grounded=False,
            reason=f"RAG has no close material (best distance {best:.2f}); using model knowledge",
            skills=resolved,
            best_distance=best,
            elapsed_ms=elapsed,
        )

    chunks: list[str] = []
    sources: list[str] = []
    budget = config.RAG_ASSESS_MAX_CONTEXT_CHARS
    for hit in hits:
        if float(hit.get("distance", 99.0)) > config.RAG_ASSESS_MAX_DISTANCE:
            continue
        text = str(hit.get("text") or "").strip()
        if not text:
            continue
        text = text[: config.RAG_ASSESS_CHUNK_CHARS]
        if budget - len(text) <= 0:
            break
        chunks.append(text)
        budget -= len(text) + 1
        src = str(hit.get("source") or "").strip()
        if src and src not in sources:
            sources.append(src)

    if not chunks:
        return Grounding(
            reason="RAG matches were too far to be relevant; using model knowledge",
            skills=resolved,
            best_distance=best,
            elapsed_ms=elapsed,
        )

    logger.info(
        "grounded on %d chunk(s) from %d skill(s) in %dms (best d=%.3f): %s",
        len(chunks), len(resolved), elapsed, best, ", ".join(sources[:2]),
    )
    return Grounding(
        grounded=True,
        reason=f"graded against RAG material (best distance {best:.2f})",
        chunks=chunks,
        sources=sources,
        skills=resolved,
        best_distance=best,
        elapsed_ms=elapsed,
    )
