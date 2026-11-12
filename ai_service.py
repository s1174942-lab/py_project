"""
成员 D：AI 卡片生成与容错（ai_service.py）

职责：
    1. 依据学习笔记 + 指定数量，调用兼容 OpenAI Chat Completions 的接口生成问答卡片；
    2. 通过环境变量读取 API 密钥，实现超时、有限次重试和中文失败提示；
    3. 严格解析模型返回的 JSON（字段、类型、空内容、数量、重复）；
    4. 格式错误时按方案「重新生成一次」（附带错误原因的纠错 Prompt）；
    5. 任何失败都回落到本地固定演示数据，明确标识并提示其局限；
    6. 全程只使用 Python 标准库，离线可用，测试不依赖任何付费调用。

对外接口（供 team_integration.py / main.py 组装）：
    from ai_service import AIService, generate_cards
    generate_cards(note, count)          -> list[Card]          # 最常用
    AIService().generate(note, count)    -> GenerationResult    # 需要来源/告警时
    AIService().generate_cards(note, 3)  -> list[Card]

卡片结构优先复用项目内的 contracts.Card；若单独运行本模块（contracts.py 不在
路径中），则使用内置的等价 dataclass，字段统一为 question / answer / topic。
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Callable, Iterable

__all__ = [
    "AIService",
    "AIConfig",
    "Card",
    "GenerationResult",
    "AIServiceError",
    "MissingAPIKeyError",
    "AuthenticationError",
    "NetworkError",
    "AITimeoutError",
    "UpstreamError",
    "ResponseFormatError",
    "ResponseTransportError",
    "APIRejectedError",
    "TransientError",
    "SYSTEM_PROMPT",
    "USER_PROMPT_TEMPLATE",
    "REPAIR_PROMPT_TEMPLATE",
    "build_messages",
    "build_repair_messages",
    "parse_cards",
    "generate_cards",
    "generate",
    "get_default_service",
    "reset_default_service",
    "to_card_dicts",
    "DEMO_TAG",
    "DEMO_SOURCE",
    "DEMO_LIMITATION",
]

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

DEFAULT_BASE_URL = "https://api.openai.com/v1"  # 可换成本地兼容端点，不强制付费服务
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2          # 网络层「额外」重试次数，总请求数 = 1 + max_retries
DEFAULT_RETRY_BACKOFF = 0.5
MIN_CARDS, MAX_CARDS = 1, 50
MAX_NOTE_CHARS = 20_000
MAX_FIELD_CHARS = 2_000

API_KEY_ENV = "AI_CARD_API_KEY"
API_KEY_FALLBACK_ENVS = ("OPENAI_API_KEY", "AI_SERVICE_API_KEY")
BASE_URL_ENV = "AI_CARD_API_BASE"
MODEL_ENV = "AI_CARD_MODEL"
TIMEOUT_ENV = "AI_CARD_TIMEOUT"
RETRIES_ENV = "AI_CARD_MAX_RETRIES"
BACKOFF_ENV = "AI_CARD_RETRY_BACKOFF"
STRICT_ENV = "AI_CARD_STRICT"
TEMPERATURE_ENV = "AI_CARD_TEMPERATURE"

DEMO_TAG = "[本地演示数据]"
DEMO_SOURCE = "local-fallback"
AI_SOURCE = "ai"
DEMO_LIMITATION = (
    "本地降级局限：以下是程序内置的固定 Python 演示样例，并非 AI 依据你的笔记生成，"
    "内容可能与笔记无关、知识覆盖有限，也不能代表真实学习效果；仅用于离线演示并保证流程不中断。"
    "请配置有效的 API 密钥、确认网络与服务地址后重新生成。"
)

_TRUE_VALUES = {"1", "true", "yes", "on", "y"}


# --------------------------------------------------------------------------- #
# 统一卡片结构（与 contracts.py 兼容）
# --------------------------------------------------------------------------- #

try:  # pragma: no cover - 取决于是否与 A/B/C 的源码放在一起
    from contracts import Card as Card  # type: ignore[no-redef]
    CARD_FROM_CONTRACTS = True
except Exception:  # 独立运行 / 离线测试时
    CARD_FROM_CONTRACTS = False

    @dataclass(frozen=True)
    class Card:  # type: ignore[no-redef]
        """内置等价卡片结构：question=问题，answer=答案，topic=主题。"""

        question: str
        answer: str
        topic: str


def _make_card(question: str, answer: str, topic: str):
    """构造 Card，兼容 dataclass / NamedTuple / 位置参数式构造函数。"""
    try:
        return Card(question=question, answer=answer, topic=topic)
    except TypeError:
        try:
            return Card(question, answer, topic)  # type: ignore[call-arg]
        except TypeError as exc:
            raise ResponseFormatError(
                "无法把合法响应转换为统一卡片结构",
                detail=f"contracts.Card 构造失败：{exc}",
            ) from exc


def to_card_dicts(cards: Iterable[Any]) -> list[dict[str, str]]:
    """供需要 dict 的集成层使用：Card 或 dict 都转成 question/answer/topic 字典。"""
    out: list[dict[str, str]] = []
    for card in cards:
        if isinstance(card, dict):
            out.append({k: str(card[k]) for k in ("question", "answer", "topic")})
        else:
            out.append(
                {
                    "question": str(card.question),
                    "answer": str(card.answer),
                    "topic": str(card.topic),
                }
            )
    return out


# --------------------------------------------------------------------------- #
# 异常：message 一律是面向最终用户的中文提示
# --------------------------------------------------------------------------- #


class AIServiceError(Exception):
    """AI 服务异常基类。message 可直接展示给用户，detail 是排障细节（已截断）。"""

    def __init__(self, message: str, *, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.detail = (detail or "").strip()[:200]

    @property
    def user_message(self) -> str:
        return f"{self.message}（{self.detail}）" if self.detail else self.message


class TransientError(AIServiceError):
    """可重试的瞬时故障（超时 / 网络 / 5xx / 429 / 响应体损坏）。"""


class MissingAPIKeyError(AIServiceError):
    pass


class AuthenticationError(AIServiceError):
    pass


class APIRejectedError(AIServiceError):
    pass


class NetworkError(TransientError):
    pass


class AITimeoutError(TransientError):
    pass


class UpstreamError(TransientError):
    pass


class ResponseTransportError(TransientError):
    pass


class ResponseFormatError(AIServiceError):
    """模型内容不符合约定 —— 由生成层触发「重新生成一次」。"""


# --------------------------------------------------------------------------- #
# 配置：只从环境变量 / .env 读取密钥，绝不硬编码
# --------------------------------------------------------------------------- #


def _read_dotenv(path: Path) -> dict[str, str]:
    """极简 .env 解析；不覆盖已存在的进程环境变量。"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    result: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


def _as_float(raw: str | None, default: float, low: float, high: float, name: str, warnings: list[str]) -> float:
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        warnings.append(f"配置提示：{name}={raw!r} 不是数字，已使用默认值 {default}")
        return default
    if not low <= value <= high:
        warnings.append(f"配置提示：{name} 超出范围，已限制为 {low}~{high}")
    return min(max(value, low), high)


def _as_int(raw: str | None, default: int, low: int, high: int, name: str, warnings: list[str]) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        warnings.append(f"配置提示：{name}={raw!r} 不是整数，已使用默认值 {default}")
        return default
    if not low <= value <= high:
        warnings.append(f"配置提示：{name} 超出范围，已限制为 {low}~{high}")
    return min(max(value, low), high)


@dataclass
class AIConfig:
    api_key: str | None = None
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_backoff: float = DEFAULT_RETRY_BACKOFF
    temperature: float = 0.3
    strict: bool = False
    max_note_chars: int = MAX_NOTE_CHARS
    warnings: list[str] = field(default_factory=list)

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        *,
        dotenv: bool = True,
        dotenv_path: str | Path | None = None,
    ) -> "AIConfig":
        """读取配置。优先级：进程环境变量 > 项目根目录 .env > 默认值。"""
        merged = dict(os.environ if env is None else env)
        if dotenv:
            path = Path(dotenv_path) if dotenv_path else Path.cwd() / ".env"
            for key, value in _read_dotenv(path).items():
                merged.setdefault(key, value)

        warnings: list[str] = []
        key = (merged.get(API_KEY_ENV) or "").strip()
        if not key:
            for fallback in API_KEY_FALLBACK_ENVS:
                candidate = (merged.get(fallback) or "").strip()
                if candidate:
                    key = candidate
                    warnings.append(f"配置提示：未设置 {API_KEY_ENV}，改用 {fallback}")
                    break

        base_url = (merged.get(BASE_URL_ENV) or "").strip() or DEFAULT_BASE_URL
        return cls(
            api_key=key or None,
            base_url=base_url.rstrip("/"),
            model=(merged.get(MODEL_ENV) or "").strip() or DEFAULT_MODEL,
            timeout=_as_float(merged.get(TIMEOUT_ENV), DEFAULT_TIMEOUT, 1.0, 120.0, TIMEOUT_ENV, warnings),
            max_retries=_as_int(merged.get(RETRIES_ENV), DEFAULT_MAX_RETRIES, 0, 5, RETRIES_ENV, warnings),
            retry_backoff=_as_float(merged.get(BACKOFF_ENV), DEFAULT_RETRY_BACKOFF, 0.0, 5.0, BACKOFF_ENV, warnings),
            temperature=_as_float(merged.get(TEMPERATURE_ENV), 0.3, 0.0, 2.0, TEMPERATURE_ENV, warnings),
            strict=(merged.get(STRICT_ENV) or "").strip().lower() in _TRUE_VALUES,
            warnings=warnings,
        )


# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #

SYSTEM_PROMPT = """你是一个严谨的学习卡片编辑，唯一任务是把用户提供的学习笔记改写成问答卡片。
必须遵守：
1. 只输出一个 JSON 对象本身；不要输出 Markdown 代码块、解释文字、前后缀或注释。
2. 严格遵守用户要求的卡片数量，不增不减。
3. 每张卡片有且仅有 question、answer、topic 三个字符串字段。
4. question 是可独立作答、指向明确的问题；answer 简洁准确且能直接回答该问题；topic 是从笔记中提炼的简短主题。
5. 内容必须来自笔记，不得编造笔记中没有的事实；信息不足时换一个笔记中确有依据的角度提问。
6. 使用与笔记相同的语言；字段值不得为 null、数字、数组、对象、空白字符串。
7. 不同卡片的 question 不得重复。"""

USER_PROMPT_TEMPLATE = """请根据下面的学习笔记，生成恰好 {count} 张问答卡片。

输出必须是如下结构的 JSON 对象，cards 数组长度必须等于 {count}：
{{"cards": [{{"question": "问题", "answer": "答案", "topic": "主题"}}]}}

学习笔记（最多 {limit} 字符）：
---
{note}
---
再次强调：只输出 JSON 对象本身，不要使用 ```json 代码块，不要附加任何说明。"""

REPAIR_PROMPT_TEMPLATE = """你上一次的输出无法被解析为符合要求的卡片 JSON。
错误原因：{reason}
上一次输出（截取，可能为空）：
---
{bad_output}
---
请依据同样的学习笔记，重新生成恰好 {count} 张问答卡片。
只输出一个 JSON 对象：{{"cards": [{{"question": "问题", "answer": "答案", "topic": "主题"}}]}}
字段必须是非空字符串，cards 长度必须等于 {count}，question 不得重复；不要代码块、不要解释。

学习笔记：
---
{note}
---"""


def build_messages(note: str, count: int, *, limit: int = MAX_NOTE_CHARS) -> list[dict[str, str]]:
    """构造首次请求的 chat messages（也是 Prompt 示例的来源）。"""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": USER_PROMPT_TEMPLATE.format(count=count, note=note, limit=limit),
        },
    ]


def build_repair_messages(
    note: str, count: int, reason: str, bad_output: str, *, limit: int = MAX_NOTE_CHARS
) -> list[dict[str, str]]:
    """构造「重新生成一次」的纠错 messages。"""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": REPAIR_PROMPT_TEMPLATE.format(
                count=count, note=note[:limit], reason=reason, bad_output=bad_output[:500]
            ),
        },
    ]


# --------------------------------------------------------------------------- #
# 响应解析与校验
# --------------------------------------------------------------------------- #


def _loads_loose(raw: str) -> Any:
    text = raw.strip()
    if not text:
        raise ResponseFormatError("模型返回了空内容，无法生成卡片")

    candidates: list[str] = []
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        candidates.append(fence.group(1).strip())
    candidates.append(text)
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass
        # 容忍模型在 JSON 前后加了一句解释
        start, end = candidate.find("{"), candidate.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(candidate[start : end + 1])
            except json.JSONDecodeError:
                pass
    raise ResponseFormatError("模型输出不是合法 JSON，无法解析为卡片")


def parse_cards(raw: str, count: int) -> list[dict[str, str]]:
    """解析模型文本，检查字段、类型、空内容、数量与重复，返回规范化字典列表。"""
    data = _loads_loose(raw)

    if isinstance(data, dict):
        if "cards" not in data:
            raise ResponseFormatError("JSON 缺少顶层 cards 字段")
        items = data["cards"]
    elif isinstance(data, list):
        items = data  # 兼容少数模型直接输出数组
    else:
        raise ResponseFormatError("JSON 顶层必须是包含 cards 数组的对象")

    if not isinstance(items, list):
        raise ResponseFormatError("cards 字段必须是数组")
    if len(items) != count:
        raise ResponseFormatError(
            f"卡片数量不符：需要 {count} 张，实际 {len(items)} 张",
            detail=f"len(cards)={len(items)}",
        )

    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ResponseFormatError(f"第 {index} 张卡片不是对象")
        normalized: dict[str, str] = {}
        for key in ("question", "answer", "topic"):
            if key not in item:
                raise ResponseFormatError(f"第 {index} 张卡片缺少字段 {key}")
            value = item[key]
            if not isinstance(value, str):
                raise ResponseFormatError(
                    f"第 {index} 张卡片的 {key} 必须是字符串",
                    detail=f"实际类型 {type(value).__name__}",
                )
            value = value.strip()
            if not value:
                raise ResponseFormatError(f"第 {index} 张卡片的 {key} 是空内容")
            if len(value) > MAX_FIELD_CHARS:
                raise ResponseFormatError(f"第 {index} 张卡片的 {key} 过长")
            normalized[key] = value
        if normalized["question"] in seen:
            raise ResponseFormatError(f"第 {index} 张卡片的 question 与前面重复")
        seen.add(normalized["question"])
        result.append(normalized)
    return result


def _extract_content(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ResponseTransportError("AI 服务响应不是 JSON 对象")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ResponseTransportError("AI 服务响应缺少 choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ResponseFormatError("AI 服务响应中的 message.content 为空或不是文本")
    return content


# --------------------------------------------------------------------------- #
# 结果与本地降级
# --------------------------------------------------------------------------- #


@dataclass
class GenerationResult:
    cards: list[Any]
    source: str = AI_SOURCE                 # "ai" | "local-fallback"
    degraded: bool = False
    warnings: list[str] = field(default_factory=list)
    attempts: int = 0                      # 实际 HTTP 请求次数
    retries: int = 0                       # 其中属于网络重试的次数
    repair_used: bool = False              # 是否用过「重新生成一次」
    error: str | None = None

    @property
    def is_demo(self) -> bool:
        return self.source == DEMO_SOURCE

    def notice(self) -> str:
        """给 UI / 终端直接展示的多行提示。"""
        head = "AI 卡片生成失败，已切换为本地降级数据" if self.degraded else "AI 卡片生成成功"
        lines = [f"[AI 服务] {head}（来源：{self.source}，卡片 {len(self.cards)} 张）"]
        lines.extend(f"  - {w}" for w in self.warnings)
        return "\n".join(lines)


DEMO_CARDS: tuple[dict[str, str], ...] = (
    {
        "question": "Python 中列表和元组的主要区别是什么？",
        "answer": "列表是有序的可变序列，可以增加、删除和修改元素；元组是有序的不可变序列，创建后不能替换其中的元素引用。",
        "topic": "Python 基础",
    },
    {
        "question": "如何安全地取出字典中可能不存在的键？",
        "answer": "使用 dict.get(key, default)：键不存在时返回 default（默认为 None），不会抛出 KeyError；直接写 d[key] 则会在缺键时报错。",
        "topic": "Python 字典",
    },
    {
        "question": "列表推导式相比 for 循环有什么优势？",
        "answer": "列表推导式用一行表达式完成「遍历 + 可选过滤 + 生成新列表」，更简洁、可读性更好，通常也比反复调用 append 略快。",
        "topic": "Python 语法",
    },
)


def _demo_cards(count: int, warnings: list[str]) -> list[Any]:
    """固定演示数据：每张卡片单独加可见标识，数量不足时循环填充并提示局限。"""
    cards = []
    for i in range(count):
        item = DEMO_CARDS[i % len(DEMO_CARDS)]
        repeat = "" if i < len(DEMO_CARDS) else f"（第 {i // len(DEMO_CARDS) + 1} 轮重复样例）"
        cards.append(
            _make_card(
                question=f"{DEMO_TAG} {item['question']}{repeat}",
                answer=item["answer"],
                topic=f"{DEMO_TAG} {item['topic']}",
            )
        )
    if count > len(DEMO_CARDS):
        warnings.append(
            f"内置固定样例只有 {len(DEMO_CARDS)} 张，已循环填充到 {count} 张；重复内容仅供演示"
        )
    return cards


def _stderr_notifier(message: str) -> None:
    print(message, file=sys.stderr)


# --------------------------------------------------------------------------- #
# 服务主体
# --------------------------------------------------------------------------- #


class AIService:
    """AI 卡片生成服务。

    默认行为：失败时降级为固定演示卡片 + 中文提示（strict=True 时改为抛异常）。
    notifier / opener 可注入，便于 UI 收集提示、便于离线测试完全不联网。
    """

    def __init__(
        self,
        config: AIConfig | None = None,
        *,
        api_key: str | None = None,
        notifier: Callable[[str], None] | None = None,
        opener: Callable[..., Any] | None = None,
        silent: bool = False,
        **overrides: Any,
    ):
        self.config = config if config is not None else AIConfig.from_env()
        if overrides:
            known = {f.name for f in fields(AIConfig)}
            unknown = set(overrides) - known
            if unknown:
                raise TypeError(f"未知配置项：{', '.join(sorted(unknown))}")
            self.config = replace(self.config, **overrides)
        if api_key is not None:
            self.config = replace(self.config, api_key=api_key)
        self._notifier: Callable[[str], None] = (
            (lambda _msg: None) if silent else (notifier or _stderr_notifier)
        )
        self._opener = opener
        self.last_result: GenerationResult | None = None

    # ---------- 对外主接口 ----------

    def generate(self, note: str, count: int, *, strict: bool | None = None) -> GenerationResult:
        """生成卡片并返回带来源、告警、统计的结果对象。"""
        effective_strict = self.config.strict if strict is None else strict
        warnings = list(self.config.warnings)
        note, count = self._prepare(note, count, warnings)

        if not self.config.api_key:
            return self._fail(
                MissingAPIKeyError(
                    f"未检测到 API 密钥，请设置环境变量 {API_KEY_ENV}（或在项目根目录 .env 中配置）"
                ),
                warnings,
                count,
                effective_strict,
            )

        messages = build_messages(note, count, limit=self.config.max_note_chars)
        attempts = retries = 0
        repair_used = False
        content = ""

        for phase in range(2):  # phase 0 = 首次生成；phase 1 = 按方案重新生成一次
            try:
                content, calls, used_retries = self._request(messages)
                attempts += calls
                retries += used_retries
                items = parse_cards(content, count)
                cards = [_make_card(**item) for item in items]
                return self._success(cards, warnings, attempts, retries, repair_used)

            except ResponseFormatError as exc:
                if phase == 0:
                    repair_used = True
                    reason = exc.user_message
                    warnings.append(f"模型输出格式错误（{reason}），已按方案重新生成一次")
                    self._notify(f"[AI 服务] 模型输出格式错误（{reason}），正在重新生成一次")
                    messages = build_repair_messages(
                        note, count, reason, content, limit=self.config.max_note_chars
                    )
                    continue
                return self._fail(
                    ResponseFormatError("重新生成一次后，模型输出仍不符合约定格式", detail=exc.user_message),
                    warnings,
                    count,
                    effective_strict,
                    attempts,
                    retries,
                    repair_used,
                )

            except AIServiceError as exc:
                # 重试耗尽时，_request 会把实际请求/重试次数挂在异常上
                attempts += getattr(exc, "attempts", 0)
                retries += getattr(exc, "retries", 0)
                return self._fail(exc, warnings, count, effective_strict, attempts, retries, repair_used)

            except Exception as exc:  # 兜底：任何意外都不让主流程崩溃
                return self._fail(
                    AIServiceError("AI 服务发生未预期的错误", detail=f"{type(exc).__name__}: {exc}"),
                    warnings,
                    count,
                    effective_strict,
                    attempts,
                    retries,
                    repair_used,
                )

        raise AssertionError("unreachable")  # pragma: no cover

    def generate_cards(self, note: str, count: int, *, strict: bool | None = None) -> list[Any]:
        """最常用入口：返回统一卡片结构列表（成功是 AI 卡片，失败是带标识的演示卡片）。"""
        return list(self.generate(note, count, strict=strict).cards)

    # 兼容可能的命名习惯
    generate_cards_from_note = generate_cards

    # ---------- 内部实现 ----------

    def _prepare(self, note: Any, count: Any, warnings: list[str]) -> tuple[str, int]:
        limit = self.config.max_note_chars
        if not isinstance(note, str) or not note.strip():
            raise ValueError("笔记内容为空，请先输入或导入笔记")
        if isinstance(count, bool):
            raise ValueError("卡片数量必须是 1 到 50 的整数")
        try:
            count = int(count)
        except (TypeError, ValueError):
            raise ValueError("卡片数量必须是 1 到 50 的整数") from None
        if not MIN_CARDS <= count <= MAX_CARDS:
            raise ValueError(f"卡片数量必须在 {MIN_CARDS} 到 {MAX_CARDS} 之间")
        note = note.strip()
        if len(note) > limit:
            warnings.append(f"笔记超过 {limit} 字符，已截取前 {limit} 字符用于生成")
            note = note[:limit]
        return note, count

    def _completion_url(self) -> str:
        base = self.config.base_url.rstrip("/")
        return base if base.endswith("/chat/completions") else base + "/chat/completions"

    def _post_once(self, messages: list[dict[str, str]]) -> str:
        body = json.dumps(
            {
                "model": self.config.model,
                "messages": messages,
                "temperature": self.config.temperature,
                "stream": False,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            self._completion_url(),
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            },
            method="POST",
        )
        opener = self._opener or urllib.request.urlopen
        try:
            with opener(request, timeout=self.config.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace").strip()[:200]
            except Exception:
                detail = ""
            if exc.code in (401, 403):
                raise AuthenticationError(
                    f"API 密钥无效或没有访问权限（HTTP {exc.code}），请检查 {API_KEY_ENV}",
                    detail=detail or f"HTTP {exc.code}",
                ) from exc
            if exc.code == 429:
                raise UpstreamError("API 触发限流（HTTP 429），稍后重试", detail=detail) from exc
            if exc.code >= 500:
                raise UpstreamError(f"AI 服务暂时不可用（HTTP {exc.code}），稍后重试", detail=detail) from exc
            raise APIRejectedError(f"API 拒绝了请求（HTTP {exc.code}）", detail=detail) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise AITimeoutError(f"请求超时（{self.config.timeout:g} 秒）", detail=str(exc)) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
                raise AITimeoutError(f"请求超时（{self.config.timeout:g} 秒）", detail=str(reason)) from exc
            raise NetworkError("无法连接 AI 服务，请检查网络或服务地址", detail=str(reason)) from exc
        except OSError as exc:
            raise NetworkError("网络请求失败，请检查网络或服务地址", detail=str(exc)) from exc

        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ResponseTransportError("AI 服务返回的不是合法 JSON", detail=text[:120]) from exc
        return _extract_content(payload)

    def _request(self, messages: list[dict[str, str]]) -> tuple[str, int, int]:
        """有限次重试。返回 (内容, 实际请求次数, 重试次数)。认证失败/请求被拒不重试。"""
        last_error: TransientError | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                return self._post_once(messages), attempt + 1, attempt
            except TransientError as exc:
                last_error = exc
                if attempt >= self.config.max_retries:
                    break
                delay = self.config.retry_backoff * (2**attempt)
                self._notify(
                    f"[AI 服务] {exc.user_message}；{delay:.1f} 秒后进行第 "
                    f"{attempt + 1}/{self.config.max_retries} 次重试"
                )
                if delay > 0:
                    time.sleep(delay)
        assert last_error is not None
        last_error.attempts = attempt + 1
        last_error.retries = attempt
        raise last_error

    def _notify(self, message: str) -> None:
        self._notifier(message)

    def _success(
        self,
        cards: list[Any],
        warnings: list[str],
        attempts: int,
        retries: int,
        repair_used: bool,
    ) -> GenerationResult:
        if repair_used:
            self._notify("[AI 服务] 重新生成一次后得到合法响应，已转换为统一卡片结构")
        result = GenerationResult(cards, AI_SOURCE, False, warnings, attempts, retries, repair_used)
        self.last_result = result
        return result

    def _fail(
        self,
        error: AIServiceError,
        warnings: list[str],
        count: int,
        strict: bool,
        attempts: int = 0,
        retries: int = 0,
        repair_used: bool = False,
    ) -> GenerationResult:
        notice = f"[AI 服务] {error.user_message}"
        self._notify(notice)
        if strict:
            raise error
        warnings.append(notice)
        warnings.append(DEMO_LIMITATION)
        self._notify("[AI 服务] 已启用本地降级：" + DEMO_LIMITATION)
        result = GenerationResult(
            _demo_cards(count, warnings),
            DEMO_SOURCE,
            True,
            warnings,
            attempts,
            retries,
            repair_used,
            f"{type(error).__name__}: {error.message}",
        )
        self.last_result = result
        return result


# --------------------------------------------------------------------------- #
# 模块级便捷入口（team_integration.py 可直接 import）
# --------------------------------------------------------------------------- #

_default_service: AIService | None = None


def get_default_service() -> AIService:
    global _default_service
    if _default_service is None:
        _default_service = AIService()
    return _default_service


def reset_default_service() -> None:
    """更改环境变量后调用，让模块级入口重新读取配置。"""
    global _default_service
    _default_service = None


def generate(note: str, count: int, *, strict: bool | None = None) -> GenerationResult:
    return get_default_service().generate(note, count, strict=strict)


def generate_cards(note: str, count: int, *, strict: bool | None = None) -> list[Any]:
    return get_default_service().generate_cards(note, count, strict=strict)


# --------------------------------------------------------------------------- #
# 离线自检 / Prompt 预览：python ai_service.py --self-check | --show-prompt
# --------------------------------------------------------------------------- #


class _MemoryResponse:
    def __init__(self, content: str):
        self._raw = json.dumps(
            {"choices": [{"message": {"content": content}}]}, ensure_ascii=False
        ).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


EXAMPLE_NOTE = (
    "列表 list 用方括号定义，可以增删改元素；元组 tuple 用圆括号定义，创建后不可修改。\n"
    "字典用键取值，d[k] 缺键会抛 KeyError，用 d.get(k, 默认值) 更安全。"
)


def _self_check() -> int:
    print("=== ai_service 离线自检（全程 mock，不会发起任何真实/付费请求）===\n")

    base = AIConfig.from_env(env={}, dotenv=False, dotenv_path="")
    notices: list[str] = []

    # 场景 1：无密钥
    svc = AIService(config=base, notifier=notices.append)
    r1 = svc.generate(EXAMPLE_NOTE, 2)
    print("【场景 1】无 API 密钥")
    print(r1.notice())
    print("卡片：", to_card_dicts(r1.cards)[0]["question"])
    print()

    # 场景 2：无网络（模拟 URLError，有限重试后降级）
    def no_network(*_args, **_kwargs):
        raise urllib.error.URLError("模拟离线：网络不可达")

    svc2 = AIService(
        config=replace(base, api_key="offline-demo-key", max_retries=1, retry_backoff=0),
        notifier=notices.append,
        opener=no_network,
    )
    r2 = svc2.generate(EXAMPLE_NOTE, 2)
    print("【场景 2】无网络")
    print(r2.notice())
    print(f"实际请求次数 {r2.attempts}（含 {r2.retries} 次重试）\n")

    # 场景 3：合法响应（内存 mock）→ 统一卡片结构
    legal = json.dumps(
        {
            "cards": [
                {"question": "列表和元组有什么区别？", "answer": "列表可变，元组不可变。", "topic": "Python 基础"},
                {"question": "如何避免缺键报错？", "answer": "使用 dict.get(k, 默认值)。", "topic": "Python 字典"},
            ]
        },
        ensure_ascii=False,
    )
    svc3 = AIService(
        config=replace(base, api_key="offline-demo-key", max_retries=0),
        notifier=notices.append,
        opener=lambda *_a, **_k: _MemoryResponse(legal),
    )
    r3 = svc3.generate(EXAMPLE_NOTE, 2)
    print("【场景 3】合法响应")
    print(r3.notice())
    for i, card in enumerate(to_card_dicts(r3.cards), 1):
        print(f"  {i}. {card['question']} | {card['topic']}")
    print()

    # 场景 4：畸形响应 → 重生成一次仍失败 → 降级
    svc4 = AIService(
        config=replace(base, api_key="offline-demo-key", max_retries=0),
        notifier=notices.append,
        opener=lambda *_a, **_k: _MemoryResponse("这不是 JSON"),
    )
    r4 = svc4.generate(EXAMPLE_NOTE, 2)
    print("【场景 4】畸形响应")
    print(r4.notice())
    print(f"重新生成一次：{r4.repair_used}，实际请求次数 {r4.attempts}\n")

    ok = (
        r1.degraded and r1.is_demo and r1.attempts == 0
        and r2.degraded and r2.attempts == 2
        and not r3.degraded and len(r3.cards) == 2 and r3.cards[0].question
        and r4.degraded and r4.repair_used and r4.attempts == 2
    )
    print("=== 自检结果：" + ("全部通过 PASS" if ok else "存在异常 FAIL") + " ===")
    return 0 if ok else 1


def _main(argv: list[str]) -> int:
    if "--show-prompt" in argv:
        messages = build_messages(EXAMPLE_NOTE, 2)
        print("### SYSTEM PROMPT\n")
        print(messages[0]["content"])
        print("\n### USER PROMPT（示例渲染）\n")
        print(messages[1]["content"])
        return 0
    if "--self-check" in argv:
        return _self_check()
    print(__doc__)
    print("用法：python ai_service.py --self-check   离线自检（无网络、无付费调用）")
    print("      python ai_service.py --show-prompt  打印完整 Prompt 示例")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
