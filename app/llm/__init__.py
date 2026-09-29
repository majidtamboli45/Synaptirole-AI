from app.utils import get_logger

logger = get_logger("llm")


def generate_question(role: str, difficulty: str = "", context: str = "") -> str:
    """Generate one adaptive question on the configured provider.

    Kept as a thin compatibility wrapper; the full API lives in
    :mod:`app.llm.question_generator` and returns the question text only. The
    backend is whichever ``CP_LLM_PROVIDER`` selects, local Ollama by default.
    """
    from app.llm.question_generator import context_from_legacy, generate_question as _generate

    return _generate(context_from_legacy(role, difficulty=difficulty, context_text=context))



def evaluate_answer(question: str, answer: str, context: str = "") -> dict:
    from app.llm.llm_manager import generate
    prompt = f"""Evaluate this interview answer.
Question: {question}
Candidate Answer: {answer}
{f'Context: {context}' if context else ''}
Return a JSON object with:
- "score" (0-100)
- "strengths" (list of strings)
- "weaknesses" (list of strings)
- "feedback" (string)
Return ONLY valid JSON."""
    result = generate(prompt)
    try:
        import json
        return json.loads(result)
    except Exception:
        return {"score": 50, "strengths": [], "weaknesses": [], "feedback": result}
