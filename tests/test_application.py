"""本次新增：E 可解释的边界测试与 ABC 集成回归；全部禁止真实联网。"""
import csv
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

import ai_service
from contracts import Card
from card_engine import score, shuffled
from main import Application
import storage


CARDS = [Card("列表可变吗？", "可变", "Python"), Card("元组可变吗？", "不可变", "Python")]


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("离线测试禁止联网"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def app(self, inputs=(), cards=CARDS):
        iterator = iter(inputs)
        self.messages = []
        def read(prompt):
            try:
                return next(iterator)
            except StopIteration:
                raise EOFError()
        app = Application(demo=True, input_fn=read, output=self.messages.append)
        app.cards = list(cards)
        return app

    def test_01_empty_score(self):
        result = score([], [])
        self.assertEqual((result.total, result.percentage, result.wrong_cards), (0, 0, []))

    def test_02_all_correct(self):
        self.assertEqual(score(CARDS, [True, True]).percentage, 100)
        self.assertEqual(score(CARDS, [True, True]).wrong_cards, [])

    def test_03_all_wrong(self):
        self.assertEqual(score(CARDS, [False, False]).wrong_cards, CARDS)

    def test_04_partial_score(self):
        result = score(CARDS, [True, False])
        self.assertEqual((result.correct, result.total, result.percentage), (1, 2, 50))
        self.assertEqual(result.wrong_cards, [CARDS[1]])

    def test_05_shuffle_preserves_original(self):
        original = list(CARDS)
        self.assertCountEqual(shuffled(CARDS), CARDS)
        self.assertEqual(CARDS, original)

    def test_06_invalid_scores_rejected(self):
        for values in ([], [1, False], [True, True, True]):
            with self.assertRaises(ValueError):
                score(CARDS, values)

    def test_07_json_chinese_roundtrip(self):
        path = self.root / "中文 卡片.json"
        storage.save_cards(path, CARDS)
        self.assertEqual(storage.load_cards(path), CARDS)

    def test_08_bad_json_and_schema(self):
        path = self.root / "bad.json"
        for payload in ("{", '[]', '{"version":true,"cards":[]}', '{"version":2,"cards":[]}',
                        '{"version":1,"cards":[{"question":"Q","answer":"A"}]}',
                        '{"version":1,"cards":[{"question":1,"answer":"A","topic":"T"}]}',
                        '{"version":1,"cards":[{"question":" ","answer":"A","topic":"T"}]}'):
            with self.subTest(payload=payload):
                path.write_text(payload, encoding="utf-8")
                with self.assertRaises(ValueError):
                    storage.load_cards(path)

    def test_09_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            storage.load_cards(self.root / "missing.json")

    def test_10_csv_bom_and_content(self):
        path = self.root / "中文 表格.csv"
        storage.export_csv(path, CARDS)
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[1], [CARDS[0].question, CARDS[0].answer, CARDS[0].topic])

    def test_11_csv_formula_safety(self):
        path = self.root / "formula.csv"
        storage.export_csv(path, [Card("=1+1", "@SUM(1)", "topic")])
        self.assertIn("'=1+1", path.read_text(encoding="utf-8-sig"))

    def test_12_no_overwrite_without_confirmation(self):
        path = self.root / "cards.json"
        path.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            storage.save_cards(path, CARDS)
        self.assertEqual(path.read_bytes(), b"original")

    def test_13_failed_replace_preserves_original(self):
        path = self.root / "cards.json"
        path.write_bytes(b"original")
        with patch("storage.os.replace", side_effect=PermissionError("模拟不可写")):
            with self.assertRaises(PermissionError):
                storage.save_cards(path, CARDS, overwrite=True)
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_14_nonexistent_parent(self):
        with self.assertRaises(OSError):
            storage.save_cards(self.root / "missing" / "cards.json", CARDS)

    def test_15_notes_utf8_and_empty(self):
        path = self.root / "笔记.txt"
        path.write_text("中文笔记", encoding="utf-8-sig")
        self.assertEqual(storage.read_notes(path), "中文笔记")
        path.write_text("  ", encoding="utf-8")
        with self.assertRaises(ValueError):
            storage.read_notes(path)

    def test_16_empty_menu_paths(self):
        app = self.app(["2", "3", "5", "7", "9", "6", "4", "0"], cards=[])
        app.run()
        self.assertEqual(app.cards, [])
        self.assertTrue(any("没有错题" in s for s in self.messages))

    def test_17_invalid_count_then_default(self):
        app = self.app(["x", "0", "51", ""])
        self.assertEqual(app.number("数量", 1, 50, 10), 10)
        self.assertEqual(len(self.messages), 3)

    def test_18_cancel_generation_preserves_state(self):
        app = self.app(["1", "1", "内容", ".cancel", "0"])
        app.note = "old"
        app.wrong_cards = [CARDS[0]]
        app.run()
        self.assertEqual((app.cards, app.note, app.wrong_cards), (CARDS, "old", [CARDS[0]]))

    def test_19_delete_clears_related_wrong(self):
        app = self.app(["3", "1", "y", "0"])
        app.wrong_cards = list(CARDS)
        app.run()
        self.assertEqual(app.cards, [CARDS[1]])
        self.assertEqual(app.wrong_cards, [CARDS[1]])

    def test_20_regenerate_clears_wrong(self):
        app = self.app(["4", "2", "0"])
        app.note = "列表可变，元组不可变"
        app.wrong_cards = list(CARDS)
        app.run()
        self.assertEqual(app.wrong_cards, [])
        self.assertEqual(len(app.cards), 2)
        self.assertIn("本地演示数据", app.cards[0].question)

    def test_21_quit_quiz_preserves_unanswered_wrong(self):
        app = self.app(["a", "1", "q"])
        app.wrong_cards = list(CARDS)
        with patch("main.shuffled", return_value=CARDS):
            app.quiz()
        self.assertEqual(app.wrong_cards, [CARDS[1]])
        self.assertTrue(any("1/1" in s for s in self.messages))

    def test_22_wrong_retry_clears_correct(self):
        app = self.app(["1", "a", "1"])
        app.wrong_cards = [CARDS[0]]
        app.quiz(retry=True)
        self.assertEqual(app.wrong_cards, [])

    def test_23_failed_load_preserves_state(self):
        path = self.root / "bad.json"
        path.write_text("{}", encoding="utf-8")
        app = self.app(["8", str(path), "0"])
        app.note, app.wrong_cards = "old", [CARDS[0]]
        app.run()
        self.assertEqual((app.cards, app.note, app.wrong_cards), (CARDS, "old", [CARDS[0]]))

    def test_24_load_clears_session(self):
        path = self.root / "cards.json"
        storage.save_cards(path, [CARDS[1]])
        app = self.app(["8", str(path), "0"])
        app.note, app.wrong_cards = "old", [CARDS[0]]
        app.run()
        self.assertEqual((app.cards, app.note, app.wrong_cards), ([CARDS[1]], "", []))

    def test_25_reject_overwrite_in_menu(self):
        path = self.root / "cards.json"
        path.write_bytes(b"original")
        self.app(["7", str(path), "n", "0"]).run()
        self.assertEqual(path.read_bytes(), b"original")

    def test_26_end_to_end_and_restart(self):
        path, csv_path = self.root / "卡片.json", self.root / "卡片.csv"
        app = self.app(["1", "1", "列表可变，元组不可变", ".end", "2", "2",
                        "5", "a", "1", "a", "2", "6", "1", "a", "1",
                        "7", str(path), "9", str(csv_path), "0"], cards=[])
        app.run()
        self.assertEqual(len(app.cards), 2)
        self.assertEqual(app.wrong_cards, [])
        restart = self.app(["8", str(path), "2", "0"], cards=[])
        restart.run()
        self.assertEqual(restart.cards, app.cards)
        self.assertTrue(csv_path.exists())

    def test_27_demo_ignores_real_configuration(self):
        with patch.dict("os.environ", {"AI_CARD_API_KEY": "not-a-real-key"}):
            app = self.app(["1", "1", "笔记", ".end", "1", "0"], cards=[])
            app.run()
        self.assertEqual(app.service.last_result.attempts, 0)
        self.assertTrue(app.service.last_result.degraded)

    def test_28_timeout_default_30(self):
        self.assertEqual(ai_service.AIConfig.from_env(env={}, dotenv=False).timeout, 30)

    def test_29_selfcheck_gbk_output(self):
        binary = io.BytesIO()
        text = io.TextIOWrapper(binary, encoding="gbk")
        with patch("sys.stdout", text):
            self.assertEqual(ai_service._self_check(), 0)
        text.flush()
        self.assertIn(b"PASS", binary.getvalue())

    def test_30_file_import_and_blank_note(self):
        path = self.root / "笔记.txt"
        path.write_text("列表可变", encoding="utf-8")
        app = self.app(["1", "2", str(path), "1", "0"], cards=[])
        app.run()
        self.assertEqual(app.note, "列表可变")
        blank = self.app(["1", "1", ".end", "0"])
        blank.run()
        self.assertEqual(blank.cards, CARDS)

    def test_31_failed_generation_preserves_state(self):
        app = self.app(["4", "2", "0"])
        app.note = "old"
        app.wrong_cards = list(CARDS)
        app.service = Mock()
        app.service.generate.side_effect = ai_service.AIServiceError("模拟失败")
        app.run()
        self.assertEqual((app.cards, app.note, app.wrong_cards), (CARDS, "old", CARDS))

    def test_32_quiz_invalid_inputs_and_cancel(self):
        app = self.app(["bad", "a", "bad", ".cancel"])
        app.wrong_cards = [CARDS[0]]
        app.quiz()
        self.assertEqual(app.wrong_cards, [CARDS[0]])
        self.assertTrue(any("0/0" in s for s in self.messages))


if __name__ == "__main__":
    unittest.main()
