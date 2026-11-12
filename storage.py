"""UTF-8 读写；完整验证后载入，临时文件替换后提交保存。"""
import csv
import io
import json
import os
from pathlib import Path
import tempfile
from dataclasses import asdict
from contracts import Card


def read_notes(path):
    text = Path(path).read_text(encoding="utf-8-sig")
    if not text.strip():
        raise ValueError("笔记文件为空")
    return text


def load_cards(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or not isinstance(data.get("cards"), list)):
        raise ValueError("需要 JSON v1：version=1，cards 为数组")
    cards = []
    for row in data["cards"]:
        if (not isinstance(row, dict) or set(row) != {"question", "answer", "topic"}
                or any(not isinstance(v, str) or not v.strip() or len(v) > 2000 for v in row.values())):
            raise ValueError("卡片必须含 question、answer、topic 三个非空字符串（各不超过 2000 字符）")
        cards.append(Card(**row))
    return cards


def _write(path, text, encoding, overwrite):
    target = Path(path)
    if target.exists() and not overwrite:
        raise FileExistsError("文件已存在，未确认覆盖")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding=encoding, newline="",
                                         dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if overwrite:
            os.replace(temporary, target)
        else:
            # 硬链接的创建不会覆盖并发出现的同名文件。
            os.link(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_cards(path, cards, *, overwrite=False):
    payload = {"version": 1, "cards": [asdict(c) for c in cards]}
    _write(path, json.dumps(payload, ensure_ascii=False, indent=2), "utf-8", overwrite)


def export_csv(path, cards, *, overwrite=False):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["question", "answer", "topic"])
    for card in cards:
        # Excel 会执行公式前缀；CSV 仅用于查看，JSON 保留原文。
        writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else v
                         for v in (card.question, card.answer, card.topic)])
    _write(path, buffer.getvalue(), "utf-8-sig", overwrite)
