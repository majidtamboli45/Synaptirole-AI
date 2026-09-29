# Phase 6 â€” Adaptive Interview Question Generation

Status: implemented and verified against the local model.
Last verified: 2026-09-28, `qwen3:4b` via local Ollama (CPU).
Offline suite: **261/261 PASS**. Provider suite: **70/70 PASS**. Live queue runs: **PASS**.

---

## 1. Scope

Phase 6 replaces the fixed question list with an adaptive, **time-based**
interview loop. Questions are generated one at a time by a local LLM, tailored
to the candidate's resume, the job description, and the skills already covered.

Everything runs locally. There is no cloud provider, no API key, and no network
call outside the machine.

## 2. Output contract

The model may return exactly one field:

```json
{"question": "..."}
```

Enforcement is layered:

- Ollama is called with a JSON **schema** (`provider.question_schema`), so
  decoding is grammar-constrained rather than merely requested.
- `question_generator.extract_question()` re-validates the text and salvages a
  usable question out of an otherwise broken response when possible.
- The key set is asserted in tests: `qg.QUESTION_CONTRACT_FIELDS == ("question",)`.

`skill`, `difficulty`, `category`, and `role` are used internally to steer the
interview but are **never** returned to the model-facing contract and never shown
as output.

### 2.1 Provider abstraction

`project.md` asks for "LLM provider abstraction (OpenAI / Llama 3 / Mistral)".
`app/llm/provider.py` is that abstraction. Everything above it — the generator,
the queue, the UI — talks to an `LLMProvider` and never names a vendor.

| Backend | Class | Serves | Enforces schema |
| --- | --- | --- | --- |
| `ollama` | `ollama_client` (default) | local models | **yes**, grammar |
| `openai` | `OpenAICompatibleProvider` | OpenAI | no |
| `mistral` | `OpenAICompatibleProvider` | Mistral | no |
| `llama` | `OpenAICompatibleProvider` | Meta llama-api, and via `CP_LLAMA_BASE_URL` any Together / Groq / Fireworks / vLLM endpoint | no |

`mistral` and `llama` are presets, not separate classes. They differ only in
base URL, default model and API-key variable, because all four providers speak
the same `POST {base}/chat/completions` body. The backend uses `urllib` from the
standard library, so `requirements.txt` is unchanged and no SDK is required.

The protocol is `chat`, `chat_stream`, `is_running`, `installed_models`,
`resolve_model`, `model_status`, `warmup`, plus `name` and `enforces_schema`.
`num_ctx`, `keep_alive` and `repeat_penalty` are accepted and ignored on cloud
providers, so the call site above the abstraction is identical for every backend.

**The part that is not a formality.** Ollama compiles `format: <schema>` into a
decoding *grammar*, so the decoder is physically unable to emit a second field,
and `minLength` stops it from satisfying the grammar with `{"question": ""}`.
OpenAI and Mistral validate *after* generation; Llama 3 / Groq / Together often
accept only `{"type": "json_object"}`, which is not a grammar at all.

So `enforces_schema` is part of the contract, and `question_prompt` uses it to
decide whether the output contract still has to be stated in prose. On Ollama it
does not, and the 374 characters of self-check checklist deleted in §7.1 stay
deleted. On a cloud provider it does, and 224 characters are appended to the
user message. Getting this backwards would either re-add dead prompt text to
every local call, or ship a cloud provider that quietly emits
`{"question": "...", "difficulty": "senior"}`.

Errors are provider-neutral (`LLMUnavailableError`, `LLMModelNotFoundError`,
`LLMResponseError`) and the status mapping is chosen so the existing retry
logic makes the right choice: 401/403 and 404 are no-retry, 429 and 5xx are
retryable. `ollama_client.OllamaResponseError` and friends are the *same class
objects*, not subclasses, so every existing `except` clause still catches.

**Default is unchanged.** With no configuration, `CP_LLM_PROVIDER` is `ollama`,
the prompt is byte-identical (verified: 1,499 prompt tokens and 3,772 user
characters, exactly as before this change), and no data leaves the machine. The
local backend still refuses non-local hosts unless `CP_OLLAMA_ALLOW_REMOTE=1`;
choosing a cloud provider is an explicit, configured act, never a silent
redirect.


## 3. Interview shape

The interview is driven by a clock, not a question count.

| Setting | Value |
| --- | --- |
| Default duration | 20 minutes |
| Allowed duration | 5â€“120 minutes |
| Questions | unbounded (`total_questions = 0` while running) |
| New question suppressed | when â‰¤ 45 s remain (`INTERVIEW_MIN_REMAINING_SECONDS`) |
| Behavioral turn | every 5th turn (`QUESTION_BEHAVIORAL_EVERY = 5`) |
| Extra time | `add_time()` from the UI (+5 min button) |

The final stored question count is the number actually asked, not a target.

## 4. Adaptive planning

`question_prompt.next_turn_plan(context, turn, asked_focus)` is an incremental
planner â€” it takes the turn number and the focus history and returns the next
`TurnPlan`. It decides:

- focus skill, rotating through the JD's GAP â†’ PARTIAL â†’ MATCHED skills
- question category (technical vs behavioral)
- difficulty (`entry` / `mid` / `senior`) derived from the candidate's
  experience, the JD's own requirements, and the skill's coverage status

Because the plan is computed per turn from live state, the interview adapts as it
goes rather than following a fixed sequence.

### 4.1 The focus plan was always empty (fixed)

`focus_candidates()` builds the plan from three lists — `gap_skills`,
`partial_skills` and `matched_skills` — read out of the Phase 4/5 skill-matching
payload. **All three were always empty, so every planned turn had
`focus_skill=""`**, and with no focus skill the focus gate in §6 was inert.

The cause was a key mismatch. `compute_weighted_skill_gap()` classifies each
skill and returns that classification inside `priority_rankings`:

```json
{"skill": "kafka", "status": "gap", "priority": "HIGH", "similarity": 0.2475}
```

but it never returned top-level `matched_skills` / `partial_skills` /
`gap_skills` — which is exactly what `app_controller` read and what
`focus_candidates()` consumes. The lists came back `[]`, the plan was empty, and
the whole adaptive-planning section above was doing nothing.

Fixed in three places, so no single omission can silently reintroduce it:

1. `compute_weighted_skill_gap()` now returns the three lists (purely additive).
2. `app_controller` rebuilds them from `priority_rankings` if they are still
   missing, so a differently-shaped analysis payload cannot break the plan.
3. `focus_candidates()` falls back to the JD's own required/preferred skills when
   there is no matching data at all.

Turn 1 now targets the candidate's gap skill rather than nothing:

| Turn | focus_skill | status | difficulty |
|---|---|---|---|
| 1 | `kafka` | gap | mid |
| 2 | `python` | matched | senior |
| 3 | `kafka` | gap | mid |
| 4 | `docker` | matched | mid |

**A consequence worth knowing:** while the focus skill was empty the focus gate
never ran. Fixing the plan *activated* it, so question generation can now spend
an extra model call rejecting a question that drifted off-skill. Measured at
16–25 s per question where the gate fires once, against ~14 s when it does not.
The retries are therefore **capped**: the soft gates (focus, opener, behavioural
category) accept the near-miss once `attempt >= CP_QUESTION_SOFT_RETRY_LIMIT`
(default `2` = exactly one retry, far short of the 45 s worst case). The hard
budget (`QUESTION_MAX_RETRIES`, 3) still guards duplicate and contract failures.
`validate_phase6.py` §6b encodes the new near-miss contract; see Phase 7 §5.1 for
the per-turn timings.

## 5. Few-shot selection

`data/prompts/few_shot_examples.json` holds 99 examples across 7 allowed roles.
Sending all of them would be slow and would leak unrelated material, so
`select_few_shot()` picks at most 3 (â‰¤ 2,200 chars) by scoring role match, skill
family, target status, difficulty, and JD overlap. Examples already asked are
excluded.

**Category-aware selection.** The stored examples predate the
question-category concept, so `classify_question_category()` derives a category
from phrasing. A behavioral turn is shown behavioral examples only. This matters:
before this, behavioral turns were illustrated with technical "What is X?"
examples, and the model answered them with near-identical technical comparison
questions on every behavioral turn.

## 6. Quality gates

Gates run after a structurally valid response, before it is accepted. Each
rejection is fed back as a corrective instruction and retried
(`QUESTION_MAX_RETRIES = 3`).

| Gate | Rule | Cost profile |
| --- | --- | --- |
| Focus â€” GAP | skill must be genuinely present | strict |
| Focus â€” PARTIAL/MATCHED | skill or a related token | lenient |
| Focus â€” behavioral | exempt | a story must not name the tool |
| Category â€” behavioral turn | question must classify as behavioral | strict, 1 retry observed |
| Duplicate | exact, token Jaccard â‰¥ 0.75, topic overlap â‰¥ 0.6 | strict |
| Opener | frame reused within the last 6 questions | technical only |

### Category gate: behavioral turns are enforced

`next_turn_plan` schedules a behavioral turn every 5th turn, but planning a
category is not the same as getting it. Behavioral turns are exempt from the
focus gate, so a technical knowledge question used to pass a behavioral turn
unchallenged and the 80/20 technical mix silently drifted towards 100%
technical in longer interviews.

`_soft_problem` now checks the category first: when `turn.category ==
"behavioral"` and `classify_question_category(question) != "behavioral"`, the
technical question is rejected with an instruction to rewrite it as a past-tense
story ("Tell me about a time when you...", "Describe a situation where...").

The exemption and the gate are deliberately complementary. A story question must
*not* name the tool, so the focus gate would reject every good behavioral answer;
but it must *be* a story, which is what the category gate now checks. Both
directions are covered by offline tests.

Measured cost: 1 extra generation in one live run, 0 in the next. The model
already leaned that way when shown behavioral few-shot examples, so the gate
rarely has to intervene.

### Focus retry names the exact token

A soft-gate rejection is only useful if it tells the model what to change. A 4B
model answers *about* a skill without writing its name, so the focus rejection
now names the literal string to include:

> the question was unrelated to the focus skill "Python" (matched). Rewrite it so
> the question covers Python, and include the exact word "Python" in the
> question text.

Same retry count, better instruction. Measured effect was small (focus-gate
rejections 4 â†’ 3 across two 10-turn runs) â€” see the note in section 10 on
where the real cost is.

Retries escalate temperature by 0.1 per attempt. When every attempt is exhausted
the generator relaxes rather than failing:

1. best near-miss candidate, if any
2. otherwise the last candidate, even if it repeated an earlier question

Step 2 is deliberate. `qwen3:4b` on CPU falls into repetition loops, and raising
`QuestionGenerationError` there showed an error dialog and ended the interview.
A single repeated question is a much better failure mode than a dead interview.
It is logged at WARNING.

### Positive steering

The prompt offers a menu of **unused** openings rather than listing banned ones.
Listing "do not begin with these" made the model copy the very phrases it was
told to avoid; switching to a positive menu moved technical-opener diversity from
4 distinct-of-10 to 9-of-11.

**Near-duplicate frames are collapsed.** `OPENING_FRAMES` holds 64 entries, many
of which are re-spellings of each other ("what is the difference between",
"what is the difference", "what is"). Treating them as distinct made the retry
suggestion useless â€” the model was told to stop opening with one phrasing and
handed a synonym for it, so the retry was rejected identically and cost another
10â€“20 s. `frame_conflicts()` / `unused_opening_frames()` now treat two frames as
the same when one is a prefix of the other with at least two words, so the
suggestions are genuinely different openings.

**The menu is also internally consistent.** Candidates were checked against
already-used frames but not against each other, so the menu could offer "what is
the difference between" *and* "what is the difference" as two of its three
suggestions. Each candidate is now rejected if it conflicts with an
already-selected one. Measured: opener-gate rejections 6 â†’ 2 across two
identical 10-turn runs.

## 7. Latency

A local 4B model on CPU needs 20â€“60 s per question, so latency is a product
concern, not just a metric. Three things address it.

### 7.1 A shorter system prompt

Prefill dominates: on a 4B model the prompt is read far more slowly than the
~24 tokens of a question are produced. Measured back-to-back on the same
request, same machine:

| System prompt | Chars | Prompt tokens | Prefill | Total |
| --- | --- | --- | --- | --- |
| Previous | 7,646 | 2,501 | 48.6 s | 55.1 s |
| Phase 6 baseline | 3,658 | 1,605 | 45.0 s | 50.1 s |
| **Current** | **3,283** | **1,499** | **30.7 s** | **33.8 s** |

The redundant parts were the output-contract prose: the Ollama **schema**
(`ollama_client.question_schema`, 158 chars) already makes a malformed response
impossible â€” `additionalProperties: false` means the decoder *cannot* emit a
`difficulty` field â€” so instructing the model at length not to emit one buys
nothing. Selection logic, GAP/PARTIAL/MATCHED targeting, difficulty adaptation,
the 80/20 mix, the banned-question list, duplicate prevention and the quality
bar were all kept.

A second pass removed 374 more characters: the trailing "Before responding,
silently verify..." checklist (7 items, all enforced by the schema and by the
gates in §6) and a twice-repeated "never output difficulty" line. The
`A strong answer covers:` line was also dropped from every few-shot example
(`render_few_shot`). Those ideal answer key points were two thirds of the
block, and this model is never asked to write an answer â€” it emits a question
â€” so they only cost prefill. `app/llm/answer_evaluator.py` reads its own
inputs and never touched them.

### 7.1a Where the time actually goes

Measured on the real pipeline (`prefill_now.py`, weights warm, prompt cache
cold), 5 consecutive turns:

| Turn | Prompt tokens | Prefill | Decode | Wall |
| --- | --- | --- | --- | --- |
| 1 | 1,499 | 30.7 s | 3.0 s | 38.0 s |
| 2 | 1,585 | 9.9 s | 4.5 s | 18.6 s |
| 3 | 1,639 | 10.8 s | 5.3 s | 20.3 s |
| 4 | 1,692 | 11.6 s | 5.0 s | 20.7 s |
| 5 (2 calls) | 1,748 | 12.4 s | 10.4 s | 31.2 s |

Three separate costs, only one of which is a prompt problem:

1. **Cold first question, ~31 s.** The whole request is prefilled. Cut by
   prompt size (§7.1). This is now the single largest item in the request path.
2. **Recurring prefill, ~10â€“12 s.** The stable prefix is cached, so only the
   *variable suffix* is re-read â€” the asked-question list, the unused-opener
   menu, the few-shot block and the "THIS TURN" block. It was 14.8â€“16.4 s
   before §7.1 and §7.1a; the two prompt trims cut it about a third. It still
   grows with the interview because the asked list does.
3. **Decode, ~3â€“5 s for 30â€“47 tokens** (~10 tok/s), plus ~10 s per retry.
   Retries are the volatile part: the same 5 turns took 7 calls before the
   trims and 5 after.

### 7.1b KV cache behaviour

The stable prefix is already first (`load_system_prompt()` then
`context.prompt_sections()`), so nothing needs reordering. Measured on a
1,065-token synthetic prompt:

| Case | Prefill |
| --- | --- |
| First call (cold) | 28.0 s |
| Byte-identical repeat | 0.23 s |
| Same prefix, changed tail | 1.32â€“1.42 s |
| Repeat with `temperature: 0.8` | 0.24 s |

So the cache works and temperature escalation does not break it, but it is
strictly a **byte-prefix** cache: a difference anywhere in the stable prefix
caches nothing. The only variable-free prefix ever warmed is the literal
`"hi"` in `ollama_client.warmup()`; the real interview prefix is cold every
process start, which is why the first question is the slowest one.

### 7.1c Warming the real prefix, and why the timing is the whole trick

`ollama_client.warm_prompt_prefix()` sends the *exact* turn-1 messages with
`num_predict: 1`. That prefills the whole prefix and decodes a single discarded
token, so any later request beginning with the same bytes skips the prefill.

Two details are not obvious:

- `num_predict: 0` is **not** "generate nothing" in Ollama; it means
  *unlimited*, and the request hangs. `1` is the correct value.
- This **replaces** `warmup("hi")` rather than supplementing it. Ollama's cache
  is a single slot, so sending `"hi"` afterwards would evict the prefix that the
  prefill just paid ~25 s to fill. The old `"hi"` warm-up was removed from the
  interview start path for this reason.

`OpenAICompatibleProvider.warm_prompt_prefix()` is a deliberate no-op: a hosted
endpoint is stateless per request, so priming saves nothing and sending the
prompt twice would double the cost.

Measured on a cold local process, 1,476 prompt tokens:

| | prefill | time to first question |
| --- | --- | --- |
| Cold start, no warm-up | 42.9 s | 57.8 s |
| Warm-up immediately before the question | 0.24 s | 61.5 s |

**The second row is a wash** — prefill fell 99.4% and the interview got 3.7 s
*slower*, because the prefill was only moved a few seconds earlier. The honest
conclusion is that the prefill is not removable; it is paid exactly once either
way.

The fix only works because of *when* it runs. `prepareInterviewModel()` is bound
to the interview **setup** screen becoming visible (`Interview.qml`,
`onVisibleChanged`), so the prefill overlaps the time the candidate spends
reviewing their resume/JD and choosing a duration. The `startInterview` path
still calls `warm_question_prefix` as a backstop for the case where the candidate
presses Start within seconds of arriving, which returns in ~2 s because the
cache is already primed.

| Candidate's dwell time on the setup screen | first question appears after |
| --- | --- |
| under ~60 s | no better than before |
| over ~60 s | ~11 s instead of ~58 s |

The warm-up is guarded (`_prefix_warmed_at`, 120 s re-warm interval, well inside
`OLLAMA_KEEP_ALIVE`) and runs on a daemon thread, so the GUI never blocks. It is
also a no-op for cloud providers, so it costs nothing there.

Set `CP_QUESTION_WARM_PREFIX=0` to disable it.


### 7.2 Streaming

`chat_stream()` yields text as it decodes and the UI paints the question
progressively. `_partial_question_text()` extracts the `question` field from
partial JSON and returns nothing until the key is complete, so raw JSON is
never rendered.

Streaming now only applies to the **first** question. Once the queue has a
question ready there is nothing left to stream â€” it is already complete â€” so
later questions appear instantly instead of painting in.

### 7.3 Rolling pre-generation queue

While question *N* is on screen, questions *N+1..N+3* are generated in the
background (`QUESTION_PREFETCH_DEPTH = 3`). Serving a pre-generated question
costs no model call at all.

Two properties keep this a quality win rather than a regression:

- **Projected planning state.** Queue entry *i* is planned against
  `asked + everything already queued`, and its `TurnPlan` comes from the
  projected focus history (`_projected_state`). Without this, *N+1..N+3* would
  all be planned against the same history and would repeat each other and lose
  the skill rotation.
- **Time-aware depth.** `_target_depth()` caps the queue by the remaining
  interview time (`INTERVIEW_SECONDS_PER_QUESTION` per question) and by the
  question cap in legacy fixed-count mode, so a long interview never burns
  minutes of CPU on questions the candidate cannot reach.

A single worker fills the queue, deliberately: the local model serves one
request at a time, so parallel workers would not generate faster, they would
only queue behind each other and waste the ordering guarantees. The worker
snapshots its planning inputs at launch, so a later mutation cannot corrupt an
in-flight request.

Robustness details that exist because they were found by testing:

| Guard | Why it exists |
| --- | --- |
| Duplicate check before an item is queued | `generate_question` can return a near-miss repeat when its own retries run out; a repeat must never enter the queue |
| One generation per slot, never a slot-level retry | `generate_question` may already have spent 3 model calls. Retrying the *slot* on top of that multiplied a looping model to **9 calls and ~99 s for a single question** (measured). A repeat is dropped and the loop generates another slot instead |
| Circuit breaker on consecutive slot failures | dropping a repeat without a breaker turns a permanently-repeating model into a hot spin: 720 wasted calls in a 120 s offline test. After `QUESTION_PREFETCH_MAX_FAILURES` consecutive failures the worker stops and the interview falls back to generating on demand, which is correct anyway — pre-generated questions are worthless if the model only repeats |
| A single success resets the breaker | a temporary bad stretch is recoverable without restarting the interview |
| Bounded discards in `_take_queued` | the worker refills every slot it empties, so a model that keeps repeating would otherwise spin forever instead of falling back |
| `prefetch_next()` clears the stop flag and the failure count | otherwise a queue that tripped the breaker could never restart |
| Transport failures give up after `QUESTION_PREFETCH_MAX_FAILURES` | stops a dead Ollama spinning a thread forever, and surfaces the error on the next question |
| `RLock` for the queue | the legacy `_prefetch` view is read under `_prefetch_lock`, so the lock must be reentrant |

### 7.4 Follow-up priority

`enqueue_followup(question, parent_question)` inserts a follow-up at the **front**
of the queue. Questions already generated are **not** discarded â€” they stay
queued and are asked after the follow-up. This is what lets an interviewer drill
into the candidate's answer to question *N* without discarding the questions
already prepared for *N+1..N+3*.

A follow-up does not consume a slot in the skill rotation: it inherits the focus
of the question it follows, since it covers the same skill.

Phase 7 owns *deciding* when a follow-up is warranted. Phase 6 owns the queue
mechanics that let it be asked next.


## 8. UI wiring

- `Interview.qml` â€” duration picker (10/20/30/45 min) â†’ `App.startInterview(minutes)`
- `ActualInterview.qml` â€” countdown, time-based progress bar, streaming
  question card, answer box, submit, +5 min, end
- `AppController` â€” `startInterview`, `submitInterviewAnswer`, `endInterview`,
  `addInterviewMinutes`; state exposed through `interviewStateChanged` /
  `interviewFinished`. All generation happens on worker threads; the QML thread
  never blocks.

The controller flow is unchanged by the queue: `_request_next_question` still
asks for the next question on a worker thread, and `manager.prefetch_next()` is
still called after a question reaches the UI. What changed is that the call nowtops up a queue instead of kicking off a single generation, so questions 2 and 3
are usually already waiting when they are asked.

The countdown `QTimer` is created on the GUI thread. Creating it inside the
worker left it undriven by the Qt event loop, so the clock and the automatic
end-of-time never fired.

### 8.1 Telling the candidate their answer is being evaluated

Submitting an answer used to leave the screen looking frozen: the question was
already gone, the next one had not arrived, and the only feedback was an
animated three-dot row. Worse, the status line that did exist rendered at
`font.pixelSize: 9` — effectively invisible at 1080p.

The candidate is now told what is happening, in the order it happens:

| Stage | Message |
|---|---|
| answer submitted | `Answer received. Please wait - we are evaluating your answer...` |
| mark landed, answer was weak | `Evaluation complete. Writing a follow-up question on the same topic...` |
| mark landed, moving on | `Evaluation complete. Preparing your next question...` |
| clock expired | `Evaluation complete. Wrapping up your interview...` |

Three supporting changes:

- The status text is now `font.pixelSize: 12`, and is also rendered in the main
  question panel while no question is showing — which is exactly the gap the
  candidate is looking at when they press submit.
- `_request_next_question()` takes an optional `status`, because it used to
  overwrite whatever the assessment had just said with a generic "generating".
  The follow-up case is now announced instead of being a surprise.
- The input stays disabled for the whole window (`enabled: !root.busy`), so a
  second submit cannot interleave with an in-flight assessment.

The RAG embedding-model warm-up is delayed by
`CP_RAG_WARMUP_DELAY_SECONDS` (8 s) at startup: loading it is CPU-heavy and would
otherwise compete with the first question's prefix warm, the one moment where
latency is visible within seconds of launch. Nothing needs RAG until an answer is
submitted, so the wait costs no readiness.

## 9. Verification

### Offline — 261/261 PASS

`C:\Users\majid\AppData\Local\Temp\opencode\validate_phase6.py`
(stubbed model, temp database; no network)

Covers the output contract and repair path, planner sequencing and behavioral
cadence, few-shot selection and category awareness, all quality gates, opener
window and behavioral exemption, near-duplicate frame collapsing, prompt content
and its prefill budget, time budget and `InterviewTimeUp`, queue depth and
time-capping, projected planning state, instant serving from the queue, follow-up
priority and retention of prepared questions, dead-model give-up, manager
persistence, and controller slots/properties/signals.

New in this revision (PART 6e and the streaming section):

- the focus plan is no longer empty: `compute_weighted_skill_gap` returns
  `matched_skills` / `gap_skills`, the status buckets agree with
  `priority_rankings`, every planned turn has a real focus skill, more than one
  skill is covered, and turn 1 targets the candidate's gap skill (§4.1)
- a focus skill still exists when there is no matching data at all
- the controller can rebuild the buckets from `priority_rankings`
- the candidate is told to wait while the answer is evaluated, is told again
  once evaluation is done, and is told when a follow-up is coming (§8.1)
- the wait message renders at a legible size and appears in the main question
  panel
- the queue fills to the configured depth while a question is answered
- a queued question is served in < 0.3 s with no model call
- queued questions are distinct and are planned against the projected history
- a follow-up is asked next, and the questions prepared before it are still
  served afterwards
- a follow-up does not consume a skill-rotation slot
- a dead model stops the worker after bounded retries and raises rather than
  stalling
- a repeating model trips the circuit breaker, and its cost is bounded
  ((1 + `QUESTION_PREFETCH_MAX_FAILURES`) Ã— `QUESTION_MAX_RETRIES` calls) rather
  than spinning
- a technical question on a behavioral turn is rejected and rewritten as a
  story, while a story question stays exempt from the focus gate
- the focus retry names the exact token the question must contain
- the opener suggestion menu contains no near-duplicates of each other
- the first question streams, and a pre-generated question is shown instantly
  with nothing left to stream
- the few-shot block carries no answer key points, and the system prompt carries
  no grammar-enforced self-check checklist
- the rendered prompt stays inside the char budget after both trims
- a recurring turn's variable suffix is re-prefilled in ~10 s rather than ~15 s

### Provider suite â€” 70/70 PASS

`C:\Users\majid\AppData\Local\Temp\opencode\validate_provider.py`

Runs a local mock server that speaks the real `chat/completions` wire protocol
(SSE for streaming), so the OpenAI-compatible backend is verified for OpenAI,
Mistral and Llama 3 **without an API key or a network call**:

- all four providers are registered and the default is still `ollama`
- both backends satisfy the `LLMProvider` protocol, method by method
- `enforces_schema` is `True` for Ollama and `False` for the cloud backend
- the output contract appears in the prompt **only** for the provider that
  cannot enforce it, and costs 224 characters there
- `chat` posts to `/v1/chat/completions` with a bearer token, maps
  `num_predict` to `max_tokens`, asks for JSON, and leaks no Ollama-only knob
- `chat_stream` reassembles the same text and fires `on_delta` per SSE chunk
- 401/403 â†’ `LLMUnavailableError`, 404 â†’ `LLMModelNotFoundError`,
  429/5xx â†’ `LLMResponseError`, i.e. the same no-retry/retry split the
  generator already relies on
- the vendor-prefixed aliases are the same class objects, so old `except`
  clauses still catch
- a missing API key raises a clear error and **never** returns a fabricated
  answer, which is the bug this replaced in `llm_manager`
- `use_provider` switches the backend in-process; `reset_cache` restores the
  configured default

Prefix warm-up (PART J), which guards the easy ways to get this silently
useless:

- the cloud warm-up reports success **without sending a request**
- `warmup()` still sends a literal `"hi"`, and the prefix warm-up sends the real
  messages, so the two are provably different prompts
- the interview start path contains no `warmup()` call, so it cannot evict the
  cache the prefill just filled
- the prefix warm-up decodes one token and raises its own timeout well past a
  cold prefill
- a failed warm-up cannot raise into the interview
- the setup screen triggers the warm-up before Start is pressed, and it is
  guarded against re-running on every page visit

### Live â€” PASS

`C:\Users\majid\AppData\Local\Temp\opencode\live_queue.py`
(real `qwen3:4b`, Data Engineer JD, 45 s simulated answer time)

| Metric | 6-turn run | 10-turn run |
| --- | --- | --- |
| First question (generated on demand) | 20.9 s | 19.7 s |
| Later questions | 0.00 s â€“ 0.57 s | 0.00 s â€“ 60.9 s |
| Served without a model call | 5 of 5 | 4 of 9 |
| Full duplicate questions shown to the candidate | 0 | 0 |
| Behavioral turns | 4 (as a follow-up) | 5 |
| Model warmup | 4.5 s | 4.5 s |

Two 10-turn runs were used to compare the gate changes, since per-question
generation on CPU varies by 2â€“3Ã— with load and a single run proves nothing.
Aggregate generation cost per run, and where it went:

| | run A (focus hint + category gate) | run B (+ circuit breaker, + menu fix) |
| --- | --- | --- |
| Generations | 9 | 8 |
| Total generation time | 303 s | 290 s |
| Mean / max per generation | 33.7 s / 42.0 s | 36.2 s / 67.3 s |
| Duplicate rejections | 22 | **28** |
| Opener-gate rejections | 6 | **2** |
| Focus-gate rejections | 4 | 3 |
| Category-gate rejections | 1 | 0 |
| Near-miss fallbacks | 5 | 3 |
| Queue slots dropped as repeats | 0 | 6 |
| Worst single question served | 99.1 s | 60.9 s |

What the comparison actually shows:

- The opener menu fix is a clear win: 6 â†’ 2 rejections, and near-miss
  fallbacks 5 â†’ 3.
- The category gate costs almost nothing on this model (1 rejection, then 0),
  because the behavioral few-shot examples already bias the model that way.
- The circuit breaker did its job: run A's worst question was 99.1 s because the
  queue retried a repeat *slot* three times on top of `generate_question`'s own
  three attempts. Run B cannot do that.
- **The dominant cost is repetition, not the focus gate.** 28 of run B's 290 s
  went into duplicate rejections â€” roughly 10 s each. The focus gate is a small
  slice (3 rejections, ~30 s, ~10%).

Three later runs, after the sub-aspect rotation, the priority-ranking
compression and the §7.1 prompt trims:

| | run C (+ sub-aspect, + P5) | run D (+ prompt trims) |
| --- | --- | --- |
| Later questions served from queue | 9 of 9 | 5 of 5 |
| Served by generating | 0 | 1 (the first) |
| Duplicate rejections | 5 | 0 |
| Full duplicates shown | 0 | 0 |
| Distinct openers | â€” | 5 of 5 |
| Queue depth at end | 0 | 0 |

Run D's first question was served in **21.2 s**, against 45.0 s of prefill
measured for the same prompt before the trims. The aspect-rotation line did not
fire in any of these runs, so the improvement should be attributed to the
prompt trims and the priority-ranking compression, **not** to sub-aspect
rotation, which is unproven at this sample size and only fires when a skill has
both covered and open facets.

On the duplicate-rejection trend (28 â†’ 5 â†’ 0): the run-to-run spread on this
machine is 2â€“3Ã—, so treat it as suggestive, not established. Run C in particular
generated *more* slots (11) than run B (8) and still took longer in total, which
is the clearest evidence that total generation time is load-bound rather than
prompt-bound. The reliable signal is per-call prefill, measured directly in
§7.1a.

A separate 6-turn run with **instant** answers (0 s per answer) served only 1 of
5 from the queue, which is the expected result: a candidate who answers in no
time cannot outrun a 20â€“50 s generation. The queue pays off from roughly the
second answer onwards, once generation and answering overlap.

Earlier full 12-turn live run (previous prompt, single-slot prefetch): 12
questions, behavioral turns 5 and 10, 0 duplicates, time-to-first-text
min 16.5 s / median 22.9 s / max 25.1 s.

## 10. Known limitations

1. **Generation is still 20â€“70 s per question, dominated by repetition.** Per the
   measurements in section 9, duplicate rejections are the single largest cost
   (~10 s each), and the focus gate accounts for only ~10% of generation time.
   The focus gate was therefore **not** loosened: doing so would trade real JD
   coverage for a ~10% gain that repetition is eating anyway. The next lever
   worth pulling is the duplicate path, not the focus gate â€” see below.
2. **The first question of an interview is always slow** â€” nothing can be
   pre-generated before it. Only the first question streams; later ones are
   instant.
3. **Queue depth 3 is a target, not a guarantee.** It is reached only when
   answering time exceeds generation time. In a fast-paced interview the queue
   hovers at 1â€“2.
4. **Opening repetition.** The 4B model still reuses an opening roughly once per
   three questions. The gate retries, near-synonyms, and a menu that contradicted
   itself are now fixed (6 â†’ 2 rejections); the residue is accepted.
5. **Repetition, not focus, is the remaining latency problem.** `qwen3:4b` on CPU
   re-asks near-identical questions, and each duplicate rejection costs a full
   ~10 s generation. The duplicate rejection message is currently generic
   ("Duplicate question rejected"), giving the model no concrete alternative the
   way the focus message now names an exact token. Extending the same
   token-naming technique to the duplicate gate is the obvious next step and is
   deliberately *not* done here, since the change was scoped to the focus gate.
6. **The few-shot bank is itself biased.** 66 of its 99 examples open with
   "What is / What are" and 13 more with "What is the difference between", and
   one question ("What is a REST API?") appears twice. This is the root cause of
   the opening-phrasing bias. Not changed in this revision.
 7. **The user message is now the larger half of the request** (~3.8 k chars vs
    3.3 k for the system prompt), so further prompt trimming has to target the
    resume/JD excerpts. Those were deliberately *not* trimmed: they are the
    actual interview content, and the task constraints ruled out removing
    information to save prefill.
 8. **The first question is still the slowest request in the interview** at
    ~25â€“45 s of prefill, because the whole ~1,500-token prompt must be read cold.
    §7.1c moves that prefill off the critical path but does not remove it, and
    it only helps if the warm-up overlaps real user dwell time.
 9. **Recurring prefill still grows with the interview** (~10â€“12 s and rising),
    because the asked-question list and the few-shot block sit in the variable
    suffix and are re-read every call. The obvious restructure is to hoist the
    few-shot block into the system message, which would make it cacheable
    alongside the rest of the stable prefix, but `select_few_shot` deliberately
    re-selects on focus skill and difficulty; making it constant would trade
    JD-relevant examples for ~5 s per call and is not done here.
10. **Run-to-run variance is high** with a 4B model at temperature 0.7â€“0.9.
    Quality is measured over a multi-turn sample, not guaranteed per turn.
    Total generation time is load-bound and moved the wrong way across runs even
    as per-call prefill improved, which is why the prompt numbers above are
    taken from direct instrumentation rather than from run totals.
11. **`num_ctx` is not a lever.** 8192, 4096 and 2048 were measured and produced
    indistinguishable prefill and decode times, so the setting stays at 8192
    rather than being lowered to "look" faster.
12. **`question_engine.py`** remains a compatibility shim over the newer generator
    API and has not been re-audited.
13. **The cloud backends are verified against a mock, not a live account.** The
    wire format, the streaming path, the error mapping and the prompt difference
    are all tested (56 checks, `validate_provider.py`), but no request has been
    sent to OpenAI, Mistral or Meta. Running it for real needs a funded key, and
    the quality of a hosted model on this prompt is untested.

## 11. Configuration

All settings live in `app/config.py`:

```
LLM_PROVIDER                      ollama     (ollama | openai | mistral | llama)
LLM_BASE_URL                      ""         (shared override; preset wins)
LLM_API_KEY                       ""         (shared override; preset key wins)
LLM_MODEL                         ""         (shared override; preset model wins)
LLM_TIMEOUT                       120
LLM_TEMPERATURE                   0.7        (0.1 added per retry)
LLM_MAX_TOKENS                    384
OPENAI_BASE_URL                   https://api.openai.com/v1
MISTRAL_BASE_URL                  https://api.mistral.ai/v1
LLAMA_BASE_URL                    https://api.llama.com/v1
OLLAMA_BASE_URL                   http://localhost:11434
OLLAMA_MODEL                      qwen3:4b
OLLAMA_TEMPERATURE                0.7
OLLAMA_NUM_CTX                    8192
OLLAMA_NUM_PREDICT                384
OLLAMA_REPEAT_PENALTY             1.1
OLLAMA_KEEP_ALIVE                 10m
QUESTION_MAX_RETRIES              3
QUESTION_DUPLICATE_THRESHOLD      0.75
QUESTION_TOPIC_THRESHOLD          0.6
QUESTION_BEHAVIORAL_EVERY         5
QUESTION_PREFETCH_DEPTH           3
QUESTION_PREFETCH_MAX_FAILURES    3
QUESTION_WARM_PREFIX               1        (0 disables prefix warm-up)
QUESTION_MIN_LENGTH               12
FEW_SHOT_MAX                      3
FEW_SHOT_MAX_CHARS                2200
QUESTION_CONTEXT_MAX_CHARS        1500
INTERVIEW_DEFAULT_MINUTES         20
INTERVIEW_MIN_MINUTES             5
INTERVIEW_MAX_MINUTES             120
INTERVIEW_MIN_REMAINING_SECONDS   45
INTERVIEW_SECONDS_PER_QUESTION    150
```

API keys are read from the environment and never logged:
`OPENAI_API_KEY`, `MISTRAL_API_KEY`, `LLAMA_API_KEY`, or the shared
`CP_LLM_API_KEY`.

## 12. Files

| File | Role |
| --- | --- |
| `app/llm/provider.py` | the abstraction: `LLMProvider` protocol, neutral errors, `question_schema`, registry, `use_provider` |
| `app/llm/openai_provider.py` | OpenAI-compatible backend; one class covers OpenAI, Mistral, Llama 3 and hosted Ollama |
| `app/llm/ollama_client.py` | local backend; also the default provider, model resolution, `chat`, `chat_stream`, `warmup`, `warm_prompt_prefix` |
| `app/llm/llm_manager.py` | plain-text completions for RAG/scoring; now raises instead of returning a fake answer |
| `app/llm/question_prompt.py` | context model, `next_turn_plan`, gates, few-shot selection, opener-frame collapsing, prompt assembly, provider-capability probe |
| `app/llm/question_generator.py` | retry loop, streaming, rolling pre-generation queue, follow-up priority, time budget, `AdaptiveQuestionGenerator` |
| `app/interview/__init__.py` | `InterviewManager`, `InterviewTimeUp`, `enqueue_followup`, queue introspection |
| `app/database/repository.py` | interview persistence, nullable FKs, `total_questions` |
| `app/ui/app_controller.py` | controller API, worker threads, signals, countdown |
| `app/ui/qml/ActualInterview.qml` | live interview page |
| `app/ui/qml/Interview.qml` | duration picker |
| `data/prompts/question_generation_system.md` | system prompt (3,283 chars) |
| `data/prompts/few_shot_examples.json` | 99 examples, 7 roles |
