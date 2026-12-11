"""Верификация «живой человек»: простая арифметика.

Генерируем пример a+b или a−b (двузначные), ответ цифрами. Три попытки,
после исчерпания — пауза 10 минут (кнопка «Попробовать снова» активна
не раньше). Состояние держим в FSM; сам факт успеха — users.verified_at
(спрашиваем один раз за жизнь аккаунта).
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass

MAX_ATTEMPTS = 3
COOLDOWN_SEC = 600

# v2.1 T10: криптостойкий генератор (методы те же: randint, random),
# чтобы верификацию «человек ли ты» нельзя было предсказать
_rng = secrets.SystemRandom()


@dataclass(frozen=True)
class MathTask:
    question: str
    answer: int


def make_task() -> MathTask:
    """Новый пример: a+b или a−b с неотрицательным ответом."""
    a = _rng.randint(11, 89)
    b = _rng.randint(5, 49)
    if _rng.random() < 0.5:
        return MathTask(f"{a} + {b}", a + b)
    if a < b:
        a, b = b, a
    return MathTask(f"{a} − {b}", a - b)


def check_answer(task: MathTask, raw: str) -> bool:
    try:
        return int(raw.strip().replace("−", "-")) == task.answer
    except ValueError:
        return False
