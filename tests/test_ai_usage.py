"""AI 使用台账与月度额度统计测试。"""
import time
from pathlib import Path

from core.ai_usage import AIUsageStore, month_start_epoch


def test_records_usage_summary_and_delete(tmp_path: Path):
    store = AIUsageStore(tmp_path / "runtime" / "ai" / "usage.db")
    first = store.record(
        "editor1",
        teacher="张三",
        model="openai/gpt-6-luna",
        prompt_tokens=100,
        completion_tokens=50,
        duration_ms=1200,
    )
    store.record(
        "editor1",
        teacher="李四",
        model="openai/gpt-6-luna",
        status="failed",
        error="timeout",
        duration_ms=900,
    )
    store.record("editor2", teacher="张三", model="openai/gpt-6-luna")

    assert first["total_tokens"] == 150
    assert store.count_for_user("editor1") == 2
    assert store.count_for_user("EDITOR1") == 2
    summary = store.summary_by_user()
    assert summary["editor1"]["requests"] == 2
    assert summary["editor1"]["success"] == 1
    assert summary["editor1"]["failed"] == 1
    assert summary["editor1"]["total_tokens"] == 150
    recent = store.list_recent()
    assert len(recent) == 3
    assert recent[0]["username"] == "editor2"

    assert store.delete_for_user("editor1") == 2
    assert store.count_for_user("editor1") == 0
    assert store.count_for_user("editor2") == 1


def test_month_start_uses_china_calendar_month():
    # 2026-01-31 16:30 UTC = 2026-02-01 00:30 in China.
    epoch = 1769877000.0
    start = month_start_epoch(epoch)
    assert time.strftime("%Y-%m-%d %H:%M", time.gmtime(start)) == "2026-01-31 16:00"
