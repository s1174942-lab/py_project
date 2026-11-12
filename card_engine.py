"""随机自测与自评计分。"""
from __future__ import annotations
from dataclasses import dataclass
import random
from contracts import Card


@dataclass
class QuizResult:
    correct: int
    total: int
    wrong_cards: list[Card]

    @property
    def percentage(self):
        return 100 * self.correct / self.total if self.total else 0


def shuffled(cards):
    return random.sample(list(cards), len(cards))


def score(cards, answers):
    if len(cards) != len(answers) or any(type(a) is not bool for a in answers):
        raise ValueError("每张已答卡片必须对应一个布尔自评结果")
    return QuizResult(sum(answers), len(cards), [c for c, a in zip(cards, answers) if not a])
