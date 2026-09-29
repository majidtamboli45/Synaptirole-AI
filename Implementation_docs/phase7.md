# Phase 7 — Adaptive Interview Logic

> **Assigned to:** Majid
> **Status:** implemented
> **Validation:** `validate_phase7.py` — **194/194 PASS** (offline, LLM stubbed), plus a live `qwen3:4b` end-to-end run

---

## 1. Task name

**Adaptive interview logic: LLM answer assessment on technical correctness, an
adaptive state machine, and an overall technical score.**

This is the Phase 7 task list from `docs/Project.md`:

| Requirement | Status |
|---|---|
| Interview state machine (Initial → Follow-up / Advanced) | done |
| Answer quality assessment (heuristic + LLM-based) | done — both |
| Question selection based on the previous response | done |
| Max questions / time limits configuration | time limits done, count unbounded by design |

### The rules this implements

The model grades each answer on **technical correctness out of 100**, and that one
mark drives the interview:

| mark | state | what happens next |
|---|---|---|
| **< 40** | `FOLLOWUP` | probe the **same skill** with a follow-up |
| **40 – 69** | `ADVANCED` | move to the **next uncovered skill** |
| **≥ 70** | `ESCALATED` | escalate difficulty on the **same skill** |

**Question count is intentionally not fixed.** Questions keep being generated
until the time budget is spent, so the interview is bounded by the clock and
nothing counts questions to stop it.

**Overall technical score** is exactly:

```
overall = sum of the marks for every question asked / number of questions asked
```

Example — marks of 80, 30, 55, 100, 25: `290 / 5 = 58.0`.

---

## 2. What I implemented

### 2.1 LLM technical-correctness assessment

`app/llm/answer_evaluator.py` asks the active provider to mark the answer out of
100 on **technical correctness only**. The prompt explicitly forbids grading
style, tone, brevity, grammar, or confidence, so a short correct answer scores
high and a fluent wrong answer scores low.

The mark is read from `technical_score` (falling back to `score`), clamped to
0–100, and returned as an `AnswerEvaluation` carrying strengths, weaknesses and
feedback.

**The mark is never invented.** If the model is unreachable or its reply cannot
be parsed, the result is `ok=False` with no usable mark. The previous code
returned a fabricated `{"score": 50, ...}` on a parse failure, which would have
silently corrupted the overall score — the arithmetic mean would absorb a
constant 50 for every failed assessment. That behaviour is gone, and a test
pins it (`an unreachable model is not silently scored 50`).

### 2.2 RAG-grounded assessment, with model-knowledge fallback

The mark is graded against the project's own RAG indexes when they hold material
for the question's skill, and from the model's own knowledge when they do not.
`app/rag/grounding.py` does the retrieving; `app/llm/answer_evaluator.py`
decides which of two prompts to send.

**Relevance is the whole problem.** A FAISS nearest-neighbour search always
returns *something*, even for a topic the corpus has never heard of. Grading a
Postgres answer against an unrelated paragraph would be worse than not grounding
at all. Distances were measured across the built indexes to find a real split:

| Query | Best distance | Verdict |
| --- | --- | --- |
| "how does a kubernetes pod get scheduled" | 0.428 | covered |
| "python garbage collection cycles" | 0.432 | covered |
| "binary search time complexity" | 0.568 | covered |
| "jsonb vs json schema validation postgres" | 1.070 | covered |
| "what is the capital of France" | 1.586 | **not covered** |
| "how to bake sourdough bread" | 1.569 | **not covered** |
| "best pizza topping in Naples" | 1.614 | **not covered** |

In-domain questions land at 0.43–1.07 and off-topic ones at 1.57–1.61, so
`RAG_ASSESS_MAX_DISTANCE = 1.25` separates them with headroom on both sides.
Anything beyond it is discarded and the model is told, in the prompt, that no
reference material exists and that it should fall back to its own knowledge and
be calibrated. Retrieval failure, a corrupt index and a cold embedding model all
take the same path.

**Skill names rarely match index names.** `RAG_SKILL_INDEX_MAP` maps JD wording
onto the index that actually holds material for it — `postgres`→`postgresql`,
`k8s`→`kubernetes`, `node.js`→`nodejs`, `mongo`→`mongodb`, `dl`→`deep_learning`.

**...and there is a second failure underneath it.** The live path supplies no
skill at all, because `current_focus_skill()` returned `''` on every live turn —
a Phase 6 planner bug (§5.10, fixed in Phase 6 §4.1). The first version fell
straight through to the general fallback indexes, and the result was the worst
possible outcome:

| Question | Index actually used | Distance | Reported |
| --- | --- | --- | --- |
| "How do you prevent a neural network from overfitting…?" | `dbms`, `python`, `system_design` | 0.70 | `grounded=True` |

A machine-learning answer graded against Postgres and Python chunks, while
claiming to be grounded. It is worse than not grounding, because the fallback
path at least tells the model it is on its own.

So when no usable skill is supplied, the topic is **inferred from the question
text** (`infer_skills`). Each index carries a keyword list, multi-word phrases
count double, and only ties at the top score are kept, so a weak unrelated match
cannot dilute the real one. Routing works with no skill at all:

| Question (no skill given) | Index used | Distance |
| --- | --- | --- |
| "How do you prevent a neural network from overfitting…?" | `deep_learning` | 0.72 |
| "Explain gradient boosted trees vs random forests…" | `machine_learning` | 0.70 |
| "What is a k-fold cross validation and why use it?" | `machine_learning` | 0.44 |
| "How does a Kubernetes pod get scheduled onto a node?" | `kubernetes` | 0.44 |
| "What is a hash table and what is its average time complexity?" | `dsa` | 0.57 |
| "Explain the CAP theorem tradeoffs in a distributed system." | `system_design` | 0.52 |
| "What is the capital of France?" | *(nothing inferred)* → falls back | 1.34 |

**Latency was a hard requirement**, and grounding is close to free once warm:

| Stage | Cost |
| --- | --- |
| Embedding model cold load | 13–14 s — **paid once at startup** |
| First retrieval (incl. index load) | 8–55 ms |
| Steady-state retrieval | **8–17 ms** |
| Grounded context added | 1,052 chars (~263 tokens) |
| A/B: grounded vs model-only, warm | 18.0 s vs 17.4 s (**+0.6 s**) |

Three things keep it there. The embedding model and indexes are warmed on a
daemon thread at startup, alongside the existing spaCy/ontology warm-up; while
they are still loading, `ground()` returns in ~1 ms with `grounded=False` rather
than stalling the answer path for 14 s. The context is hard-capped at 1,600
chars, which also keeps the grounded prefix byte-identical across turns so
Ollama's prefix cache can skip re-reading it. And the verdict itself is capped
at 220 tokens, with `maxLength`/`maxItems` compiled into the JSON schema — a
verbose verdict is the single biggest cost on this path.

Grounding also did not cost accuracy. Against the same question, the model gave
**85/100** to a correct answer and **25/100** to a wrong one that claimed B-trees
are for strings and hash indexes for numbers — a 60-point separation, with the
wrong answer correctly routed to a follow-up. The ungrounded model scored the
same pair 95 and 25.

**Provenance is persisted.** `InterviewQuestion.rag_verification` had existed in
the schema since the column was added, but nothing ever wrote to it — the
"verified against the knowledge base" claim was unimplementable. Each mark now
records whether it was grounded, the distance that justified it, the source
documents, and the retrieval time, so a disputed mark can be audited:

```
rag: graded against RAG material (best distance 0.73) | sources: postgresql-up-and-running... | retrieval 12ms
model-knowledge: RAG has no close material (best distance 1.59); using model knowledge
```

### 2.3 The adaptive state machine

`app/interview/adaptive_state.py`. `decide(mark, focus_skill)` is a **pure
function** — no model call — which is what makes the adaptive behaviour testable
offline. It returns an `AdaptiveDecision` carrying the state, the action, the
mark, and whether the queued question must be discarded.

A missing mark (`None` or `assessed=False`) advances on the ordinary plan rather
than stalling the interview, and records that no mark exists.

### 2.4 Overall score

`ScoreLedger` in the same module. `record(mark)` accumulates; `overall` is
`total / asked`, returning `0.0` when nothing has been asked so there is no
division by zero.

**Follow-up questions count in both halves of the average.** A follow-up is a
question asked, so its mark is in the sum and it is in the denominator. This
means follow-ups pull the overall score down, which is the direct consequence of
the formula as specified — flagging it here rather than quietly changing it.

### 2.5 Question selection

- **Follow-up** — `app/interview/followup_question.py` generates a follow-up
  aimed at the specific gaps the assessment identified, on the same skill, and
  puts it at the **head** of the pre-fetched queue, so the questions already
  prepared for later are kept and asked after it.
- **Escalation** — `AdaptiveQuestionGenerator.set_next_turn()` and
  `escalate_turn()` force the next question onto the same skill one rung higher
  on the `DIFFICULTY_ORDER` ladder, and discard the queue, because the queued
  question was planned for the *next* skill at base difficulty. The forced plan
  is consumed exactly once.
- **Advance** — the queue is left alone; the pre-fetched question is already
  planned for the next uncovered skill, so this path wastes nothing.

#### The follow-up took three attempts to get right

Both problems below were found only by running the real model; all 194 stubbed
tests had passed at the time.

1. **It emitted 115 seconds of chain-of-thought** instead of a question. The
   free-text path left the model unconstrained, and it narrated its whole
   analysis. The follow-up is now generated under the **question schema**, so the
   grammar pins it to one `{"question": "..."}` string. 115.7 s → **7–9 s**.
2. **It then copied the parent question verbatim**, every time. With the previous
   question in the prompt, a 4B model constrained to a question-shaped grammar
   simply reproduces the most question-shaped string it can see. The parent
   question is now **kept out of the prompt entirely** and used only for a
   post-hoc duplicate check via the existing `is_duplicate_question()` gate.

With those fixed, three consecutive live attempts produced genuinely different
questions on the same skill, each ~7–9 s and one sentence long. If a follow-up
still comes back as a restatement it is discarded, and the interview simply
advances — a duplicate follow-up is worse than none.

### 2.6 Free heuristic pre-pass

`app/interview/answer_assessment.py` scores an answer in **137 µs** with no
model call, using weighted components (length 20, skill coverage 30, concrete
detail 15, reasoning markers 20, no hedging 15).

This is **not** the authoritative mark — the LLM's mark drives adaptivity and
the score. The heuristic supplies instant diagnostics for the UI and log at
negligible cost. It was built first, before the decision to make the LLM
authoritative.

Two bugs it caught during development are pinned by regression tests:

- A short name-drop ("Yes I have used Kubernetes before in my last role") scored
  **82/strong** on skill name-dropping alone, while simultaneously emitting the
  signal "too short to assess" — the verdict contradicted itself. An answer under
  `ASSESS_MIN_WORDS` can now never exceed `ok` and is always flagged uncertain.
- A single structure marker inside a fragment was credited as reasoning. A
  marker now only counts when the answer is long enough to actually demonstrate
  it.

### 2.7 Concurrency

The mark decides the next question, so the next question **cannot** be requested
until the assessment lands. Grading is a model call costing 20–60 s, so it runs
on a daemon worker thread and the GUI never blocks:

```
submitInterviewAnswer (GUI thread)
  └─ manager.submit_answer(...)      persists, returns immediately
  └─ _start_answer_assessment()      daemon thread
       └─ manager.assess_pending_answer()   LLM mark + decision
            └─ follow-up generation (only when the mark is < 40)
       └─ _request_next_question()    only after the decision is applied
```

A failed assessment advances normally rather than stalling, and a failed
follow-up is swallowed (logged) so one model error cannot end the interview.

---

## 3. File changes

| File | Change |
|---|---|
| `app/interview/adaptive_state.py` | **new** — `InterviewState`, `AdaptiveDecision`, `decide()`, `ScoreLedger` |
| `app/interview/answer_assessment.py` | **new** — free heuristic pre-pass, `assess_answer()` |
| `app/llm/answer_evaluator.py` | **rewritten** — LLM technical-correctness marking on the provider abstraction; no fabricated score; **RAG-grounded with a model-knowledge fallback, provenance and latency reporting** |
| `app/rag/grounding.py` | **new** — background warm-up, skill→index resolution, **question-text skill inference**, distance-thresholded retrieval, `Grounding` result with a reason for every outcome |
| `app/interview/followup_question.py` | **rewritten** — same-skill follow-up generated under the question schema, aimed at the assessed gaps, duplicate-gated, no crash on model failure |
| `app/interview/__init__.py` | `submit_answer` now queues the assessment instead of blocking; added `assess_pending_answer`, `has_pending_assessment`, `_apply_decision`, `_persist_mark`, `_rag_note`, `overall_score`, `score_summary`; **fixed a dead `INTERVIEW_MINUTES` import that made the whole interview package unimportable**; `assess_pending_answer` **pauses the prefetch for its duration** (§5.1); **the verdict is split so only the mark blocks** — `assess_pending_answer` calls `evaluate_score_fast`, then `_start_details` / `_run_details` / `_release_deferred_details` / `_next_question_is_ready` run the commentary on a daemon thread, held until the next question is on screen (§5.2); `submit_answer` pauses the prefetch as soon as the answer lands, to drain any in-flight generation |
| `app/llm/question_generator.py` | added `current_focus_skill()`, `set_next_turn()`, `clear_next_turn()`, `escalate_turn()`; imported `DIFFICULTY_ORDER`; **the soft-retry cap is now honoured** — `generate_question()` accepts a near-miss once `attempt >= QUESTION_SOFT_RETRY_LIMIT`, and added `pause_prefetch()` / `resume_prefetch()` (§5.1) |
| `app/llm/provider.py` | added `assessment_schema()` — a second output shape needs its own schema (see §4.1), length-capped for latency; **and `score_schema()` / `detail_schema()`** for the split verdict (§5.2) |
| `app/ui/app_controller.py` | added `_start_answer_assessment()` / `_run_answer_assessment()`; the next question now waits for the mark, off the GUI thread; **RAG warm-up added to the startup background warm** |
| `app/config.py` | added `FOLLOWUP_THRESHOLD`, `ASSESS_TEMPERATURE`, `ASSESS_TIMEOUT`, `ASSESS_DISCARD_QUEUE_ON_ESCALATE`, the `ASSESS_*` heuristic knobs, and the `RAG_ASSESS_*` / `RAG_SKILL_*` grounding knobs; **`CP_ASSESS_SCORE_MAX_PREDICT` and `CP_ASSESS_DETAIL_MAX_PREDICT`** for the split verdict (§5.2) |

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CP_FOLLOWUP_THRESHOLD` | `40` | mark below which a follow-up is asked |
| `CP_ASSESS_STRONG_AT_OR_ABOVE` | `70` | mark at or above which difficulty escalates |
| `CP_ASSESS_TEMPERATURE` | `0.2` | low, so marks stay stable across turns |
| `CP_ASSESS_TIMEOUT` | `120` | the assessment has its own budget, not the question one |
| `CP_ASSESS_MAX_PREDICT` | `220` | caps the **legacy full verdict's** length; 150 is the measured floor before the JSON truncates (§5.1) |
| `CP_ASSESS_SCORE_MAX_PREDICT` | `60` | caps the **blocking score-only** call; the schema already limits it to ~10 tokens, so this is headroom (§5.2) |
| `CP_ASSESS_DETAIL_MAX_PREDICT` | `200` | caps the **background commentary** call (§5.2) |
| `CP_ASSESS_DISCARD_QUEUE_ON_ESCALATE` | `1` | set `0` to serve the queued question instead of re-planning |
| `CP_INTERVIEW_MINUTES` | `20` | the interview length — **there is no question cap** |
| `CP_QUESTION_SOFT_RETRY_LIMIT` | `2` | focus-gate retries before a near-miss is accepted (1 retry at the default); the hard budget is still `QUESTION_MAX_RETRIES` (§5.1) |
| `CP_RAG_ASSESS_ENABLED` | `1` | set `0` to grade purely from model knowledge |
| `CP_RAG_ASSESS_MAX_DISTANCE` | `1.25` | relevance cut-off; above it the RAG has no coverage (§2.2) |
| `CP_RAG_ASSESS_TOP_K` | `3` | chunks considered per question |
| `CP_RAG_ASSESS_CHUNK_CHARS` | `350` | chars kept per chunk |
| `CP_RAG_ASSESS_MAX_CONTEXT_CHARS` | `1600` | total grounded context, and keeps the prefix cacheable |
| `CP_RAG_ASSESS_WARM_TIMEOUT` | `30` | how long a blocking caller waits for warm-up |

> If you tune `CP_RAG_ASSESS_MAX_DISTANCE`, re-check it against the table in
> §2.2 — the threshold only works because it sits in the gap between the measured
> in-domain and off-topic bands.


---

## 4. Two latent bugs found by running the real model

Both of these passed all 173 offline tests and were caught only by a live
`qwen3:4b` run. Both were structural, not tuning.

### 4.1 Every output shape was pinned to the *question* grammar

`ollama_client.chat()` defaults to `json_mode=True`, which compiles
`QUESTION_JSON_SCHEMA` into Ollama's decoding grammar. Phase 6 only ever made
question calls, so a single global question schema was harmless then.

Phase 7 added a second output shape, and the assessment inherited the constraint.
Asked to mark technical correctness, the model dutifully replied:

```json
{"question": "What is the difference between docker build and docker run?"}
```

The grammar made `technical_score` **structurally impossible** — no prompt
wording could have fixed it, and the result was a silent advance with no mark
recorded. The fix is `provider.assessment_schema()` plus passing it to `chat()`.
Hosted providers take the same route.

**Lesson:** a decoder-level constraint is global state. Any new call site must
pass its own schema explicitly, and the offline suites cannot catch this class of
bug because a stubbed provider has no grammar.

### 4.2 `app/interview/__init__.py` could not be imported

It imported `INTERVIEW_MINUTES` from `app.config`, which has never existed (the
real names are `INTERVIEW_DEFAULT_MINUTES`, `INTERVIEW_MIN_MINUTES`,
`INTERVIEW_MAX_MINUTES`). The import was unused, and it stayed invisible because
`from app.interview import InterviewManager` sits *inside*
`app_controller._run_interview` — so pressing **Start** in the GUI would have
raised `ImportError` and no interview could begin.

Neither the Phase 6 suite nor the provider suite exercised that path. Worth
knowing: the offline suites do not cover interview startup.

---

## 5. Known limitations

1. **The assessment adds latency to every question.** The next question waits for
   the mark, so each turn pays roughly one extra local inference on top of
   generation. Pre-fetching hides the generation cost but cannot hide the
   assessment, because the mark is what chooses the next question. A weak answer
   pays twice, since it also generates a follow-up. This was accepted in favour
   of correct adaptive behaviour, and two mitigations were added in §5.1:
   pausing the prefetch during the assessment, and capping the focus-gate
   retries. The measured steady-state cost is ~17 s on `qwen3:4b` (see §5.1).
2. **A strong answer discards a pre-generated question.** Honouring escalation
   on the same skill means the queued question — planned for the next skill — is
   thrown away and regenerated. `CP_ASSESS_DISCARD_QUEUE_ON_ESCALATE=0` trades
   adaptivity for that generation.
3. **The mark is a model judgement, so it is not perfectly repeatable.** The same
   answer graded twice can differ. The 40 and 70 boundaries are hard cut-offs, so
   an answer sitting near one can flip sides between turns. A hysteresis band
   (e.g. re-ask only below 35 after a previous 45) would smooth this and is not
   implemented.
4. **Only local Ollama has been exercised end to end.** The assessment goes
   through the provider abstraction, so OpenAI/Mistral/Llama will work, and they
   take the same explicit `assessment_schema()`, but they have never been run
   against a live account. A hosted provider that rejects the schema would fail
   the assessment and the interview would advance unassessed.
5. **The overall score counts follow-ups in the denominator.** Implemented as
   specified; if a candidate is probed twice on one skill, both marks weigh
   equally in the mean.
6. **The heuristic and the LLM can disagree**, and nothing reconciles them. The
   LLM mark always wins. The heuristic is diagnostics only.
7. **The relevance threshold is a single global number.** `1.25` was measured on
   MiniLM-normalised distances across 35 indexes and separates the in-domain and
   off-topic bands cleanly, but it is not per-skill, and it assumes the embedding
   model is unchanged. Swap `CP_EMBEDDING_MODEL` and the threshold must be
   re-measured. A future version should calibrate per index, or re-embed with a
   proper distance floor.
8. **Grounding can only help topics the corpus covers.** 35 of the skills have
   indexes. Anything else falls back to model knowledge, which is the intended
   behaviour but means coverage is uneven across a mixed JD.
9. **Grounding makes the mark slightly stricter.** On the test question the
   grounded verdict was 85 where the ungrounded one was 95 — the reference
   material gives the model more specific things to miss. Both land in the same
   `strong` band, so behaviour was unchanged, but a candidate sitting just under
   a threshold could be moved by it.
10. ~~**A focus skill is sometimes empty.**~~ **Resolved.** `current_focus_skill()`
    returned `''` on every live turn, which made the "same skill" targeting in
    the follow-up and escalation rules best-effort. The cause was a key mismatch
    upstream: `compute_weighted_skill_gap()` returns the per-skill status only
    inside `priority_rankings` and never returned `matched_skills` /
    `partial_skills` / `gap_skills`, which is what `focus_candidates()` reads.
    Fixed in Phase 6 §4.1, so the focus skill is now a real skill and the
    follow-up / escalation rules act on it. The RAG index routing no longer
    depends on the §2.2 question-text inference, though that inference remains as
    a fallback.
11. **The focus gate now actually runs, so questions can be slower.** It was
    inert while the focus skill was empty. A question that drifts off the planned
    skill is rejected and regenerated, costing an extra model call. Since the
    focus plan was populated (§4.1) the gate fires often, so the retries are now
    **capped**: `CP_QUESTION_SOFT_RETRY_LIMIT` (default `2`) gives the model
    exactly one corrective retry before the near-miss is accepted, instead of the
    three-attempt hard budget (16–25 s per retry on `qwen3:4b`). §5.1 explains
    why one retry is still worth keeping.

### 5.1 Per-turn wait time (measured)

The candidate-facing wait is the assessment plus the next-question hand-off, so
both were instrumented (`live_turn_timing.py` against `qwen3:4b`, warm):

| Phase | Time |
|---|---|
| question generation (prefetch, hidden) | 14–16 s |
| **assessment** | **~17 s steady-state; 41 s if the prefetch is running** |
| next question (advance, served from queue) | **0.0–5.7 s** |
| follow-up (weak answer) | 15–21 s |
| escalation regen (strong answer) | 12–16 s |

Two changes followed from this:

* **The assessment pauses the prefetch.** The local model serves one request at
  a time, so a prefetch generating in the background roughly *doubled* the
  assessment (41.0 s vs 13–18 s on the same machine). `assess_pending_answer()`
  now calls `pause_prefetch()` for its duration and `resume_prefetch()` right
  after, keeping everything already queued (so an advance still serves instantly).
  A/B, same warm process: **19.9 s running → 18.6 s paused median, and the worst
  case dropped 36.5 s → 25.8 s** — the gain is largest exactly when it matters,
  right after an escalation has emptied the queue.
* **The focus-gate retries are capped.** The gate is a soft gate by design (a
  near-miss question is always better than a 45 s wait), and the cap is what
  makes that true in practice: `generate_question()` accepts the near-miss once
  `attempt >= CP_QUESTION_SOFT_RETRY_LIMIT` (default 2 = one retry). The hard
  budget (`QUESTION_MAX_RETRIES`) still guards duplicate/contract failures.
* **The verdict decode is trimmed.** `CP_ASSESS_MAX_PREDICT` (220) is close to
  the floor for a valid verdict: measured at 150 the JSON still parses
  (16.9 s vs 17.7 s, −1 s) but at 100/80 the model truncates mid-object and the
  reply is unusable. 220 is kept as the default for headroom.

End-to-end turn cost after the changes: a passable answer pays **assessment only
(~17 s, next question already queued)**; a weak answer pays **~33 s** (assessment
+ follow-up, the follow-up itself queued ahead of anything else); a strong answer
pays **~31 s** (assessment + the escalated question's regeneration, because
escalation has to discard the queue by design).

### 5.2 The next question after Submit (measured)

The remaining wait was the verdict itself: ~17 s of decoding to produce one
integer the decision actually needs. The verdict was split in two.

**What blocks and what does not.** `decide()` reads exactly one field,
`technical_score`. The strengths, weaknesses and feedback are consumed only as
follow-up gap hints and for the report. So the blocking call now asks for the
mark alone:

| Call | Prompt | Decode cap | Measured (`qwen3:4b`, warm) |
|---|---|---|---|
| `evaluate_score_fast` — **blocking** | score only | `CP_ASSESS_SCORE_MAX_PREDICT` = 60 | **5.5–7.3 s** |
| `evaluate_answer` — legacy, unchanged | full verdict | `CP_ASSESS_MAX_PREDICT` = 220 | 17.8–22.3 s |
| `evaluate_details` — **background** | commentary only | `CP_ASSESS_DETAIL_MAX_PREDICT` = 200 | 12.5–13.7 s |

The score schema is a one-field object, so the decoding grammar leaves the model
no room to pad: ~10 tokens instead of ~150–220. `evaluate_answer` is kept
verbatim (single call, same schema) so the existing tests and any other caller
are unaffected.

**A/B on the real manager** (`live_turn_ab.py`, 4 turns, warm `qwen3:4b`, 20 s of
thinking time between answers so the prefetch behaves as it does in a real
interview; both arms drive the identical code path, the `old` arm swapping in
`evaluate_answer`):

| | old (full verdict blocks) | new (score blocks) |
|---|---|---|
| candidate wait, median | **55.2 s** | **41.4 s** |
| candidate wait, range | 47.4–84.2 s | 37.1–50.8 s |
| details available | with the mark | ~19 s later, in the background |

**The 3–4 s target was not met, and cannot be met on this hardware.** The floor
is the score call itself: 5.5 s of measured inference before the decision can
even be made, with the model and provider unchanged. Reporting the number rather
than the target.

**Where the remaining 41 s actually goes** (`live_bottleneck.py` + `live_turn_ab.py`):

| Component | Time | Reducible? |
|---|---|---|
| score call, alone | 5.5 s | no — this is the model's inference floor |
| **in-flight prefetch generation** | **~15–25 s** | **no — see below** |
| follow-up generation (weak answer only) | 15–21 s | no, the question has to exist |
| escalation regeneration (strong answer only) | 12–16 s | no, escalation discards the queue by design |

The dominant cost is not the split but a prefetch generation that is **already
running** when the candidate submits. `pause_prefetch()` is checked only *between*
calls, so it cannot recall a call in progress, and the score call queues behind
it. Two probes pin this down:

* pausing the worker 2 s before the score call still cost 25.7–36.6 s, versus
  5.5 s with nothing running — so it is the in-flight request, not the worker;
* abandoning the HTTP socket to release it early did **not** work: a 600-token
  generation in flight ran its full 142.9 s and the score call queued 156.2 s
  behind it (`live_cancel_probe.py`). Ollama keeps generating after the client
  disconnects, so an in-flight call can only be waited out.

`submit_answer()` therefore pauses the prefetch the moment the answer is in hand
rather than when the assessment starts, which gives an in-flight generation the
longest possible window to drain before the mark is requested. Pausing later
measurably wastes that window.

**The details call is held, not dropped, when it would compete.** If the next
question is not already ready to serve, the commentary waits for
`next_question()` to return and is released afterwards. The predicate is
`prefetch_ready()`, not `queue_depth() > 0`, because escalation discards the
queue — a non-zero depth says nothing about whether the next question is ready.
Running both at once was measured at 26.9 s for a question that otherwise took
0.0 s.

**Race protections.** One detail worker at a time (`_details_running`, released
in the worker's `finally`); the worker mutates the `AnswerEvaluation` object it
captured at start, and a later submission replaces `last_evaluation` with a new
object, so a slow details call can never overwrite a newer mark; a held call is
stored in `_deferred_details` and released exactly once; details never touch
`ok` or `technical_score`, which are already the source of truth for the
decision; RAG grounding is fetched once and stashed on the result so the
background call does not query it a second time; and the worker is a daemon
thread, so it can never hold up interpreter shutdown or the next turn.


---

## 6. Validation

`validate_phase7.py` — **248/248 PASS**, fully offline (the provider is stubbed;
the RAG checks run against the real local indexes).

| Part | Covers |
|---|---|
| A–E | the heuristic: no model call, bands, the two regressions, skill matching, determinism, bounds, unicode, a 200k-character answer |
| F | the LLM evaluator: parsing, clamping, rounding, markdown-fenced and prose-wrapped JSON, seven malformed-reply shapes, unreachable model, empty answer, the prompt's correctness-only wording |
| F2 | the schema-per-output-shape bug (§4.1): the two schemas differ, the assessment schema actually reaches the provider, the question schema is *not* what was sent, the follow-up is schema-pinned, length-capped, duplicate-gated, and keeps the parent question out of its prompt |
| G | the state machine: every mark 0/1/20/39 → follow-up, 40/41/55/69 → advance, 70/85/100 → escalate, the 39→40 boundary being exclusive, clamping, unassessed handling |
| H | the score arithmetic: 0/1, 110/2, **290/5 = 58.0**, the denominator being questions asked, follow-ups counting in both halves, no division by zero |
| I | end-to-end through `InterviewManager` with the repositories stubbed: weak → follow-up enqueued with its parent question, strong → same skill escalated, adequate → nothing disturbed, failed assessment → no fabricated mark, a throwing follow-up → interview survives, and a 5-question interview giving the exact expected mean |
| I2 | **the §5.2 split**: the mark is complete and the decision made without the commentary, the details call runs in the background afterwards, it is *held* (not dropped) while the next question still needs generating and released exactly once when the question is served |
| J | the wiring: the plan override is consumed once, the assessment runs off the GUI thread, the dead import has not regressed |
| K | cost: heuristic 137 µs, state machine free |
| L | **RAG grounding**: the threshold sits inside the measured gap (1.07 < 1.25 < 1.57), six skill aliases resolve to real indexes, **seven questions route to the right index from their own text**, an unrecognisable topic infers nothing, inference does not override a supplied skill, a cold embedding model falls back in <500 ms, a thrown retrieval degrades instead of raising, grounding can be disabled, the persisted note distinguishes `rag` from `model-knowledge`, and against the real indexes a covered question grounds (3 chunks from `postgresql`, d=0.73) while an off-topic one falls back (d=1.46) — 8–12 ms warm |

**Live grounding run** (`live_rag_assess.py`, `qwen3:4b`):

| Answer | Grounded | Mark | Total |
|---|---|---|---|
| correct B-tree vs hash | yes (d=0.59) | **85/100** strong | 17.7 s |
| wrong B-tree vs hash | yes (d=0.59) | **25/100** weak → follow-up | 15.3 s |
| "capital of France" | **no** (d=1.56) | 100/100 from model knowledge | 13.6 s |

`LIVE_RAG=PASS`. A 60-point separation on the same question, with the wrong
answer routed to a follow-up, and the fallback proving it still produces a real
mark when the corpus is silent.

**Latency A/B** (`live_rag_ab.py`, same warm process, alternating arms):
grounded **23.8 s** median vs model-only **19.5 s**. The median is inflated by the
first call paying a cold prefix; the steady-state pair is **18.0 s grounded vs
17.4 s model-only, +0.6 s** for ~263 added tokens. Retrieval itself is 8–17 ms.

**Live interview run** (`live_phase7.py`): with RAG warm, the mark was grounded on
3 chunks in 169 ms and the interview flow was unchanged —
`asked=1 sum=25.0 overall=25.0`, `LIVE_PHASE7=PASS`. With RAG **not** warm the
same run fell back instantly (0 ms retrieval) instead of stalling, which is the
intended cold-start behaviour.

**Per-turn timing + prefetch-pause A/B** (`live_turn_timing.py`, `live_pause_ab.py`,
`qwen3:4b`, warm): assessment alone ~17 s; with the prefetch worker generating
alongside it, 41 s. Pausing the prefetch for the assessment saved **−1.3 s
median, −10.7 s on the worst case** (`AB_PAUSE=PASS`). Next question served from
the queue: **0.0–5.7 s** (§5.1).

**Regression:** `validate_phase6.py` 261/261, `validate_provider.py` 70/70,
`compileall` clean, `main.py --selftest` → `SELFTEST_OK`.

> **Harness caveat, pre-existing:** `validate_phase6.py` asserts hard wall-clock
> budgets (`prefetch launch < 0.2 s`, `queued question served < 0.2 s`, `< 0.3 s`)
> that assume an idle machine. Run immediately after `compileall` has saturated
> the CPU and disk, 5 of these can fail; the suite then passes on a re-run. This
> was observed once and did not reproduce in four subsequent runs. It is a test
> fragility, not a product regression.

