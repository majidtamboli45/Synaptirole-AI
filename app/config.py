import os
import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).parent
else:
    BASE_DIR = Path(__file__).resolve().parent.parent

DATA_DIR = BASE_DIR / "data"
MODEL_DIR = BASE_DIR / "models"
DB_DIR = BASE_DIR / "database"
OUTPUT_DIR = BASE_DIR / "output"
UPLOAD_DIR = DATA_DIR / "resumes"
JD_DIR = DATA_DIR / "job_descriptions"
KNOWLEDGE_DIR = DATA_DIR / "knowledge_base"
ONET_DIR = KNOWLEDGE_DIR / "O_NET"
ESCO_DIR = KNOWLEDGE_DIR / "ESCO"
PROMPT_DIR = DATA_DIR / "prompts"

for d in [DATA_DIR, MODEL_DIR, DB_DIR, OUTPUT_DIR, UPLOAD_DIR, JD_DIR, KNOWLEDGE_DIR, ONET_DIR, ESCO_DIR, PROMPT_DIR]:
    d.mkdir(parents=True, exist_ok=True)

DB_PATH = DB_DIR / "careerpilot.db"
JWT_SECRET = os.getenv("CP_JWT_SECRET", "careerpilot-dev-secret-change-in-prod")
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 24

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("CP_OPENAI_MODEL", "gpt-4o-mini")

# --- Phase 6: LLM provider abstraction (see app/llm/provider.py) ---
# One of: ollama (default, local, no key), openai, mistral, llama.
# "mistral" and "llama" are presets over the OpenAI-compatible backend, so each
# is only a base URL, a default model and an API key env var.
LLM_PROVIDER = os.getenv("CP_LLM_PROVIDER", "ollama")
# Shared fallback for whichever provider is active (preset-specific values win).
LLM_BASE_URL = os.getenv("CP_LLM_BASE_URL", "")
LLM_API_KEY = os.getenv("CP_LLM_API_KEY", "")
LLM_MODEL = os.getenv("CP_LLM_MODEL", "")
LLM_TIMEOUT = float(os.getenv("CP_LLM_TIMEOUT", "120"))
LLM_TEMPERATURE = float(os.getenv("CP_LLM_TEMPERATURE", "0.7"))
LLM_MAX_TOKENS = int(os.getenv("CP_LLM_MAX_TOKENS", "384"))

OPENAI_BASE_URL = os.getenv("CP_OPENAI_BASE_URL", "https://api.openai.com/v1")
MISTRAL_BASE_URL = os.getenv("CP_MISTRAL_BASE_URL", "https://api.mistral.ai/v1")
LLAMA_BASE_URL = os.getenv("CP_LLAMA_BASE_URL", "https://api.llama.com/v1")
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY", "")
LLAMA_API_KEY = os.getenv("LLAMA_API_KEY", "")

# --- Phase 6: local LLM (Ollama) backend - the default provider ---
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b")
OLLAMA_TIMEOUT = float(os.getenv("OLLAMA_TIMEOUT", "180"))
OLLAMA_TEMPERATURE = float(os.getenv("OLLAMA_TEMPERATURE", "0.7"))
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "8192"))
OLLAMA_NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "384"))
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "10m")
# A 4B model on a long structured prompt occasionally falls into a token
# repetition loop, which Ollama aborts with HTTP 500 "token repeat limit
# reached". A small explicit penalty plus the generator's retry loop covers it.
OLLAMA_REPEAT_PENALTY = float(os.getenv("OLLAMA_REPEAT_PENALTY", "1.1"))
# Requests are rejected unless they target a local Ollama server. Set to 1 to
# allow a LAN address (for example Ollama on another machine on the network).
OLLAMA_ALLOW_REMOTE = os.getenv("CP_OLLAMA_ALLOW_REMOTE", "0") == "1"

# --- Phase 6: prompt resources ---
QUESTION_PROMPT_PATH = PROMPT_DIR / "question_generation_system.md"
FEW_SHOT_PATH = PROMPT_DIR / "few_shot_examples.json"
FEW_SHOT_MAX = int(os.getenv("CP_FEWSHOT_MAX", "3"))
FEW_SHOT_MAX_CHARS = int(os.getenv("CP_FEWSHOT_MAX_CHARS", "2200"))
QUESTION_CONTEXT_MAX_CHARS = int(os.getenv("CP_QUESTION_CONTEXT_MAX_CHARS", "1500"))
QUESTION_MAX_CHARS = int(os.getenv("CP_QUESTION_MAX_CHARS", "600"))
# Enforced by the provider's JSON schema. On Ollama that is a decoding
# grammar, so the decoder cannot emit {"question":""}; on cloud providers it is
# validated after generation. See app/llm/provider.py.
QUESTION_MIN_LENGTH = int(os.getenv("CP_QUESTION_MIN_LENGTH", "12"))
QUESTION_MAX_RETRIES = int(os.getenv("CP_QUESTION_MAX_RETRIES", "3"))
QUESTION_DUPLICATE_THRESHOLD = float(os.getenv("CP_QUESTION_DUPLICATE_THRESHOLD", "0.75"))
# Catches reworded repeats ("What is Docker?" vs "Can you explain what Docker is?").
QUESTION_TOPIC_THRESHOLD = float(os.getenv("CP_QUESTION_TOPIC_THRESHOLD", "0.6"))
# One in every N turns is steered towards a role-relevant behavioral question
# (target mix is 80% technical / 20% behavioral).
QUESTION_BEHAVIORAL_EVERY = int(os.getenv("CP_QUESTION_BEHAVIORAL_EVERY", "5"))

# Prime the provider's prefix cache with the exact turn-1 prompt while the
# candidate is still on the setup screen. This moves the first question's cold
# prefill (~25s locally) off the critical path. Only useful for a provider that
# has a prefix cache; cloud providers no-op. Costs one full prefill of CPU time,
# so it is opt-out rather than opt-in.
QUESTION_WARM_PREFIX = os.getenv("CP_QUESTION_WARM_PREFIX", "1") == "1"

# How many upcoming questions are pre-generated in the background. A depth of 3
# means that while question N is on screen, N+1..N+3 are already computed, so the
# next question is served from memory instead of waiting 20-60s on the model.
# Deliberately small: every pre-generated question is planned against the
# history known at generation time, so a deep queue would keep asking questions
# the candidate has already been covered on.
QUESTION_PREFETCH_DEPTH = int(os.getenv("CP_QUESTION_PREFETCH_DEPTH", "3"))
# Consecutive background failures before the prefetch worker gives up and the
# error is surfaced on the next question. Stops a dead Ollama from spinning a
# worker thread forever.
QUESTION_PREFETCH_MAX_FAILURES = int(os.getenv("CP_QUESTION_PREFETCH_MAX_FAILURES", "3"))

# --- Phase 6: time-based interview ---
# The interview is bounded by a time budget, not by a question count: the
# planner derives every turn from history, and a new question is only started
# when there is enough time left to answer it.
INTERVIEW_DEFAULT_MINUTES = int(os.getenv("CP_INTERVIEW_MINUTES", "20"))
INTERVIEW_MIN_MINUTES = int(os.getenv("CP_INTERVIEW_MIN_MINUTES", "5"))
INTERVIEW_MAX_MINUTES = int(os.getenv("CP_INTERVIEW_MAX_MINUTES", "120"))
# Do not start a question with less time than this left on the clock.
INTERVIEW_MIN_REMAINING_SECONDS = int(os.getenv("CP_INTERVIEW_MIN_REMAINING_SECONDS", "45"))
# Soft pacing target per question, used for progress hints only.
INTERVIEW_SECONDS_PER_QUESTION = int(os.getenv("CP_INTERVIEW_SECONDS_PER_QUESTION", "150"))

# Phase 7 answer assessment. The scorer itself is deterministic and costs
# nothing, so these thresholds are the only thing that needs tuning: a low
# ASSESS_WEAK_BELOW sends more answers down the follow-up path.
ASSESS_WEAK_BELOW = int(os.getenv("CP_ASSESS_WEAK_BELOW", "40"))
ASSESS_STRONG_AT_OR_ABOVE = int(os.getenv("CP_ASSESS_STRONG_AT_OR_ABOVE", "70"))
ASSESS_MIN_WORDS = int(os.getenv("CP_ASSESS_MIN_WORDS", "12"))
ASSESS_STRONG_MIN_WORDS = int(os.getenv("CP_ASSESS_STRONG_MIN_WORDS", "35"))
# Answers within this many points of a band edge are marked `uncertain`. The
# LLM second opinion stays off until it is enabled, because it costs 20-60 s.
ASSESS_LLM_UNCERTAIN_MARGIN = int(os.getenv("CP_ASSESS_LLM_UNCERTAIN_MARGIN", "8"))
ASSESS_LLM_ENABLED = os.getenv("CP_ASSESS_LLM_ENABLED", "0") == "1"

# Phase 7 adaptive interview. The model marks each answer on technical
# correctness out of 100; below FOLLOWUP_THRESHOLD the same skill is probed
# instead of advancing. Question count is intentionally unbounded -- the
# interview runs until the time budget is spent.
FOLLOWUP_THRESHOLD = int(os.getenv("CP_FOLLOWUP_THRESHOLD", "40"))
ASSESS_TEMPERATURE = float(os.getenv("CP_ASSESS_TEMPERATURE", "0.2"))
# The assessment gates the next question, so it needs its own budget rather
# than borrowing the question timeout.
ASSESS_TIMEOUT = float(os.getenv("CP_ASSESS_TIMEOUT", "120"))
# A strong answer re-plans the queued question onto the same skill at a higher
# difficulty, which discards what the pre-fetcher already generated.
ASSESS_DISCARD_QUEUE_ON_ESCALATE = os.getenv("CP_ASSESS_DISCARD_QUEUE_ON_ESCALATE", "1") == "1"

# Phase 7 knowledge grounding. When the RAG indexes hold material for the
# question's skill the mark is graded against that material; when they do not,
# the model grades from its own knowledge instead. Retrieval is ~16 ms once the
# embedding model is warm, so grounding is close to free.
RAG_ASSESS_ENABLED = os.getenv("CP_RAG_ASSESS_ENABLED", "1") == "1"
# L2 distance on MiniLM-normalised embeddings. Measured against the built
# indexes: in-domain questions land at 0.43-1.07, off-topic ones at 1.57-1.61,
# so 1.25 separates them with headroom on both sides. Anything further is
# treated as "no coverage" and the model falls back to its own knowledge.
RAG_ASSESS_MAX_DISTANCE = float(os.getenv("CP_RAG_ASSESS_MAX_DISTANCE", "1.25"))
RAG_ASSESS_TOP_K = int(os.getenv("CP_RAG_ASSESS_TOP_K", "3"))
RAG_ASSESS_CHUNK_CHARS = int(os.getenv("CP_RAG_ASSESS_CHUNK_CHARS", "350"))
# A hard cap keeps the grounded prefix identical across turns, which is what
# lets Ollama's prefix cache skip re-reading it.
RAG_ASSESS_MAX_CONTEXT_CHARS = int(os.getenv("CP_RAG_ASSESS_MAX_CONTEXT_CHARS", "1600"))
# Cold-loading the embedding model costs ~14 s, so it is warmed off the answer
# path. If it is not ready the model simply grades from its own knowledge.
RAG_ASSESS_WARM_TIMEOUT = float(os.getenv("CP_RAG_ASSESS_WARM_TIMEOUT", "30"))
# Cap the verdict's own length: a terse verdict decodes far faster, and this is
# the main lever on the assessment's wall time.
ASSESS_MAX_PREDICT = int(os.getenv("CP_ASSESS_MAX_PREDICT", "220"))
# The split assessment (Phase 7 §5.2). The blocking call that decides the next
# question only asks for the technical score, which is a ~10-token decode; the
# strengths/weaknesses/feedback are a second, asynchronous call that never blocks
# the candidate. Separate budgets so each stays terse.
ASSESS_SCORE_MAX_PREDICT = int(os.getenv("CP_ASSESS_SCORE_MAX_PREDICT", "60"))
ASSESS_DETAIL_MAX_PREDICT = int(os.getenv("CP_ASSESS_DETAIL_MAX_PREDICT", "200"))
# The soft quality gates (focus skill, opener variety) are dormant whenever the
# focus skill is empty, and active whenever it is not. Each rejection costs a
# full extra model call, so retrying three times could add ~45 s to a single
# question. One retry keeps the gate's benefit - a bad question is still thrown
# away once - while bounding the damage to one extra call. Set to 1 to never
# retry on a soft gate.
QUESTION_SOFT_RETRY_LIMIT = int(os.getenv("CP_QUESTION_SOFT_RETRY_LIMIT", "2"))# How long after startup the RAG warm-up begins. Loading the embedding model is
# CPU-heavy and would otherwise compete with the first question's prefix warm;
# nothing needs RAG until an answer is submitted, so the wait is free.
RAG_WARMUP_DELAY_SECONDS = float(os.getenv("CP_RAG_WARMUP_DELAY_SECONDS", "8"))
# Maps a JD skill onto the RAG index that actually holds material for it. Any
# skill not listed here is tried verbatim, then against RAG_SKILL_FALLBACKS.
RAG_SKILL_INDEX_MAP = {
    "postgres": "postgresql", "postgresql": "postgresql", "psql": "postgresql",
    "mysql": "mysql", "mongo": "mongodb", "mongodb": "mongodb",
    "k8s": "kubernetes", "kubernetes": "kubernetes",
    "gcp": "gcp", "google cloud": "gcp", "aws": "aws", "azure": "aws",
    "ci/cd": "ci_cd", "cicd": "ci_cd", "ci": "ci_cd",
    "github actions": "github_actions", "jenkins": "jenkins",
    "node": "nodejs", "nodejs": "nodejs", "node.js": "nodejs",
    "js": "javascript", "javascript": "javascript", "ts": "javascript",
    "typescript": "javascript",
    "ml": "machine_learning", "machine learning": "machine_learning",
    "ai": "machine_learning", "dl": "deep_learning",
    "deep learning": "deep_learning",
    "terraform": "terraform", "iac": "terraform",
    "system design": "system_design", "oop": "oops",
    "data science": "data_science", "nlp": "nlp",
    "html": "html_css", "css": "html_css", "reactjs": "react",
    "git": "git", "linux": "linux", "fastapi": "fastapi",
    "spring boot": "spring", "django": "django", "java": "java",
    "python": "python", "sql": "sql", "dbms": "dbms",
    "docker": "docker", "cpp": "cpp", "c++": "cpp", "dsa": "dsa",
    "statistics": "statistics", "llm": "llm", "mlops": "mlops",
    "genai": "llm", "rag": "llm",
}
RAG_SKILL_FALLBACKS = ("dbms", "python", "system_design")

EMBEDDING_MODEL = os.getenv("CP_EMBEDDING_MODEL", "all-MiniLM-L6-v2")
SPACY_MODEL = os.getenv("CP_SPACY_MODEL", "en_core_web_sm")
SPACY_MODEL_FALLBACKS = ["en_core_web_lg", "en_core_web_md", "en_core_web_sm"]
RESUME_NER_MODEL = os.getenv(
    "CP_RESUME_NER_MODEL",
    str(MODEL_DIR / "ner_resume_model"),
)
RAG_INDEX_ROOT = DATA_DIR / "rag" / "indexes"

RAG_CHUNK_SIZE = int(os.getenv("CP_RAG_CHUNK_SIZE", "600"))
RAG_CHUNK_OVERLAP = int(os.getenv("CP_RAG_CHUNK_OVERLAP", "100"))
RAG_TOP_K = int(os.getenv("CP_RAG_TOP_K", "3"))

ROLE_SKILLS = {
    "software_developer": ["python", "java", "cpp", "oops", "dbms", "dsa", "mysql", "nodejs", "spring", "fastapi", "django", "git", "github_actions", "system_design"],
    "data_scientist": ["python", "statistics", "machine_learning", "deep_learning", "data_science", "sql"],
    "ml_engineer": ["python", "machine_learning", "deep_learning", "mlops", "docker", "git"],
    "ai_engineer": ["python", "nlp", "llm", "machine_learning", "deep_learning", "docker", "git"],
    "frontend_developer": ["javascript", "react", "html_css", "git"],
    "backend_developer": ["java", "python", "mysql", "dbms", "docker", "oops", "nodejs", "spring", "fastapi", "django", "git", "system_design"],
    "devops_engineer": ["docker", "kubernetes", "terraform", "linux", "ci_cd", "aws", "gcp", "jenkins", "git", "github_actions"],
}

RAG_INDEX_ROOT.mkdir(parents=True, exist_ok=True)

FAISS_INDEX_PATH = MODEL_DIR / "faiss_index"
WHISPER_MODEL = os.getenv("CP_WHISPER_MODEL", "base")
XGBOOST_MODEL_PATH = MODEL_DIR / "xgboost" / "score_model.pkl"

SERVER_HOST = "0.0.0.0"
SERVER_PORT = 8000

LOG_LEVEL = os.getenv("CP_LOG_LEVEL", "INFO")
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)
