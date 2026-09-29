from app.utils import get_logger
from app.llm.question_generator import AdaptiveQuestionGenerator
from app.llm.question_prompt import InterviewContext

logger = get_logger("question_engine")


class QuestionEngine:
    """Thin state holder around :class:`AdaptiveQuestionGenerator`."""

    def __init__(self):
        self.questions: list[str] = []
        self.current: int = 0
        self.generator: AdaptiveQuestionGenerator | None = None

    def generate(
        self,
        role: str,
        skills: list[str],
        difficulty: str = "",
        count: int = 10,
        context: InterviewContext | None = None,
    ) -> list[str]:
        if context is None:
            from app.llm.question_generator import context_from_legacy

            context = context_from_legacy(role, skills, difficulty)
        self.generator = AdaptiveQuestionGenerator(context, total_questions=count)
        self.questions = self.generator.generate_all()
        self.current = 0
        return self.questions

    def next(self) -> str | None:
        if self.current < len(self.questions):
            question = self.questions[self.current]
            self.current += 1
            return question
        return None

    def current_question(self) -> str | None:
        if 0 <= self.current < len(self.questions):
            return self.questions[self.current]
        return None

    def record_answer(self, question: str, answer: str = "", score: float | None = None) -> None:
        if self.generator:
            self.generator.record_answer(question, answer, score)

    def progress(self) -> float:
        return self.current / len(self.questions) * 100 if self.questions else 0
