# AI 学习卡片生成器 · 成员 D 交付说明

> 负责模块：`ai_service.py`（AI 卡片生成与容错）
> 运行环境：Python 3.13，**仅使用 Python 标准库**，无第三方依赖
> 离线测试不发起任何真实网络请求、不依赖任何付费 API 调用

---

## 0. 交付物清单

| 交付物 | 路径 | 内容 |
| --- | --- | --- |
| AI 服务模块 | `ai_service.py` | Prompt、环境变量密钥、请求/超时/有限重试、JSON 校验、重生成一次、本地降级、中文提示 |
| AI 模块测试 | `tests/test_ai_service.py` | 49 项 `unittest` 离线测试，全部用 mock 打桩 HTTP 层 |
| 功能验收清单 | `feature_check.py` | 按任务卡功能点逐项触发并打印 PASS/FAIL，一条命令跑完 |
| Prompt 示例 | `prompts/card_prompt_example.md` | System/User/纠错 Prompt 全文、渲染示例、合法输出示例、校验规则 |
| API 配置与失败处理说明 | 本文件 | 环境变量、接口契约、容错流程、失败矩阵、降级局限、运行命令 |
| 配置样例 | `.env.ai.example` | 可直接复制为 `.env` 的环境变量模板 |

原始 D 交付包只提供任务卡图片和项目说明，没有 A/B/C 源码。本次已按 E 的补齐任务新增
`main.py`、`contracts.py`、`card_engine.py`、`storage.py`；界面和组装直接放在 `main.py`，没有额外包装层。
本模块按说明文档中的契约实现：
统一卡片结构为 `Card(question, answer, topic)`，正式服务入口为 `ai_service.py`，放在 `main.py` 同级。
模块内置了 `Card` 等价 dataclass，因此**单独放在本目录也能运行、测试和自检**；与项目源码放在一起时，
会自动优先 `from contracts import Card`。

---

## 1. 快速开始

### 1.1 完全离线（推荐先跑）

```bash
# 离线自检：依次演示 无密钥 / 无网络 / 合法响应 / 畸形响应，全部内存 mock
python ai_service.py --self-check

# 打印完整 Prompt 示例
python ai_service.py --show-prompt

# 运行离线测试（项目说明中的命令）
py -3.13 -m unittest discover -s tests -v
# 本机若未安装 py 启动器，可用：python -m unittest discover -s tests -v
```

自检与测试都不会读取真实密钥、不会联网，也不需要账号或余额。

### 1.2 接入正式模式

1. 把 `ai_service.py` 放到 `main.py` 同级目录（`tests/`、`prompts/` 可一并放入项目以便复跑测试）。
2. 配置 API（见第 2 节）。
3. 按项目说明启动正式模式；演示模式仍用 `--demo`：

```bash
py -3.13 main.py --demo   # 演示模式：固定样例，不调用 AI
py -3.13 main.py          # 正式模式：走 ai_service.py
```

若**不配置密钥**，正式模式不会报错崩溃，而是打印中文提示并自动回落到带标识的本地演示卡片（第 6 节）。

---

## 2. API 配置与环境变量

密钥**只从环境变量或项目根目录 `.env` 读取**，代码中不硬编码、不写入日志和错误提示。
复制 `.env.ai.example` 为 `.env` 后填写即可；优先级：**进程环境变量 > `.env` > 默认值**。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AI_CARD_API_KEY` | 无 | **API 密钥（必需）**；未设置时依次尝试 `OPENAI_API_KEY`、`AI_SERVICE_API_KEY` |
| `AI_CARD_API_BASE` | `https://api.openai.com/v1` | OpenAI 兼容接口基址，自动拼 `/chat/completions`；也接受完整 endpoint |
| `AI_CARD_MODEL` | `gpt-4o-mini` | 模型名，可换成本地模型 |
| `AI_CARD_TIMEOUT` | `30` | 单次请求超时秒数（1~120），已与分工细则统一 |
| `AI_CARD_MAX_RETRIES` | `2` | 网络层**额外**重试次数（0~5），总请求数 = 1 + 该值 |
| `AI_CARD_RETRY_BACKOFF` | `0.5` | 指数退避基数（秒）：0.5 → 1.0 → 2.0 …，设为 0 可关闭等待 |
| `AI_CARD_TEMPERATURE` | `0.3` | 采样温度 |
| `AI_CARD_STRICT` | `0` | 设为 `1/true/yes/on` 时失败**不降级**，改为抛出异常交给上层处理 |

配置值非法（非数字、越界）时会回落到安全默认值，并把提示写入 `GenerationResult.warnings`。

### Windows 设置示例

```powershell
# PowerShell（仅当前终端有效）
$env:AI_CARD_API_KEY = "你的密钥"
$env:AI_CARD_API_BASE = "https://api.openai.com/v1"
py -3.13 main.py

# 持久化（重新打开终端后生效）
setx AI_CARD_API_KEY "你的密钥"
```

```bat
:: CMD
set AI_CARD_API_KEY=你的密钥
py -3.13 main.py
```

### 不依赖付费调用

接口是 OpenAI 兼容的 Chat Completions 格式，把 `AI_CARD_API_BASE` 指向本地模型即可零成本运行：

```bash
set AI_CARD_API_BASE=http://127.0.0.1:11434/v1
set AI_CARD_MODEL=qwen2.5:7b
set AI_CARD_API_KEY=ollama
py -3.13 main.py
```

同样的格式适用于 LM Studio、vLLM、One-API 等本地/自建兼容端点。

---

## 3. 接口契约（供 B / team_integration 组装）

```python
from ai_service import AIService, generate_cards, to_card_dicts

# ① 最简：B 拿到笔记和数量后调用，返回统一卡片结构 list[Card]
cards = generate_cards(note_text, count)          # count 范围 1~50
# 或
cards = AIService().generate_cards(note_text, count)

# ② 需要知道来源 / 告警 / 请求次数时
result = AIService().generate(note_text, count)
print(result.notice())          # 多行中文提示，可直接显示在 UI
if result.degraded:             # 是否走了本地降级
    ...
cards = result.cards
result.source                   # "ai" | "local-fallback"
result.is_demo                  # 是否为固定演示数据
result.attempts / result.retries / result.repair_used

# ③ 集成层如果需要 dict 而不是 Card
rows = to_card_dicts(cards)     # [{"question":..., "answer":..., "topic":...}, ...]
```

要点：

- 成功返回 AI 卡片，失败返回**带 `[本地演示数据]` 标识**的演示卡片，两者都是 `Card` 结构，
  上层（`team_integration.py` 的统一化、`storage.py` 的 JSON v1 / CSV 导出）无需分支处理。
- 卡片字段统一为 `question` / `answer` / `topic`；`_make_card()` 兼容关键字参数和位置参数两种构造方式。
- 默认把中文提示写到 `stderr`；UI 可用 `AIService(notifier=ui.show_warning)` 接管，或传 `silent=True`。
- 输入校验由本模块兜底：空笔记、`count` 不在 1~50 会抛 `ValueError`（带中文提示）；
  笔记超过 20000 字符会截断并在 `warnings` 中提示。
- 更改环境变量后调用 `reset_default_service()`，模块级入口会重新读取配置。

---

## 4. 请求与容错流程

```
输入校验（笔记 / 数量）
   ↓
读取 API 密钥 ── 缺失 ──────────────────────────→ 明确提示 + 本地降级
   ↓
build_messages(note, count)  →  POST {base}/chat/completions
   ↓
超时 / 网络错误 / 5xx / 429 / 响应体损坏 → 有限次重试（默认 2 次，指数退避）
401/403/400 → 立即失败，不重试（避免浪费与锁号）
   ↓
parse_cards：JSON 结构 → 字段 → 类型 → 空内容 → 数量 → 重复
   ├─ 合法 → 转换为 Card 列表，source="ai"
   └─ 格式错误 → 带「错误原因 + 上次输出片段」的纠错 Prompt **重新生成一次**
                    ├─ 合法 → 成功（repair_used=True）
                    └─ 仍错误 → 明确提示 + 本地降级
```

- 请求体：`{"model", "messages", "temperature", "stream": false}`，`Authorization: Bearer <密钥>`。
- 网络重试与「重新生成一次」是两条独立且都**有限**的路径：默认极端情况下最多
  `(1 + 2) × 2 = 6` 次请求，不会无限循环。
- 认证失败提示包含「检查 `AI_CARD_API_KEY`」；超时提示包含超时秒数与重试进度；
  无网络提示包含「检查网络或服务地址」。错误详情只截取 200 字符，且不含密钥。

---

## 5. 失败处理矩阵

| 场景 | 判定 | 网络重试 | 重新生成一次 | 默认行为 | 给用户的提示要点 |
| --- | --- | --- | --- | --- | --- |
| 无 API 密钥 | `MissingAPIKeyError` | 否（0 次请求） | 否 | 降级 | 未检测到密钥，请设置 `AI_CARD_API_KEY` |
| 认证失败 401 / 403 | `AuthenticationError` | **否** | 否 | 降级 | 密钥无效或没有权限，检查密钥 |
| 请求被拒 400 等 4xx | `APIRejectedError` | **否** | 否 | 降级 | API 拒绝了请求（HTTP xxx） |
| 超时 | `AITimeoutError` | 是（≤2 次） | 否 | 降级 | 请求超时（x 秒）、重试次数 |
| 无网络 / DNS / 连接失败 | `NetworkError` | 是（≤2 次） | 否 | 降级 | 无法连接 AI 服务，检查网络/地址 |
| 429 限流 / 5xx | `UpstreamError` | 是（≤2 次） | 否 | 降级 | 限流 / 服务暂时不可用 |
| 响应体不是 JSON、缺 choices | `ResponseTransportError` | 是（≤2 次） | 否 | 降级 | 服务返回的不是合法 JSON |
| 模型内容为空 / 非法 JSON / 字段缺失 / 类型错 / 空内容 / 数量不符 / 重复 | `ResponseFormatError` | 否 | **是（恰好一次）** | 成功或降级 | 格式错误，已重新生成一次 |
| 重生成后仍不合规 | `ResponseFormatError` | 否 | 已用完 | 降级 | 重新生成一次后仍不符合约定格式 |
| 任何未预期异常 | `AIServiceError` | 否 | 否 | 降级 | 发生未预期的错误（带异常类名） |

`AI_CARD_STRICT=1` 或 `generate(..., strict=True)` 时，上表所有「降级」改为抛出对应异常，
由上层决定如何处理，且不返回演示卡片。

---

## 6. 本地降级与局限（重要）

方案要求保留本地降级，避免无密钥、无网络或服务异常时整个程序不可用：

- 降级返回的仍是 `Card` 列表，但 `source = "local-fallback"`、`is_demo = True`、`degraded = True`。
- 每张卡片的 `question` 和 `topic` 都带 **`[本地演示数据]`** 前缀，与真实 AI 卡片单独区分；
  `GenerationResult.warnings` 和终端提示也会明确说明降级。
- 内置固定样例只有 3 张 Python 基础卡片，数量更大时循环填充并追加「重复样例」提示。

**局限（程序会原样提示给用户）**：这些卡片是**程序内置的固定样例，并非 AI 依据你的笔记生成**，
内容与笔记可能无关、知识覆盖有限，不能代表真实学习效果；仅用于离线演示、保证流程不中断。
请配置有效密钥并确认网络/服务地址后重新生成。

---

## 7. 离线测试

```bash
py -3.13 -m unittest discover -s tests -v
# 或 python -m unittest discover -s tests -v
```

`tests/test_ai_service.py` 共 49 项，HTTP 层全部由 `unittest.mock` 打桩（`FakeResponse`、
`HTTPError`、`URLError`、`TimeoutError`），退避等待也被 patch，因此整套测试约 0.03 秒完成。

| 分组 | 覆盖内容 |
| --- | --- |
| 正常响应 | 合法 JSON → 统一 `Card` 结构、代码块/多余文字容错、顶层数组兼容、Prompt 内容、密钥与端点、模块级入口 |
| 超时 | `TimeoutError` / `socket.timeout` / `URLError(timeout)`、有限重试、退避、重试后成功、超时提示 |
| 认证失败 | 401 / 403 不重试且提示密钥问题、密钥不泄漏到提示、strict 模式抛异常 |
| 畸形响应 | 11 类畸形输出、重新生成**恰好一次**、纠错 Prompt 含错误原因与原文片段、二次仍错降级 |
| 无密钥 / 无网络 | 零请求降级、连接失败有限重试后降级、明确中文提示 |
| 降级 | 演示数据标识、`is_demo`、局限说明、数量循环填充提示、所有失败路径均可降级 |
| 配置与校验 | 全部环境变量、`.env` 优先级、非法数值回落、非法 `count`/空笔记/超长笔记 |
| 离线自检 | `--self-check` 不联网、`--show-prompt` 输出完整 Prompt |

---

### 7.1 按功能点逐项验收（一条命令）

```bash
python feature_check.py
```

`feature_check.py` 把任务卡的功能要求拆成 **11 个检查项**，每项打印「触发方式 → 实测结果 → PASS/FAIL」，
末尾给出总计，退出码 0 表示全部通过。全部用内存 mock 触发，真实 `urlopen` 调用为 0：

| # | 功能点 | 触发方式 |
| --- | --- | --- |
| 1 | Prompt 依据笔记生成指定数量、要求严格 JSON | `build_messages(笔记, 3)` |
| 2 | API 密钥与配置从环境变量读取 | `AI_CARD_API_KEY` / `TIMEOUT` / `MAX_RETRIES` |
| 3 | 合法响应转换为统一卡片结构 | mock 返回合法 `cards` JSON |
| 4 | 请求超时 + 有限次重试 + 失败提示 | mock 持续抛 `TimeoutError` |
| 5 | 认证失败 + 失败提示 | mock 返回 HTTP 401 |
| 6 | 无网络 + 失败提示 | mock 抛 `URLError` |
| 7 | 格式错误按方案重新生成一次 | 首次畸形二次合法；再测两次畸形 |
| 8 | JSON 字段/类型/空内容/数量/重复校验 | 8 类畸形输出喂给 `parse_cards` |
| 9 | 本地降级 + 固定演示数据标识 + 局限提示 | 清空 API 密钥 |
| 10 | 各失败场景均有明确中文提示 | 无密钥/无网络/超时/认证失败/错误返回 |
| 11 | 不依赖付费调用 | 拦截真实 `urlopen` 并计数 |

原 D 的边界用例为 49 项；`python -m unittest discover -s tests -v` 现在同时运行新增集成与验收工具测试（合计 84 项）；
功能验收（11 项）用 `python feature_check.py`；4 场景演示用 `python ai_service.py --self-check`。
三者定位不同，可按需选用。

### 7.2 真实环境里怎么手动触发每个功能

离线清单验证的是逻辑；真实链路可在配好环境后这样触发（Windows PowerShell 示例）：

| 想测的功能 | 怎么触发 | 应该看到 |
| --- | --- | --- |
| 正常生成 | `$env:AI_CARD_API_KEY="你的密钥"`，`python main.py` → 菜单 1 导入笔记、数量 2 | 卡片与笔记相关，**不带** `[本地演示数据]` |
| 无密钥 | 不设 `AI_CARD_API_KEY`（新开终端） | 0 次请求，提示未检测到密钥 + 降级 |
| 无网络 | `$env:AI_CARD_API_BASE="http://127.0.0.1:9/v1"`，或断网后重试 | 有限重试后提示「无法连接 AI 服务」 |
| 超时 | `$env:AI_CARD_TIMEOUT="1"`、`$env:AI_CARD_MAX_RETRIES="1"` | 重试进度提示，2 次请求后停止 |
| 认证失败 | `$env:AI_CARD_API_KEY="wrong-key"` | 提示密钥无效，**不重试** |
| 畸形响应 / 重新生成一次 | 真实 API 不易稳定复现，用 `feature_check.py` 第 7 项或单测 | 首次畸形 → 重生成一次 → 成功或降级 |
| 本地降级与标识 | 触发上面任一失败 | 题目/主题带 `[本地演示数据]`、提示局限 |
| 零成本真实链路 | `$env:AI_CARD_API_BASE="http://127.0.0.1:11434/v1"` 指向本地 Ollama | `source=ai`，不产生费用 |

任何时候想看一次调用的完整内部状态：

```bash
python -c "import ai_service as s; r=s.generate('列表可变，元组不可变',2); print(r.notice()); print('source=',r.source,'degraded=',r.degraded,'attempts=',r.attempts,'retries=',r.retries,'repair_used=',r.repair_used,'error=',r.error)"
```

`source=ai` 表示真实生成；`source=local-fallback` 表示降级；`attempts/retries` 看有限重试是否生效；
`repair_used` 看是否用过纠错重生成；`error` 给出降级原因。若只想看原始异常，用
`s.AIService(strict=True).generate_cards('笔记', 2)`。

---

## 8. 集成注意事项

1. 若 `contracts.Card` 除 `question/answer/topic` 外还有**必填**字段，`_make_card()` 会报
   「无法把合法响应转换为统一卡片结构」并降级；此时按项目实际结构补充默认值即可。
2. 若 `team_integration.py` 期望的是 `dict` 而非 `Card`，直接对结果调用 `to_card_dicts()`。
3. 本次补齐版本的 `--demo` 由 `main.py` 显式使用无密钥配置调用本模块的固定降级样例，
   不读取真实密钥、不联网；无需 `demo_services.py`。固定题库仅 3 张，较大数量循环填充并警告。
4. 原始 D 交付的验证均为离线 mock。本次新增真实接口与三组笔记检查，结果见
   `evidence/live_results.json` 和 E 验收报告；不能将原有 mock 测试计为真实 API 质量证据。
