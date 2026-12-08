from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

from agent.core.audit_logger import (
    format_resource_delta_text,
    read_top_resources,
    render_html_report,
    save_audit_jpeg,
)
from agent.core.notifier import send_webhook_notification
from agent.core.runtime_state import SESSION
from agent.core.ui_guards import get_controller

logger = logging.getLogger(__name__)


def _audit_directory() -> Path:
    directory = Path("runtime") / "audit" / SESSION.run_id
    job = os.environ.get("LEITING_JOB_ID")
    return directory / job if job else directory


def save_bgr_screenshot(image: Any, out_path: Path) -> Path | None:
    """将 MaaFramework 返回的 BGR numpy 图像保存为 PNG。"""
    if image is None:
        return None
    try:
        rgb = image[:, :, ::-1]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(rgb).save(out_path)
        return out_path
    except Exception as exc:  # pragma: no cover - 仅运行时容错
        logger.warning("保存告警截图失败：%s", exc)
        return None


def capture_task_evidence_image(
    controller: Any,
    task_name: str,
    tag: str = "evidence",
) -> str:
    """在自定义动作关键节点拍摄一张轻量 JPEG 审计证据图，返回相对路径字符串。"""
    if controller is None:
        return ""
    try:
        controller.post_screencap().wait()
        img = getattr(controller, "cached_image", None)
        if img is None:
            return ""
        safe_task = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in task_name)
        stamp = datetime.now().strftime("%H%M%S")
        rel = _audit_directory() / f"{safe_task}_{tag}_{stamp}.jpg"
        saved = save_audit_jpeg(img, rel)
        return saved.as_posix() if saved is not None else ""
    except Exception as exc:  # pragma: no cover
        logger.debug("保存任务证据截图失败 (%s): %s", task_name, exc)
        return ""


try:
    from maa.agent.agent_server import AgentServer
    from maa.context import Context
    from maa.custom_action import CustomAction

    @AgentServer.custom_action("LtSessionInitAction")
    class LtSessionInitAction(CustomAction):
        """写入本次运行的全局配置（VIP免广告、钻石总预算、Webhook），保留当前钻石支出账本。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            vip_no_ads = param.get("vip_no_ads")
            diamond_budget = param.get("diamond_budget")
            diamond_budget_cap = param.get("diamond_budget_cap")
            webhook_url = param.get("webhook_url")
            combat_mode = param.get("combat_mode")
            cfg = SESSION.update_config(
                vip_no_ads=vip_no_ads,
                diamond_budget=diamond_budget,
                diamond_budget_cap=diamond_budget_cap,
                webhook_url=webhook_url,
                combat_mode=combat_mode,
            )
            logger.info(
                "会话全局配置已更新：vip_no_ads=%s diamond_budget=%d combat_mode=%s webhook=%s",
                cfg.vip_no_ads,
                cfg.diamond_budget,
                cfg.combat_mode,
                bool(cfg.webhook_url),
            )
            return True

    @AgentServer.custom_action("LtTaskParamAction")
    class LtTaskParamAction(CustomAction):
        """将单个 MFAAvalonia 任务选项的参数安全合并到对应任务的参数缓冲区，避免多选项 pipeline_override 相互覆盖。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            task_key = str(param.get("task", "")).strip()
            extra = {k: v for k, v in param.items() if k != "task"}
            if task_key and extra:
                SESSION.set_task_params(task_key, extra)
            return True

    @AgentServer.custom_action("LtLoginQrAlertAction")
    class LtLoginQrAlertAction(CustomAction):
        """检测到需要重新扫码登录时，保存二维码截图并通过 Webhook 发送提醒。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            save_dir = Path(param.get("save_dir", "runtime/alerts"))
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            saved_path: Path | None = None

            controller = get_controller(context) if getattr(context, "tasker", None) is not None else None
            if controller is not None:
                job = controller.post_screencap()
                job.wait()
                image = getattr(controller, "cached_image", None)
                saved_path = save_bgr_screenshot(image, save_dir / f"login_qr_{stamp}.png")

            msg = (
                f"检测到《雷霆战机：集结》登录状态已过期，请在 MuMu 模拟器中使用手机微信扫码登录。"
                f"（截图：{saved_path if saved_path else '未保存'}）"
            )
            SESSION.record_task("startup_and_home", "warning", msg)
            SESSION.add_note(msg)
            send_webhook_notification(
                SESSION.config.webhook_url,
                "雷霆战机助手：需要手机扫码登录",
                msg,
            )
            logger.warning(msg)
            return True

    @AgentServer.custom_action("LtSessionReportAction")
    class LtSessionReportAction(CustomAction):
        """记录单模块前后截图、资源变化与实效审计，或在末尾生成 JSON + HTML 图文战报并推送 Webhook。"""

        def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
            param = json.loads(argv.custom_action_param or "{}") or {}
            event = str(param.get("event", "task_completed"))
            task_name = str(param.get("task_name", "unknown"))
            label = str(param.get("label", ""))
            message = str(param.get("message", ""))

            controller = get_controller(context) if getattr(context, "tasker", None) is not None else None

            if event == "task_started":
                image = None
                res_dict: dict[str, int | None] | None = None
                img_rel = ""
                if controller is not None:
                    controller.post_screencap().wait()
                    image = getattr(controller, "cached_image", None)
                    snap = read_top_resources(context, image)
                    if snap.has_any():
                        res_dict = snap.to_dict()
                    safe_task = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in task_name)
                    rel = _audit_directory() / f"{safe_task}_before.jpg"
                    saved = save_audit_jpeg(image, rel)
                    img_rel = saved.as_posix() if saved is not None else ""
                SESSION.start_task(
                    task_name,
                    label=label or task_name,
                    resources=res_dict,
                    before_image=img_rel,
                )
                res_line = format_resource_delta_text(None, res_dict)
                logger.info(
                    "[任务开始] %s (%s)%s",
                    label or task_name,
                    task_name,
                    f" | {res_line}" if res_line else "",
                )
                return True

            if event == "flush_summary":
                report_path = Path(param.get("report_path", "runtime/last_report.json"))
                html_path = Path(param.get("html_path", str(report_path.with_suffix(".html"))))
                # 将中途超时/中断未到达收尾节点的任务诚实标记为 failed，绝不残留 running 掩盖问题
                for rec in list(SESSION.task_results.values()):
                    if rec.status == "running":
                        SESSION.record_task(
                            rec.task_name,
                            "failed",
                            rec.message or "任务执行中途超时/被遮挡中断，未能完成收尾（请核查 debug/on_error 截图）",
                        )
                # 尝试在战报收尾前刷新一次当前顶部资源快照
                if controller is not None:
                    controller.post_screencap().wait()
                    snap = read_top_resources(context, getattr(controller, "cached_image", None))
                    if snap.has_any():
                        SESSION.resources_after = snap.to_dict()
                saved = SESSION.save_report(report_path)
                summary = SESSION.build_summary_dict()
                saved_html = render_html_report(summary, html_path)
                markdown = SESSION.format_markdown_summary()
                sent = send_webhook_notification(
                    SESSION.config.webhook_url,
                    "雷霆战机每日自动化战报",
                    markdown,
                )
                overall_res = format_resource_delta_text(
                    summary.get("resources_before"),
                    summary.get("resources_after"),
                )
                logger.info(
                    "[实效总战报] JSON=%s | 图文HTML=%s | 扣钻=%d/%d | %s | webhook=%s",
                    saved,
                    saved_html,
                    summary["diamonds_spent"],
                    summary["config"]["diamond_budget"],
                    overall_res or "资源未采样",
                    sent,
                )
                return True

            status_map = {
                "task_completed": "completed",
                "task_incomplete": "incomplete",
                "task_warning": "warning",
                "task_failed": "failed",
                "task_skipped": "skipped",
            }
            status = status_map.get(event, "warning")
            evidence_keys={"configure_boss_rewards":"分站三格及主UP已复核","daily_equipment_growth":"快速进阶检查","daily_rotating_events":"惊雷入阵",
                           "sweep_advance_materials":"各星库存","sweep_boss_quote":"BOSS回执"}
            if event=="task_completed" and task_name in evidence_keys:
                record=SESSION.task_results.get(task_name)
                if not record or evidence_keys[task_name] not in record.metrics:
                    status="incomplete"
                    message="未收到模块实机回执"
            if task_name == "sweep_hero_and_levels" and status == "completed":
                record = SESSION.task_results.get(task_name)
                if not record or record.status == "running":
                    status = "incomplete"
                    message = "扫荡流程结束前未确认遍历结果"
            if task_name == "daily_treasure_hunt" and status == "completed":
                record = SESSION.task_results.get(task_name)
                missing = [k for k in ("免费宝箱", "免费转盘") if not record or k not in record.metrics]
                if missing:
                    SESSION.update_task_evidence(task_name, metrics={k: "可领状态未核实" for k in missing})
                    message = "、".join(missing) + "缺少免费次数或奖励回执"
                    status = "incomplete"

            res_after: dict[str, int | None] | None = None
            after_rel = ""
            if controller is not None:
                controller.post_screencap().wait()
                image = getattr(controller, "cached_image", None)
                snap = read_top_resources(context, image)
                if snap.has_any():
                    res_after = snap.to_dict()
                safe_task = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in task_name)
                rel = _audit_directory() / f"{safe_task}_after.jpg"
                saved = save_audit_jpeg(image, rel)
                after_rel = saved.as_posix() if saved is not None else ""

            rec = SESSION.record_task(
                task_name,
                status,
                message,
                label=label,
                resources_after=res_after,
                after_image=after_rel,
                preserve_more_specific=(event == "task_completed"),
            )
            res_delta = format_resource_delta_text(rec.resources_before, rec.resources_after)
            metrics_txt = (
                " | " + ", ".join(f"{k}={v}" for k, v in rec.metrics.items())
                if rec.metrics
                else ""
            )
            elapsed_txt = f" | 耗时 {rec.elapsed_seconds:.1f}s" if rec.elapsed_seconds is not None else ""
            logger.info(
                "[实效审计] %s | 状态=%s%s%s%s%s",
                rec.label or task_name,
                rec.status,
                elapsed_txt,
                metrics_txt,
                f" | {res_delta}" if res_delta else "",
                f" | {rec.message}" if rec.message else "",
            )
            return True

except ImportError:  # pragma: no cover
    LtSessionInitAction = None  # type: ignore[assignment]
    LtTaskParamAction = None  # type: ignore[assignment]
    LtLoginQrAlertAction = None  # type: ignore[assignment]
    LtSessionReportAction = None  # type: ignore[assignment]
