# AI 学习卡片生成器

把课程笔记转换为问答卡片，支持浏览、删除、自评测验、错题回顾及 JSON/CSV 文件操作。本目录是完整可运行项目，所有命令均在本目录执行。



## 安装和运行

推荐 Python 3.13。应用和测试只使用标准库，不需要 pip install。Windows 安装好 Python 后，在 PowerShell 切换到含 `main.py` 的目录：

```powershell
py -3.13 --version
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -X utf8 main.py --demo
```

Linux/macOS 可用 `python3.13 -m venv .venv`，后续解释器为 `.venv/bin/python`。若 `py -3.13` 找不到版本，先安装 Python 3.13，或用已安装的 3.13 解释器完整路径替代；不要把默认 `python` 版本当作已验证的 3.13。

`--demo` 不联网，返回明确标识的固定 Python 样例。固定题库仅 3 张，较大数量会重复并警告，不能用于评估生成质量。

当前演示模式复用本地降级路径，因此出现“未检测到 API 密钥”“切换为本地降级数据”属于预期提示，不表示需要先购买或配置 API 才能演示。

## 配置真实模型

复制 `.env.ai.example` 为 `.env`，填写以下值，然后移除启动命令中的 `--demo`：

```text
AI_CARD_API_KEY=填写你自己的密钥
AI_CARD_API_BASE=https://api.deepseek.com
AI_CARD_MODEL=deepseek-flash
AI_CARD_TIMEOUT=30
AI_CARD_MAX_RETRIES=2
```

```powershell
.\.venv\Scripts\python.exe -X utf8 main.py
```

从当前工作目录读取 `.env`，进程环境变量优先。密钥不包含在交付包中。正式模式发送笔记到配置的模型服务，调用可能计费；只输入你有权发送的笔记。无密钥、认证或网络失败时，默认返回带 `[本地演示数据]` 的固定卡片并说明原因。若不接受降级，可设 `AI_CARD_STRICT=1`，失败时返回菜单并保留旧卡组。

30 秒是单次请求超时，不是整个生成操作上限。默认网络额外重试 2 次，格式错误会再生成一次；两条路径组合最多 6 次请求。详细配置见 `README_AI.md`。

## 菜单操作

| 菜单 | 用法 |
| --- | --- |
| 1 输入生成 | 选 1 粘贴，单独输入 `.end` 结束；选 2 输入 UTF-8 `.txt` / `.md` 路径。数量 1—50，回车默认 10。 |
| 2 浏览 | 显示问题、答案和主题。 |
| 3 删除 | 输入编号，再输入 y 确认；同步移除相关错题。 |
| 4 重新生成 | 使用当前会话的原始笔记，重新选择数量；成功后清空旧错题。 |
| 5 自测 | 随机顺序；a 查看答案，1 自评答对，2 自评答错，q 提前结束。 |
| 6 错题回顾 | 显示错题，输入 1 重测，0 返回；答对后从错题中移除。 |
| 7 保存 JSON | 输入保存路径；已有文件需输入 y 才覆盖。 |
| 8 载入 JSON | 全部校验通过后替换当前卡组，同时清空旧笔记及错题。 |
| 9 导出 CSV | UTF-8 BOM 编码，供 Excel 查看，不支持重新载入 CSV。 |
| 0 退出 | 不自动保存，请先使用菜单 7。 |

输入 `.cancel` 可取消当前操作并返回菜单。自测提前退出只统计已自评题目，未答题的原有错题继续保留。空卡组会提示先生成或载入。

## 五分钟离线演示

1. 用 `--demo` 启动；菜单 1 → 2 → `examples/python_notes.txt` → 数量 2。
2. 菜单 2 浏览；菜单 5 自测，对两题分别输入 a、1 和 a、2，得到 1/2、50%、1 张错题。
3. 菜单 6 → 1 → a → 1，错题清零。
4. 菜单 7 保存为 `cards.json`；菜单 9 导出为 `cards.csv`。
5. 菜单 0 退出；重新启动，菜单 8 输入 `cards.json`，再用菜单 2 检查。

## 数据格式与限制

JSON 格式为 `{"version":1,"cards":[{"question":"问题","answer":"答案","topic":"主题"}]}`。每张卡片三个字段均为非空字符串，各不超过 2000 字符。中文及空格路径可用，目标文件夹需要事先存在。保存使用同目录临时文件及原子提交；存储介质必须支持硬链接以安全创建新文件，若不支持会报错，不会退回不安全的写入。

JSON 只保存卡片，不保存分数、错题、原始笔记或 API 来源元数据；演示卡片的文字标识会保留。载入后菜单 4 无原始笔记可用，请重新使用菜单 1。笔记超过 20000 字符时 D 服务截断并警告。CSV 对公式前缀加单引号防止表格软件执行，JSON 保留原文。

## 测试与验收证据

```powershell
.\.venv\Scripts\python.exe -X utf8 tools/run_checks.py
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -X utf8 feature_check.py
.\.venv\Scripts\python.exe -X utf8 ai_service.py --self-check
```

`tools/run_checks.py` 运行全部离线测试并更新 `evidence/offline_results.json` 和文本日志；网络请求被拦截。CI 使用 Python 3.13 执行离线回归，不设置真实密钥。工作区没有远程仓库，因此仅交付 CI 配置，不声称线上绿色。

以下命令会真实调用模型，最小验证成功后对三组笔记各生成 5 张，覆盖旧的真实验收结果：

```powershell
.\.venv\Scripts\python.exe -X utf8 tools/check_live.py
```

原始输出保存在 `evidence/live_results.json`；三组共15张卡片已逐张对照笔记复核，见 `docs/quality_review.json`。结构测试与语义复核分别记录。

## 常见问题

- **显示的卡片与笔记无关？** 检查是否开启 `--demo` 或发生降级，查看来源提示。
- **中文乱码？** 使用 UTF-8 文件；运行命令保留 `-X utf8`，并使用支持中文的终端字体。
- **认证失败或模型不可用？** 检查 `.env` 的密钥、服务地址和模型名，不要将实际密钥截图分享。
- **无法读写文件？** 检查路径、UTF-8 编码、目录是否存在、权限和文件占用；失败不替换旧卡组。
- **退出后错题没了？** 当前版本错题仅保存在会话中，JSON 不保存复习状态。
- **分数是否自动判断？** 不是；用户查看答案后自评，系统据此计分。

## 交付和个人贡献

`docs/贡献与PR说明.txt` 记录原有内容与本次新增内容、建议 PR 文案及本人署名边界。Word 报告汇总测试、质量检查、缺陷及证据位置。

2026-11-12 已完成完整流程复核并捕获 11 张真实控制台窗口截图，位于 `evidence/screenshots/`，索引为其中的 `index.json`。流程由脚本驱动现有程序，截图是实际窗口捕获，不是日志重绘。详细结果见 `docs/复核与截图记录.txt`。
