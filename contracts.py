"""本次补齐的统一数据契约，不代表原 ABC 成员交付。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Card:
    question: str
    answer: str
    topic: str
