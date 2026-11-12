"""验收工具自身的成功/失败分支；不触发真实服务。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from contextlib import redirect_stdout
import io
from tools import check_live
from tools.run_checks import RecordedResult
from ai_service import AIConfig, AuthenticationError
from contracts import Card


class ToolTests(unittest.TestCase):
    def test_live_rejection_is_blocked_and_redacted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fake = Mock()
            fake.generate.side_effect = AuthenticationError("secret-key 无效")
            with patch.object(check_live, "ROOT", root), patch.object(check_live.AIConfig, "from_env", return_value=AIConfig(api_key="secret-key")), patch.object(check_live, "AIService", return_value=fake), redirect_stdout(io.StringIO()):
                self.assertEqual(check_live.main(), 1)
            text = (root / "evidence/live_results.json").read_text(encoding="utf-8")
            self.assertNotIn("secret-key", text)
            self.assertEqual(json.loads(text)["status"], "BLOCKED")
            self.assertEqual(fake.generate.call_count, 1)

    def test_live_success_collects_three_samples(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "examples").mkdir()
            for name in ("python", "database", "network"):
                (root / "examples" / (name + "_notes.txt")).write_text("笔记", encoding="utf-8")
            fake = Mock()
            fake.generate.return_value = SimpleNamespace(source="ai", attempts=1, repair_used=False,
                warnings=[], cards=[Card("Q", "A", "T")])
            with patch.object(check_live, "ROOT", root), patch.object(check_live.AIConfig, "from_env", return_value=AIConfig(api_key="mock")), patch.object(check_live, "AIService", return_value=fake), redirect_stdout(io.StringIO()):
                self.assertEqual(check_live.main(), 0)
            data = json.loads((root / "evidence/live_results.json").read_text(encoding="utf-8"))
            self.assertEqual(len(data["samples"]), 3)
            self.assertEqual(fake.generate.call_count, 4)

    def test_result_recorder_records_only_passed_tests(self):
        output = io.StringIO()
        suite = unittest.TestSuite([unittest.FunctionTestCase(lambda: None)])
        result = unittest.TextTestRunner(stream=output, resultclass=RecordedResult).run(suite)
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(result.records[0]["status"], "PASS")
