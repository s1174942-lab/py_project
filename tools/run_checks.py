"""离线回归并保存真实执行记录；全套 unittest 禁止访问网络。"""
from datetime import datetime, timezone, timedelta
import io
import json
from pathlib import Path
import platform
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class RecordedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.records.append({"test": test.id(), "status": "PASS"})


def main():
    evidence = ROOT / "evidence"
    evidence.mkdir(exist_ok=True)
    log = io.StringIO()
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    with patch("urllib.request.urlopen", side_effect=AssertionError("离线测试禁止联网")):
        result = unittest.TextTestRunner(stream=log, verbosity=2, resultclass=RecordedResult).run(suite)
    report = {"time": datetime.now(timezone(timedelta(hours=8))).isoformat(),
              "python": platform.python_version(), "platform": platform.platform(),
              "tests_run": result.testsRun, "successful": result.wasSuccessful(),
              "records": result.records, "failures": [(t.id(), trace) for t, trace in result.failures + result.errors]}
    (evidence / "unit_tests.txt").write_text(log.getvalue(), encoding="utf-8")
    passed = result.wasSuccessful()
    report["commands"] = []
    for filename, command in (("feature_check.txt", ["feature_check.py"]),
                              ("self_check.txt", ["ai_service.py", "--self-check"])):
        process = subprocess.run([sys.executable, "-X", "utf8", "-B", *command], cwd=ROOT,
                                 capture_output=True, encoding="utf-8", timeout=60)
        (evidence / filename).write_text(process.stdout + process.stderr, encoding="utf-8")
        report["commands"].append({"command": command, "exit_code": process.returncode})
        passed = passed and process.returncode == 0
    report["all_passed"] = passed
    (evidence / "offline_results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Python {report['python']}：{result.testsRun} 项测试；总体 {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
