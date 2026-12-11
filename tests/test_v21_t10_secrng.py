"""v2.1 T10: верификация «не бот» — криптостойкий генератор.

make_task раньше пользовался модулем random (Mersenne Twister): пример
«человек ли ты» теоретически можно было предсказать. Теперь
secrets.SystemRandom() — методы те же (randint, random), публичный API
(make_task / check_answer / MathTask) не изменился.
"""
from app.verification import MathTask, check_answer, make_task


class TestSecureRng:
    def test_make_task_answer_nonnegative(self):
        """200 примеров: ответ всегда >= 0 (вычитание с обменом операндов)."""
        for _ in range(200):
            task = make_task()
            assert isinstance(task, MathTask)
            assert task.answer >= 0, task

    def test_check_answer_accepts_str_answer(self):
        """Правильный ответ строкой проходит, соседний — нет."""
        for _ in range(20):
            task = make_task()
            assert check_answer(task, str(task.answer))
            assert not check_answer(task, str(task.answer + 1))

    def test_questions_vary(self):
        """Генератор живой: на 200 примеров встречаются оба знака."""
        plus = sum("+" in make_task().question for _ in range(200))
        minus = sum("−" in make_task().question for _ in range(200))
        assert plus > 0 and minus > 0
