"""
AI 模块离线测试（成员 D）

全部使用 unittest.mock 打桩 HTTP 层，不发起任何真实网络请求、不读取真实密钥、
不依赖任何付费 API 调用。覆盖任务卡要求的四类场景：
正常响应 / 超时 / 认证失败 / 畸形响应，并补充无密钥、无网络、有限重试、
重新生成一次、本地降级标识与局限、strict 模式、环境变量配置与输入校验。

运行：
    py -3.13 -m unittest discover -s tests -v
或：
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import socket
import sys
import unittest
import urllib.error
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_service as svc  # noqa: E402

NOTE = "列表可变，元组不可变；字典用 get 取值更安全。"


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


class FakeResponse:
    """模拟 urllib 响应对象（支持 with 上下文）。"""

    def __init__(self, payload):
        if isinstance(payload, bytes):
            self._raw = payload
        elif isinstance(payload, str):
            self._raw = payload.encode("utf-8")
        else:
            self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def chat(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def legal_cards(n: int = 2) -> str:
    cards = [
        {"question": f"第 {i} 个问题？", "answer": f"第 {i} 个答案。", "topic": f"主题 {i}"}
        for i in range(1, n + 1)
    ]
    return json.dumps({"cards": cards}, ensure_ascii=False)


def ok(content: str | None = None) -> FakeResponse:
    return FakeResponse(chat(legal_cards(2) if content is None else content))


def http_error(code: int, body: bytes = b'{"error":"upstream problem"}'):
    return urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions", code, "error", {}, io.BytesIO(body)
    )


def service(opener, notices: list[str] | None = None, **overrides):
    """构造完全离线的服务实例；默认重试不等待（retry_backoff=0）。"""
    config = svc.AIConfig(
        api_key="unit-test-key",
        base_url="https://example.invalid/v1",
        model="mock-model",
        timeout=1.0,
        max_retries=2,
        retry_backoff=0.0,
        warnings=[],
    )
    if overrides:
        config = replace(config, **overrides)
    return svc.AIService(config=config, notifier=(notices if notices is not None else []).append, opener=opener)


def request_json(opener, call_index: int = 0) -> dict:
    """取出第 N 次请求的 Request.data，解析为 dict，便于断言 Prompt / 端点。"""
    request = opener.call_args_list[call_index].args[0]
    return json.loads(request.data.decode("utf-8"))


# --------------------------------------------------------------------------- #
# 1. 正常响应
# --------------------------------------------------------------------------- #


class TestNormalResponse(unittest.TestCase):
    def test_legal_response_becomes_unified_cards(self):
        """合法响应 → 统一 Card 结构（question/answer/topic），来源标记为 ai。"""
        opener = mock.Mock(return_value=ok())
        notices: list[str] = []
        result = service(opener, notices).generate(NOTE, 2)

        self.assertEqual(result.source, svc.AI_SOURCE)
        self.assertFalse(result.degraded)
        self.assertFalse(result.is_demo)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.retries, 0)
        self.assertFalse(result.repair_used)
        self.assertEqual(len(result.cards), 2)
        self.assertEqual(result.cards[0].question, "第 1 个问题？")
        self.assertEqual(result.cards[0].answer, "第 1 个答案。")
        self.assertEqual(result.cards[0].topic, "主题 1")
        self.assertEqual(svc.to_card_dicts(result.cards)[1]["question"], "第 2 个问题？")
        self.assertEqual(notices, [])  # 成功时不打扰用户

    def test_generate_cards_returns_plain_list(self):
        opener = mock.Mock(return_value=ok(legal_cards(3)))
        cards = service(opener).generate_cards(NOTE, 3)
        self.assertIsInstance(cards, list)
        self.assertEqual(len(cards), 3)
        self.assertTrue(all(hasattr(c, "question") for c in cards))

    def test_module_level_entry_point(self):
        """team_integration 可直接 import 模块级 generate_cards。"""
        stub = service(mock.Mock(return_value=ok()))
        with mock.patch.object(svc, "AIService", return_value=stub):
            svc.reset_default_service()
            cards = svc.generate_cards(NOTE, 2)
        svc.reset_default_service()
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0].topic, "主题 1")

    def test_json_fence_and_surrounding_text_are_tolerated(self):
        wrapped = "好的，这是卡片：\n```json\n" + legal_cards(2) + "\n```\n以上。"
        result = service(mock.Mock(return_value=ok(wrapped))).generate(NOTE, 2)
        self.assertFalse(result.degraded)
        self.assertEqual(len(result.cards), 2)

    def test_top_level_array_is_accepted(self):
        cards = json.loads(legal_cards(2))["cards"]
        result = service(mock.Mock(return_value=ok(json.dumps(cards, ensure_ascii=False)))).generate(NOTE, 2)
        self.assertFalse(result.degraded)
        self.assertEqual(len(result.cards), 2)

    def test_prompt_requires_exact_count_and_strict_json(self):
        opener = mock.Mock(return_value=ok())
        service(opener).generate(NOTE, 3 - 1)  # count=2
        body = request_json(opener)
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]

        self.assertIn("只输出一个 JSON 对象", system)
        self.assertIn("恰好 2 张", user)
        self.assertIn(NOTE, user)
        self.assertIn('"cards"', user)
        self.assertIn("question", user)
        self.assertFalse(body["stream"])
        self.assertEqual(body["model"], "mock-model")

    def test_request_uses_env_key_and_configured_endpoint(self):
        opener = mock.Mock(return_value=ok())
        service(opener, api_key="secret-from-env").generate(NOTE, 2)
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.invalid/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-from-env")
        self.assertEqual(opener.call_args.kwargs["timeout"], 1.0)


# --------------------------------------------------------------------------- #
# 2. 超时 / 无网络 / 有限重试
# --------------------------------------------------------------------------- #


class TestTimeoutNetworkAndRetries(unittest.TestCase):
    def test_timeout_retries_are_limited_then_degrades(self):
        """超时：只做有限次重试（1+2=3 次），随后降级并给出明确提示。"""
        opener = mock.Mock(side_effect=TimeoutError("timed out"))
        notices: list[str] = []
        result = service(opener, notices).generate(NOTE, 2)

        self.assertEqual(opener.call_count, 3)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(result.retries, 2)
        self.assertTrue(result.degraded)
        self.assertTrue(any("超时" in w for w in result.warnings))
        self.assertTrue(any("重试" in n for n in notices))
        self.assertIn("超时", result.notice())

    def test_socket_timeout_is_mapped_to_timeout(self):
        opener = mock.Mock(side_effect=socket.timeout("timed out"))
        result = service(opener, max_retries=0).generate(NOTE, 2)
        self.assertTrue(any("超时" in w for w in result.warnings))

    def test_url_error_with_timeout_reason(self):
        opener = mock.Mock(side_effect=urllib.error.URLError(socket.timeout("timed out")))
        result = service(opener, max_retries=0).generate(NOTE, 2)
        self.assertTrue(any("超时" in w for w in result.warnings))

    def test_timeout_then_success(self):
        opener = mock.Mock(side_effect=[TimeoutError("timed out"), ok()])
        result = service(opener).generate(NOTE, 2)
        self.assertFalse(result.degraded)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.retries, 1)

    def test_no_network_degrades_with_clear_message(self):
        """无网络：连接失败提示 + 有限重试 + 降级。"""
        opener = mock.Mock(side_effect=urllib.error.URLError("Name or service not known"))
        result = service(opener).generate(NOTE, 2)
        self.assertEqual(result.attempts, 3)
        self.assertTrue(result.degraded)
        self.assertTrue(any("无法连接 AI 服务" in w and "网络" in w for w in result.warnings))

    def test_5xx_is_retried_then_succeeds(self):
        opener = mock.Mock(side_effect=[http_error(503), ok()])
        result = service(opener).generate(NOTE, 2)
        self.assertFalse(result.degraded)
        self.assertEqual(result.attempts, 2)

    def test_429_retries_are_limited(self):
        opener = mock.Mock(side_effect=[http_error(429), http_error(429), http_error(429)])
        result = service(opener).generate(NOTE, 2)
        self.assertEqual(opener.call_count, 3)
        self.assertTrue(result.degraded)
        self.assertTrue(any("限流" in w for w in result.warnings))

    def test_broken_transport_json_is_retried(self):
        opener = mock.Mock(return_value=FakeResponse(b"<html>502 Bad Gateway</html>"))
        result = service(opener).generate(NOTE, 2)
        self.assertEqual(result.attempts, 3)
        self.assertTrue(any("不是合法 JSON" in w for w in result.warnings))

    def test_400_is_not_retried(self):
        opener = mock.Mock(side_effect=http_error(400))
        result = service(opener).generate(NOTE, 2)
        self.assertEqual(opener.call_count, 1)
        self.assertTrue(any("拒绝了请求" in w for w in result.warnings))

    def test_no_sleep_when_backoff_is_zero(self):
        opener = mock.Mock(side_effect=TimeoutError("timed out"))
        with mock.patch.object(svc.time, "sleep") as sleep:
            service(opener).generate(NOTE, 2)
        sleep.assert_not_called()

    def test_exponential_backoff_is_used(self):
        opener = mock.Mock(side_effect=TimeoutError("timed out"))
        with mock.patch.object(svc.time, "sleep") as sleep:
            service(opener, retry_backoff=0.25).generate(NOTE, 2)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.25, 0.5])

    def test_max_retries_zero_means_single_request(self):
        opener = mock.Mock(side_effect=TimeoutError("timed out"))
        result = service(opener, max_retries=0).generate(NOTE, 2)
        self.assertEqual(opener.call_count, 1)
        self.assertTrue(result.degraded)


# --------------------------------------------------------------------------- #
# 3. 认证失败 / 无密钥
# --------------------------------------------------------------------------- #


class TestAuthentication(unittest.TestCase):
    def test_401_is_not_retried_and_reports_key_problem(self):
        opener = mock.Mock(side_effect=http_error(401, b'{"error":"invalid_api_key"}'))
        notices: list[str] = []
        result = service(opener, notices).generate(NOTE, 2)

        self.assertEqual(opener.call_count, 1)  # 认证失败不重试
        self.assertTrue(result.degraded)
        self.assertTrue(any("密钥无效" in w and "AI_CARD_API_KEY" in w for w in result.warnings))
        self.assertTrue(any("密钥无效" in n for n in notices))

    def test_403_is_not_retried(self):
        opener = mock.Mock(side_effect=http_error(403))
        result = service(opener).generate(NOTE, 2)
        self.assertEqual(opener.call_count, 1)
        self.assertTrue(any("HTTP 403" in w for w in result.warnings))

    def test_missing_key_never_sends_request(self):
        """无密钥：零网络请求，明确提示 + 本地降级。"""
        opener = mock.Mock(return_value=ok())
        result = service(opener, api_key=None).generate(NOTE, 2)

        opener.assert_not_called()
        self.assertEqual(result.attempts, 0)
        self.assertTrue(result.degraded)
        self.assertTrue(any("未检测到 API 密钥" in w for w in result.warnings))
        self.assertIn("AI_CARD_API_KEY", result.notice())

    def test_strict_mode_raises_authentication_error(self):
        opener = mock.Mock(side_effect=http_error(401))
        with self.assertRaises(svc.AuthenticationError):
            service(opener, strict=True).generate(NOTE, 2)

    def test_strict_mode_raises_missing_key(self):
        with self.assertRaises(svc.MissingAPIKeyError):
            service(mock.Mock(return_value=ok()), api_key=None, strict=True).generate(NOTE, 2)

    def test_strict_mode_raises_on_timeout_and_never_returns_demo(self):
        opener = mock.Mock(side_effect=TimeoutError("timed out"))
        with self.assertRaises(svc.AITimeoutError):
            service(opener, strict=True, max_retries=1).generate(NOTE, 2)

    def test_api_key_is_never_leaked_into_notices(self):
        opener = mock.Mock(side_effect=http_error(401))
        notices: list[str] = []
        result = service(opener, notices, api_key="super-secret-value").generate(NOTE, 2)
        self.assertNotIn("super-secret-value", result.notice())
        self.assertTrue(all("super-secret-value" not in n for n in notices))


# --------------------------------------------------------------------------- #
# 4. 畸形响应 / 重新生成一次
# --------------------------------------------------------------------------- #


MALFORMED_CASES = {
    "非法 JSON": "这不是 JSON",
    "空内容": "   ",
    "顶层缺 cards": '{"result": []}',
    "cards 不是数组": '{"cards": "两张"}',
    "数量不足": json.dumps({"cards": [{"question": "Q", "answer": "A", "topic": "T"}]}),
    "缺少字段": '{"cards": [{"question": "Q", "answer": "A"}]}',
    "字段类型错误": '{"cards": [{"question": 123, "answer": "A", "topic": "T"}]}',
    "字段为 null": '{"cards": [{"question": "Q", "answer": null, "topic": "T"}]}',
    "字段为空字符串": '{"cards": [{"question": "Q", "answer": "  ", "topic": "T"}]}',
    "question 重复": json.dumps(
        {"cards": [
            {"question": "同一个问题", "answer": "A1", "topic": "T1"},
            {"question": "同一个问题", "answer": "A2", "topic": "T2"},
        ]}
    ),
    "元素不是对象": '{"cards": [["Q", "A", "T"], {"question": "Q2", "answer": "A2", "topic": "T2"}]}',
}


class TestMalformedResponse(unittest.TestCase):
    def test_repair_once_then_success(self):
        """格式错误 → 按方案重新生成一次 → 合法响应可转换为统一结构。"""
        bad = "抱歉，我不能输出 JSON"
        opener = mock.Mock(side_effect=[ok(bad), ok(legal_cards(2))])
        notices: list[str] = []
        result = service(opener, notices).generate(NOTE, 2)

        self.assertEqual(opener.call_count, 2)
        self.assertEqual(result.attempts, 2)
        self.assertTrue(result.repair_used)
        self.assertFalse(result.degraded)
        self.assertEqual(len(result.cards), 2)
        self.assertTrue(any("重新生成一次" in w for w in result.warnings))
        self.assertTrue(any("重新生成一次" in n for n in notices))

        repair_prompt = request_json(opener, 1)["messages"][1]["content"]
        self.assertIn("错误原因", repair_prompt)
        self.assertIn(bad, repair_prompt)
        self.assertIn(NOTE, repair_prompt)
        self.assertIn("恰好 2 张", repair_prompt)

    def test_all_malformed_shapes_are_rejected_then_degrade(self):
        for name, bad in MALFORMED_CASES.items():
            with self.subTest(case=name):
                opener = mock.Mock(return_value=ok(bad))
                result = service(opener).generate(NOTE, 2)
                self.assertTrue(result.degraded, name)
                self.assertTrue(result.repair_used, name)
                self.assertEqual(opener.call_count, 2, name)
                self.assertTrue(any("重新生成一次" in w for w in result.warnings), name)
                self.assertIn("仍不符合约定格式", result.notice())

    def test_repair_happens_exactly_once(self):
        """即使后续仍错，也只重试生成一次，不无限循环。"""
        opener = mock.Mock(return_value=ok("not json at all"))
        result = service(opener).generate(NOTE, 2)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(result.attempts, 2)
        self.assertTrue(result.degraded)

    def test_empty_message_content_triggers_repair(self):
        payload = {"choices": [{"message": {"content": ""}}]}
        opener = mock.Mock(side_effect=[FakeResponse(payload), ok()])
        result = service(opener).generate(NOTE, 2)
        self.assertTrue(result.repair_used)
        self.assertFalse(result.degraded)

    def test_missing_choices_is_transport_error(self):
        opener = mock.Mock(return_value=FakeResponse({"unexpected": "shape"}))
        result = service(opener, max_retries=0).generate(NOTE, 2)
        self.assertTrue(result.degraded)
        self.assertTrue(any("缺少 choices" in w for w in result.warnings))

    def test_parse_cards_raises_format_error_directly(self):
        with self.assertRaises(svc.ResponseFormatError):
            svc.parse_cards('{"cards": []}', 2)
        self.assertEqual(len(svc.parse_cards(legal_cards(2), 2)), 2)


# --------------------------------------------------------------------------- #
# 5. 本地降级 / 固定演示数据标识
# --------------------------------------------------------------------------- #


class TestLocalFallback(unittest.TestCase):
    def test_demo_cards_are_explicitly_marked(self):
        result = service(mock.Mock(return_value=ok()), api_key=None).generate(NOTE, 2)
        self.assertEqual(result.source, svc.DEMO_SOURCE)
        self.assertTrue(result.degraded)
        self.assertTrue(result.is_demo)
        for card in result.cards:
            self.assertIn(svc.DEMO_TAG, card.question)
            self.assertIn(svc.DEMO_TAG, card.topic)

    def test_limitation_is_explained(self):
        notices: list[str] = []
        result = service(mock.Mock(return_value=ok()), notices, api_key=None).generate(NOTE, 2)
        joined = "\n".join(result.warnings + notices)
        self.assertIn("局限", joined)
        self.assertIn("并非 AI 依据你的笔记生成", joined)
        self.assertIn("重新生成", joined)
        self.assertIn("固定", joined)

    def test_requested_count_is_honoured_and_repeats_are_flagged(self):
        result = service(mock.Mock(return_value=ok()), api_key=None).generate(NOTE, 5)
        self.assertEqual(len(result.cards), 5)
        self.assertTrue(any("循环填充" in w for w in result.warnings))
        self.assertIn("重复样例", result.cards[3].question)

    def test_fallback_cards_are_convertible_to_dicts(self):
        result = service(mock.Mock(return_value=ok()), api_key=None).generate(NOTE, 1)
        self.assertEqual(set(svc.to_card_dicts(result.cards)[0]), {"question", "answer", "topic"})

    def test_every_failure_path_degrades(self):
        failures = [
            None,  # 无密钥
            TimeoutError("timed out"),
            urllib.error.URLError("offline"),
            http_error(401),
            http_error(500),
        ]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__ if failure else "no-key"):
                opener = (
                    mock.Mock(return_value=ok())
                    if failure is None
                    else mock.Mock(side_effect=failure)
                )
                cfg = {"api_key": None} if failure is None else {"max_retries": 0}
                result = service(opener, **cfg).generate(NOTE, 2)
                self.assertTrue(result.degraded)
                self.assertEqual(len(result.cards), 2)
                self.assertTrue(result.warnings)


# --------------------------------------------------------------------------- #
# 6. 环境变量配置与输入校验
# --------------------------------------------------------------------------- #


class TestConfiguration(unittest.TestCase):
    def test_reads_all_settings_from_environment(self):
        env = {
            "AI_CARD_API_KEY": "env-key",
            "AI_CARD_API_BASE": "http://127.0.0.1:11434/v1/",
            "AI_CARD_MODEL": "local-model",
            "AI_CARD_TIMEOUT": "7.5",
            "AI_CARD_MAX_RETRIES": "3",
            "AI_CARD_STRICT": "yes",
            "AI_CARD_TEMPERATURE": "0.1",
        }
        cfg = svc.AIConfig.from_env(env=env, dotenv=False)
        self.assertEqual(cfg.api_key, "env-key")
        self.assertEqual(cfg.base_url, "http://127.0.0.1:11434/v1")
        self.assertEqual(cfg.model, "local-model")
        self.assertEqual(cfg.timeout, 7.5)
        self.assertEqual(cfg.max_retries, 3)
        self.assertTrue(cfg.strict)
        self.assertEqual(cfg.temperature, 0.1)

    def test_fallback_key_variable(self):
        cfg = svc.AIConfig.from_env(env={"OPENAI_API_KEY": "compat-key"}, dotenv=False)
        self.assertEqual(cfg.api_key, "compat-key")
        self.assertTrue(any("改用 OPENAI_API_KEY" in w for w in cfg.warnings))

    def test_no_key_when_environment_is_empty(self):
        self.assertIsNone(svc.AIConfig.from_env(env={}, dotenv=False).api_key)

    def test_dotenv_is_supported_but_process_env_wins(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text(
                "# 配置样例\nAI_CARD_API_KEY=from-dotenv\nAI_CARD_MODEL=dotenv-model\n",
                encoding="utf-8",
            )
            cfg = svc.AIConfig.from_env(env={}, dotenv_path=path)
            self.assertEqual(cfg.api_key, "from-dotenv")
            self.assertEqual(cfg.model, "dotenv-model")

            cfg2 = svc.AIConfig.from_env(
                env={"AI_CARD_API_KEY": "from-process"}, dotenv_path=path
            )
            self.assertEqual(cfg2.api_key, "from-process")

    def test_invalid_numbers_fall_back_to_safe_defaults(self):
        cfg = svc.AIConfig.from_env(
            env={"AI_CARD_TIMEOUT": "abc", "AI_CARD_MAX_RETRIES": "999"}, dotenv=False
        )
        self.assertEqual(cfg.timeout, svc.DEFAULT_TIMEOUT)
        self.assertEqual(cfg.max_retries, 5)
        self.assertEqual(len(cfg.warnings), 2)

    def test_env_key_is_actually_used_for_request(self):
        cfg = svc.AIConfig.from_env(env={"AI_CARD_API_KEY": "env-secret"}, dotenv=False)
        opener = mock.Mock(return_value=ok())
        svc.AIService(config=replace(cfg, retry_backoff=0), notifier=lambda _m: None, opener=opener).generate(NOTE, 2)
        self.assertEqual(
            opener.call_args.args[0].get_header("Authorization"), "Bearer env-secret"
        )


class TestInputValidation(unittest.TestCase):
    def test_invalid_counts_raise_value_error(self):
        for bad in (0, 51, -1, "x", None, True):
            with self.subTest(count=bad), self.assertRaises(ValueError):
                service(mock.Mock(return_value=ok())).generate(NOTE, bad)

    def test_empty_note_raises_value_error_with_hint(self):
        opener = mock.Mock(return_value=ok())
        with self.assertRaisesRegex(ValueError, "笔记内容为空"):
            service(opener).generate("   ", 2)
        opener.assert_not_called()

    def test_overlong_note_is_truncated_with_warning(self):
        opener = mock.Mock(return_value=ok())
        result = service(opener).generate("很长的笔记" * 5000, 2)
        self.assertTrue(any("截取" in w for w in result.warnings))
        self.assertLessEqual(len(request_json(opener)["messages"][1]["content"]), svc.MAX_NOTE_CHARS + 300)

    def test_count_boundaries_are_accepted(self):
        for n in (1, 50):
            with self.subTest(count=n):
                opener = mock.Mock(return_value=ok(legal_cards(n)))
                result = service(opener).generate(NOTE, n)
                self.assertEqual(len(result.cards), n)


class TestOfflineSelfCheck(unittest.TestCase):
    def test_self_check_runs_without_network(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer), mock.patch.object(svc.urllib.request, "urlopen", side_effect=AssertionError("联网了")):
            code = svc._self_check()
        self.assertEqual(code, 0)
        self.assertIn("全部通过", buffer.getvalue())

    def test_show_prompt_prints_full_prompt(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = svc._main(["--show-prompt"])
        self.assertEqual(code, 0)
        text = buffer.getvalue()
        self.assertIn("SYSTEM PROMPT", text)
        self.assertIn("恰好 2 张问答卡片", text)
        self.assertIn("列表 list 用方括号定义", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
