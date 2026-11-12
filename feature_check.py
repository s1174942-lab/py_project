"""
功能验收清单（面向任务卡的功能点，不是开发视角的单元测试）

一条命令逐项验证「成员 D」的每一项功能要求，全部用内存 mock 触发，
不联网、不读真实密钥、不产生任何费用：

    python feature_check.py

输出每项的：触发方式 → 实测结果 → PASS / FAIL；末尾给出总计与退出码。
若要做真实链路测试（真实 API / 本地 Ollama），见 README_AI.md 第 3、7 节。
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_service as s  # noqa: E402

NOTE = "列表 list 可变，元组 tuple 不可变；字典用 get 取值更安全。"
BASE = s.AIConfig(
    api_key="feature-test-key",
    base_url="https://example.invalid/v1",
    model="mock-model",
    timeout=1.0,
    max_retries=2,
    retry_backoff=0.0,
    warnings=[],
)


class Resp:
    def __init__(self, content):
        self._raw = json.dumps(
            {"choices": [{"message": {"content": content}}]}, ensure_ascii=False
        ).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def legal(n: int = 2) -> str:
    return json.dumps(
        {
            "cards": [
                {"question": f"第 {i} 题？", "answer": f"第 {i} 题答案。", "topic": f"主题 {i}"}
                for i in range(1, n + 1)
            ]
        },
        ensure_ascii=False,
    )


def http_error(code: int):
    return urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions",
        code,
        "error",
        {},
        io.BytesIO(b'{"error":"mock failure"}'),
    )


def make(opener, notices: list[str] | None = None, **overrides):
    config = replace(BASE, **overrides) if overrides else BASE
    sink = notices if notices is not None else []
    return s.AIService(config=config, notifier=sink.append, opener=opener)


# --------------------------------------------------------------------------- #
# 每个检查项：函数名 = 功能点，返回 (是否通过, 实测摘要)，ctx 携带真实网络探针
# --------------------------------------------------------------------------- #


def f01_prompt(ctx) -> tuple[bool, str]:
    messages = s.build_messages(NOTE, 3)
    system, user = messages[0]["content"], messages[1]["content"]
    ok = (
        "恰好 3 张" in user
        and NOTE in user
        and '"cards"' in user
        and "只输出一个 JSON 对象" in system
        and "不得编造" in system
    )
    return ok, "user prompt 含数量 3、笔记原文、cards 结构；system 要求严格 JSON 且不编造"


def f02_env_key(ctx) -> tuple[bool, str]:
    cfg = s.AIConfig.from_env(
        env={"AI_CARD_API_KEY": "key-from-env", "AI_CARD_TIMEOUT": "7", "AI_CARD_MAX_RETRIES": "1"},
        dotenv=False,
    )
    opener = mock.Mock(return_value=Resp(legal()))
    s.AIService(
        config=replace(cfg, retry_backoff=0), silent=True, opener=opener
    ).generate(NOTE, 2)
    header = opener.call_args.args[0].get_header("Authorization")
    timeout = opener.call_args.kwargs["timeout"]
    ok = (
        cfg.api_key == "key-from-env"
        and header == "Bearer key-from-env"
        and cfg.timeout == 7
        and cfg.max_retries == 1
        and timeout == 7
    )
    return ok, f"读取密钥/超时/重试次数并用于请求：Authorization={header}，timeout={timeout}"


def f03_legal_to_card(ctx) -> tuple[bool, str]:
    opener = mock.Mock(return_value=Resp(legal(2)))
    result = make(opener).generate(NOTE, 2)
    cards = result.cards
    ok = (
        result.source == s.AI_SOURCE
        and not result.degraded
        and len(cards) == 2
        and all(
            isinstance(getattr(c, k, None), str) and getattr(c, k).strip()
            for c in cards
            for k in ("question", "answer", "topic")
        )
        and opener.call_count == 1
    )
    return ok, f"source={result.source}，{len(cards)} 张 Card（question/answer/topic 均为非空字符串）"


def f04_timeout(ctx) -> tuple[bool, str]:
    opener = mock.Mock(side_effect=TimeoutError("timed out"))
    notices: list[str] = []
    result = make(opener, notices, max_retries=2).generate(NOTE, 2)
    ok = (
        opener.call_count == 3
        and result.attempts == 3
        and result.retries == 2
        and any("超时" in w for w in result.warnings)
        and any("重试" in n for n in notices)
        and result.degraded
    )
    return ok, f"超时后共 {opener.call_count} 次请求（含 2 次重试）即停止；提示含「超时/重试」并降级"


def f05_auth(ctx) -> tuple[bool, str]:
    opener = mock.Mock(side_effect=http_error(401))
    result = make(opener).generate(NOTE, 2)
    ok = (
        opener.call_count == 1
        and any("密钥无效" in w and "AI_CARD_API_KEY" in w for w in result.warnings)
        and result.degraded
    )
    return ok, "HTTP 401 仅 1 次请求、不重试；提示检查 API 密钥并降级"


def f06_no_network(ctx) -> tuple[bool, str]:
    opener = mock.Mock(side_effect=urllib.error.URLError("模拟离线：网络不可达"))
    result = make(opener, max_retries=1).generate(NOTE, 2)
    ok = (
        opener.call_count == 2
        and any("无法连接 AI 服务" in w for w in result.warnings)
        and result.degraded
    )
    return ok, f"连接失败共 {opener.call_count} 次请求后停止；提示检查网络/服务地址并降级"


def f07_repair_once(ctx) -> tuple[bool, str]:
    opener = mock.Mock(side_effect=[Resp("抱歉，这不是 JSON"), Resp(legal(2))])
    result = make(opener).generate(NOTE, 2)
    repair_prompt = json.loads(opener.call_args_list[1].args[0].data.decode("utf-8"))["messages"][1]["content"]

    opener2 = mock.Mock(return_value=Resp("仍然不是 JSON"))
    failed = make(opener2).generate(NOTE, 2)
    ok = (
        opener.call_count == 2
        and result.repair_used
        and not result.degraded
        and "错误原因" in repair_prompt
        and "抱歉，这不是 JSON" in repair_prompt
        and failed.attempts == 2
        and failed.degraded
    )
    return ok, "首次畸形 → 纠错 Prompt 重生成 1 次后成功；两次都畸形 → 恰好 2 次请求后降级"


def f08_json_validation(ctx) -> tuple[bool, str]:
    cases = {
        "非法 JSON": "not json",
        "缺 cards": '{"result": []}',
        "数量不符": '{"cards": [{"question": "Q", "answer": "A", "topic": "T"}]}',
        "缺字段": '{"cards": [{"question": "Q", "answer": "A"}]}',
        "类型错误": '{"cards": [{"question": 123, "answer": "A", "topic": "T"}]}',
        "空内容": '{"cards": [{"question": "Q", "answer": "  ", "topic": "T"}]}',
        "null": '{"cards": [{"question": "Q", "answer": null, "topic": "T"}]}',
        "问题重复": json.dumps({"cards": [
            {"question": "同题", "answer": "A1", "topic": "T1"},
            {"question": "同题", "answer": "A2", "topic": "T2"},
        ]}),
    }
    rejected = 0
    for bad in cases.values():
        try:
            s.parse_cards(bad, 2)
        except s.ResponseFormatError:
            rejected += 1
    ok = rejected == len(cases) and len(s.parse_cards(legal(2), 2)) == 2
    return ok, f"{rejected}/{len(cases)} 类畸形输出被拒绝，合法 JSON 正常解析"


def f09_fallback(ctx) -> tuple[bool, str]:
    result = make(mock.Mock(return_value=Resp(legal())), api_key=None).generate(NOTE, 2)
    ok = (
        result.degraded
        and result.is_demo
        and result.source == s.DEMO_SOURCE
        and result.attempts == 0
        and all(s.DEMO_TAG in c.question and s.DEMO_TAG in c.topic for c in result.cards)
        and any("局限" in w and "并非 AI 依据你的笔记生成" in w for w in result.warnings)
    )
    return ok, f"0 次请求；source={result.source}；每张卡片带 {s.DEMO_TAG}；提示明确说明局限"


def f10_failure_notices(ctx) -> tuple[bool, str]:
    scenarios = {
        "无密钥": (None, {"api_key": None}),
        "无网络": (urllib.error.URLError("offline"), {"max_retries": 0}),
        "超时": (TimeoutError("timed out"), {"max_retries": 0}),
        "认证失败": (http_error(403), {"max_retries": 0}),
        "错误返回": (Resp("bad json"), {"max_retries": 0}),
    }
    passed = []
    for name, (failure, overrides) in scenarios.items():
        opener = (
            mock.Mock(side_effect=failure)
            if isinstance(failure, BaseException)
            else mock.Mock(return_value=failure)
        )
        result = make(opener, **overrides).generate(NOTE, 2)
        passed.append(
            result.degraded
            and any("[AI 服务]" in w for w in result.warnings)
            and s.DEMO_LIMITATION in result.warnings
        )
    return all(passed), f"{sum(passed)}/{len(scenarios)} 类失败都有中文提示 + 局限说明 + 降级"


def f11_no_paid_calls(ctx) -> tuple[bool, str]:
    calls = ctx["real"].call_count
    return calls == 0, f"真实 urlopen 调用 {calls} 次；所有响应均来自内存 mock"


CHECKS = [
    ("Prompt：依据笔记生成指定数量、要求严格 JSON", "build_messages(笔记, 3)", f01_prompt),
    ("API 密钥与配置：从环境变量读取并用于请求", "AI_CARD_API_KEY / TIMEOUT / MAX_RETRIES", f02_env_key),
    ("合法响应 → 统一卡片结构", "mock 返回合法 cards JSON", f03_legal_to_card),
    ("请求超时 + 有限次重试 + 失败提示", "mock 持续抛 TimeoutError", f04_timeout),
    ("认证失败 + 失败提示", "mock 返回 HTTP 401", f05_auth),
    ("无网络 + 失败提示", "mock 抛 URLError", f06_no_network),
    ("格式错误 → 重新生成一次", "首次畸形、二次合法；再测两次畸形", f07_repair_once),
    ("JSON 校验：字段 / 类型 / 空内容 / 数量 / 重复", "parse_cards 输入 8 类畸形输出", f08_json_validation),
    ("本地降级 + 固定演示数据标识 + 局限提示", "清空 API 密钥", f09_fallback),
    ("各失败场景均有明确中文提示", "无密钥/无网络/超时/认证失败/错误返回", f10_failure_notices),
    ("不依赖付费调用", "全程拦截真实 urlopen 并计数", f11_no_paid_calls),
]


def main() -> int:
    print("=" * 72)
    print("成员 D · AI 卡片生成与容错 —— 功能验收清单（离线 mock，零网络 / 零费用）")
    print("=" * 72)
    results: list[bool] = []
    with mock.patch.object(s.urllib.request, "urlopen") as real:
        real.side_effect = AssertionError("功能验收不应发起真实网络请求")
        ctx = {"real": real}
        for index, (name, trigger, fn) in enumerate(CHECKS, 1):
            try:
                ok, detail = fn(ctx)
            except Exception as exc:  # 单项异常不影响其它项
                ok, detail = False, f"检查过程异常：{type(exc).__name__}: {exc}"
            results.append(ok)
            print(f"\n[{index:02d}/{len(CHECKS)}] {'PASS' if ok else 'FAIL'}  {name}")
            print(f"       触发：{trigger}")
            print(f"       实测：{detail}")
        real_calls = real.call_count

    passed, total = sum(results), len(results)
    print("\n" + "-" * 72)
    print(f"功能验收：{passed}/{total} 项通过，{total - passed} 项失败；真实网络调用 {real_calls} 次")
    print("提示：如需测真实 API / 本地模型链路，见 README_AI.md 第 3、7 节")
    print("-" * 72)
    return 0 if passed == total and real_calls == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
