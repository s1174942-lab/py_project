"""显式执行才联网。最小连通验证成功后，三组笔记各生成五张。"""
import json
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ai_service import AIConfig, AIService, AIServiceError, to_card_dicts


def main():
    config = replace(AIConfig.from_env(dotenv_path=ROOT / ".env"), max_retries=0, strict=True)
    report = {
        "time": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "base_url": config.base_url, "model": config.model,
        "mode": "real-api", "network_retries": 0, "samples": [],
    }
    service = AIService(config=config, silent=True)
    destination = ROOT / "evidence" / "live_results.json"
    destination.parent.mkdir(exist_ok=True)
    try:
        result = service.generate("列表是可变序列。元组是不可变序列。", 1)
        report["connectivity"] = {"status": "PASS", "attempts": result.attempts, "source": result.source}
        for name in ("python", "database", "network"):
            note = (ROOT / "examples" / (name + "_notes.txt")).read_text(encoding="utf-8")
            result = service.generate(note, 5)
            report["samples"].append({"name": name, "source": result.source,
                "attempts": result.attempts, "repair_used": result.repair_used,
                "warnings": result.warnings, "cards": to_card_dicts(result.cards)})
        report["status"] = "GENERATED_REQUIRES_SEMANTIC_REVIEW"
    except AIServiceError as exc:
        report["status"] = "BLOCKED"
        report["error_type"] = type(exc).__name__
        report["error"] = exc.user_message.replace(config.api_key or "<no-key>", "[REDACTED]")
        report["attempts_on_failure"] = getattr(exc, "attempts", 0)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("真实接口验收：" + report["status"])
    if "error" in report:
        print(report["error"])
    print("结果：evidence/live_results.json；未记录密钥")
    return 0 if report["status"] != "BLOCKED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
