"""学习卡片命令行入口；本次补齐的 ABC 最小实现。"""
import argparse
from pathlib import Path
from ai_service import AIService, AIConfig, AIServiceError
from card_engine import shuffled, score
import storage


class Cancelled(Exception):
    pass


class Application:
    def __init__(self, service=None, *, demo=False, input_fn=input, output=print):
        self.input = input_fn
        self.output = output
        self.cards = []
        self.wrong_cards = []
        self.note = ""
        self.demo = demo
        self.service = service or AIService(
            config=AIConfig(api_key=None) if demo else None, notifier=output)

    def ask(self, prompt):
        value = self.input(prompt).strip()
        if value == ".cancel":
            raise Cancelled()
        return value

    def number(self, prompt, low, high, default=None):
        while True:
            raw = self.ask(prompt)
            if not raw and default is not None:
                return default
            try:
                value = int(raw)
                if low <= value <= high:
                    return value
            except ValueError:
                pass
            self.output(f"请输入 {low} 到 {high} 的整数，或 .cancel 返回")

    def generate(self, again=False):
        if again:
            if not self.note:
                self.output("没有本次生成的原始笔记，请先用菜单 1 输入")
                return
            note = self.note
        else:
            mode = self.number("输入方式 1 粘贴 / 2 文件：", 1, 2)
            if mode == 2:
                note = storage.read_notes(self.ask("笔记路径："))
            else:
                self.output("粘贴笔记，单独输入 .end 结束，.cancel 取消")
                lines = []
                while True:
                    line = self.ask("笔记> ")
                    if line == ".end":
                        break
                    lines.append(line)
                note = "\n".join(lines)
        if not note.strip():
            raise ValueError("笔记内容为空")
        count = self.number("数量 1—50（回车默认 10）：", 1, 50, 10)
        self.output("正在生成，请等待……")
        result = self.service.generate(note, count)
        self.cards = list(result.cards)
        self.note = note
        self.wrong_cards = []
        self.output(result.notice())

    def browse(self):
        for index, card in enumerate(self.cards, 1):
            self.output(f"{index}. [{card.topic}] {card.question}\n   答案：{card.answer}")

    def quiz(self, retry=False):
        pool = self.wrong_cards if retry else self.cards
        if not pool:
            self.output("没有错题" if retry else "卡组为空")
            return
        if retry:
            for card in pool:
                self.output(f"错题：{card.question}")
            if self.number("1 重测 / 0 返回：", 0, 1) == 0:
                return
        answered, answers = [], []
        try:
            for card in shuffled(pool):
                self.output(card.question)
                while True:
                    action = self.ask("a 看答案 / q 结束本轮：").lower()
                    if action == "q":
                        raise Cancelled()
                    if action == "a":
                        break
                    self.output("请输入 a 或 q")
                self.output("答案：" + card.answer)
                value = self.ask("1 答对 / 2 答错 / q 结束：")
                while value not in {"1", "2", "q"}:
                    value = self.ask("请输入 1、2 或 q：")
                if value == "q":
                    raise Cancelled()
                answered.append(card)
                answers.append(value == "1")
        except (Cancelled, EOFError, KeyboardInterrupt):
            self.output("本轮提前结束，保留未答题目的原有错题记录")
        result = score(answered, answers)
        self.wrong_cards = [c for c in self.wrong_cards if c not in answered]
        self.wrong_cards.extend(c for c in result.wrong_cards if c not in self.wrong_cards)
        self.output(f"本轮 {result.correct}/{result.total}，正确率 {result.percentage:.0f}%，错题 {len(self.wrong_cards)} 张")

    def write(self, csv=False):
        path = self.ask("CSV 导出路径：" if csv else "JSON 保存路径：")
        overwrite = Path(path).exists()
        if overwrite and self.ask("文件已存在，输入 y 确认覆盖：").lower() != "y":
            self.output("已取消，原文件未改变")
            return
        operation = storage.export_csv if csv else storage.save_cards
        operation(path, self.cards, overwrite=overwrite)
        self.output("已写入：" + path)

    def run(self):
        self.output("学习卡片生成器" + (" [离线演示：固定样例，与笔记无关]" if self.demo else " [正式模式]"))
        while True:
            try:
                self.output("\n1 输入生成  2 浏览  3 删除  4 重新生成  5 自测\n6 错题回顾  7 保存JSON  8 载入JSON  9 导出CSV  0 退出")
                action = self.ask("选择：")
                if action == "0":
                    self.output("已退出。原始笔记和错题不会持久保存。")
                    return
                if action in {"2", "3", "5", "7", "9"} and not self.cards:
                    self.output("卡组为空，请先生成或载入")
                    continue
                if action == "1":
                    self.generate()
                elif action == "2":
                    self.browse()
                elif action == "3":
                    self.browse()
                    index = self.number("删除编号：", 1, len(self.cards)) - 1
                    if self.ask("输入 y 确认删除：").lower() == "y":
                        self.cards.pop(index)
                        self.wrong_cards = [c for c in self.wrong_cards if c in self.cards]
                        self.output("已删除")
                elif action == "4":
                    self.generate(again=True)
                elif action == "5":
                    self.quiz()
                elif action == "6":
                    self.quiz(retry=True)
                elif action == "7":
                    self.write()
                elif action == "8":
                    cards = storage.load_cards(self.ask("JSON 路径："))
                    self.cards, self.note, self.wrong_cards = cards, "", []
                    self.output(f"已载入 {len(cards)} 张，原始笔记和错题已清空")
                elif action == "9":
                    self.write(csv=True)
                else:
                    self.output("请选择 0—9")
            except Cancelled:
                self.output("已取消，返回菜单")
            except (OSError, ValueError, UnicodeError, AIServiceError) as exc:
                self.output(f"操作失败：{exc}。原有卡组和文件未因本次失败改变。")
            except (EOFError, KeyboardInterrupt):
                self.output("\n已退出，未自动保存。")
                return


def main():
    parser = argparse.ArgumentParser(description="AI 学习卡片生成器")
    parser.add_argument("--demo", action="store_true", help="固定样例，绝不调用网络")
    args = parser.parse_args()
    Application(demo=args.demo).run()


if __name__ == "__main__":
    main()
