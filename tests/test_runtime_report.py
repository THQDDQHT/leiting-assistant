from pathlib import Path

from agent.core.notifier import build_webhook_payload
from agent.core.runtime_state import RuntimeSession


def test_runtime_session_report_and_webhook_payloads(tmp_path: Path):
    session = RuntimeSession()
    session.update_config(vip_no_ads=True, diamond_budget=1000, webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo")
    session.record_spend("stamina", 50, "第1次体力")
    session.record_task("daily_shop_explore", "completed")
    session.record_task("challenge_cruise", "incomplete", "前置 BOSS 未过")

    saved = session.save_report(tmp_path / "last_report.json")
    assert saved.exists()
    md = session.format_markdown_summary()
    assert "50" in md and "1000" in md
    assert "daily_shop_explore" in md
    assert "challenge_cruise" in md

    wx = build_webhook_payload("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", "标题", md)
    assert wx["msgtype"] == "markdown"
    fs = build_webhook_payload("https://open.feishu.cn/open-apis/bot/v2/hook/x", "标题", md)
    assert fs["msg_type"] == "text"
    dt = build_webhook_payload("https://oapi.dingtalk.com/robot/send?access_token=x", "标题", md)
    assert dt["msgtype"] == "markdown"
