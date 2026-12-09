"""Эвристический антискам: оценка текста вакансии по правилам со штрафными баллами."""
from __future__ import annotations

import re
from dataclasses import dataclass

_B = r"(?<![\wа-яё])"
_E = r"(?![\wа-яё])"


def _r(p: str) -> re.Pattern:
    return re.compile(p, re.I)


# (название причины, баллы, regexp)
RULES: tuple[tuple[str, int, re.Pattern], ...] = (
    ("дропы/обнал/кардинг", 4, _r(
        rf"{_B}(?:дроппер\w*|дроп(?:ы|ов|ам|ами)|обнал\w*|кардинг\w*){_E}")),
    ("оплата со стороны кандидата", 4, _r(
        rf"{_B}(?:предоплат\w*|вступительн\w+\s+взнос\w*"
        rf"|внести\s+(?:депозит|залог|взнос)\w*|внесите\s+(?:депозит|залог|взнос)\w*"
        rf"|платн\w+\s+(?:обучени\w+|стажировк\w+|доступ\w*)|обучени\w+\s+за\s+ваш\s+сч[её]т"
        r"|(?:pay|paid)\s+(?:a\s+)?(?:registration\s+)?(?:fee|deposit)"
        r"|registration\s+fee|training\s+fee)")),
    ("заработок без вложений/опыта", 3, _r(
        rf"{_B}(?:заработок|доход|подработк\w+|работа)\s+(?:в\s+интернете|на\s+дому"
        rf"|без\s+вложени\w+|без\s+опыта\s+и\s+вложени\w+)")),
    ("быстрые деньги", 3, _r(
        rf"{_B}(?:быстр\w+|легк\w+|лёгк\w+)\s+(?:деньг\w+|заработ\w+)|easy\s+money|get\s+rich")),
    ("гарантированный доход", 3, _r(
        rf"{_B}(?:гарантированн\w+|гарантия)\s+(?:дох\w+|заработ\w+|прибыл\w+)"
        r"|guaranteed\s+(?:income|profit|earnings)")),
    ("сетевой маркетинг/пирамида", 3, _r(
        rf"{_B}(?:млм|mlm|сетев\w+\s+маркетинг\w*|финансов\w+\s+пирамид\w*){_E}")),
    ("доход «в день» на старте", 2, _r(
        rf"{_B}(?:доход|заработ\w*|зарабатыва\w*|зарплат\w*|earn\w*|income)\W{{0,15}}"
        rf"(?:от\s+|до\s+|up\s+to\s+)?\d[\d\s.,]*\s*(?:к|k|тыс\w*)?\s*"
        rf"(?:₽|руб\w*|\$|usd|usdt|€|eur)?\s*(?:в|за|/|per|a)\s*(?:день|сутки|day){_E}")),
    ("«пиши +» в лс", 2, _r(
        rf"{_B}пиши(?:те)?\s+(?:\+|плюс|в\s+(?:лс|личку|личные)){_E}")),
    ("пассивный доход", 2, _r(rf"{_B}пассивн\w+\s+доход\w*")),
)

SCAM_BLOCK_SCORE = 4  # >= — вакансия не принимается
SCAM_FLAG_SCORE = 2   # >= — в карточке модерации предупреждение


@dataclass(frozen=True)
class ScamVerdict:
    score: int
    reasons: tuple[str, ...]


def scam_check(text: str) -> ScamVerdict:
    """Сумма баллов сработавших правил (каждое правило — один раз) по первым 6000 символам."""
    t = (text or "")[:6000]
    score, reasons = 0, []
    for name, weight, rx in RULES:
        if rx.search(t):
            score += weight
            reasons.append(name)
    return ScamVerdict(score, tuple(reasons))
