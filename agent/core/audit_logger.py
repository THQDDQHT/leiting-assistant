from __future__ import annotations

import html
import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from agent.core.ocr_utils import extract_integers

logger = logging.getLogger(__name__)

# 首页与常规子界面顶部资源栏坐标（720x1280 实测：01_home_clean_720x1280.png）
TOP_STAMINA_ROI = [40, 8, 175, 50]
TOP_GOLD_ROI = [230, 8, 165, 50]
TOP_DIAMOND_ROI = [415, 8, 160, 50]

STATUS_BADGE_MAP: dict[str, tuple[str, str]] = {
    "completed": ("已执行", "#16a34a"),
    "skipped": ("已跳过/无可用次数", "#64748b"),
    "incomplete": ("部分完成", "#d97706"),
    "warning": ("告警", "#ea580c"),
    "failed": ("失败", "#dc2626"),
    "running": ("执行中", "#2563eb"),
}


@dataclass(frozen=True)
class ResourceSnapshot:
    stamina: int | None = None
    stamina_cap: int | None = None
    gold: int | None = None
    diamonds: int | None = None

    def to_dict(self) -> dict[str, int | None]:
        return asdict(self)

    def has_any(self) -> bool:
        return (
            self.stamina is not None
            or self.gold is not None
            or self.diamonds is not None
        )


def parse_stamina_text(text: str) -> tuple[int | None, int | None]:
    """解析顶部体力栏形如 `270/120`、`120 / 120` 的数值（自动忽略倒计时冒号前缀如 `04:37 32/120`）。"""
    if not text:
        return None, None
    # 先剥离形如 04:37 的倒计时，再匹配 X/Y
    cleaned = re.sub(r"\d{1,2}\s*[:：]\s*\d{2}", " ", text)
    cleaned = re.sub(r"\s*[/／]\s*", "/", cleaned)
    match = re.search(r"(\d{1,4})/(\d{2,4})", cleaned)
    if not match:
        return None, None
    cur = int(match.group(1))
    cap = int(match.group(2))
    # 体力上限通常在 60~400 之间，用于排除战斗得分/关卡日期等误识别
    if cap < 40 or cap > 600 or cur > 99999:
        return None, None
    return cur, cap


def read_top_resources(context: Any, image: Any) -> ResourceSnapshot:
    """从顶部状态栏读取当前体力、金币与钻石；非标准界面安全返回空快照。"""
    if image is None or context is None:
        return ResourceSnapshot()
    try:
        from agent.recognitions.diamond_price_reco import ocr_region_texts

        st_texts, _ = ocr_region_texts(context, image, TOP_STAMINA_ROI)
        # 逐框查找含「/」的体力数字框，避免与旁边体力恢复倒计时（如 04:37）拼成 3732/120
        stamina: int | None = None
        cap: int | None = None
        for tok in st_texts:
            if "/" in tok or "／" in tok:
                stamina, cap = parse_stamina_text(tok)
                if stamina is not None:
                    break
        if stamina is None:
            stamina, cap = parse_stamina_text(" ".join(st_texts))
        if stamina is None:
            return ResourceSnapshot()

        gold_texts, _ = ocr_region_texts(context, image, TOP_GOLD_ROI)
        gold_nums = extract_integers("".join(gold_texts))
        gold = gold_nums[0] if gold_nums else None

        dia_texts, _ = ocr_region_texts(context, image, TOP_DIAMOND_ROI)
        dia_nums = extract_integers("".join(dia_texts))
        diamonds = dia_nums[0] if dia_nums else None

        return ResourceSnapshot(
            stamina=stamina,
            stamina_cap=cap,
            gold=gold,
            diamonds=diamonds,
        )
    except Exception as exc:  # pragma: no cover - 运行时容错
        logger.debug("读取顶部资源栏失败：%s", exc)
        return ResourceSnapshot()


def compute_resource_delta(
    before: dict[str, int | None] | None,
    after: dict[str, int | None] | None,
) -> dict[str, int]:
    """计算两个资源快照间的净变化（仅在前后均成功识别时输出差值）。"""
    if not before or not after:
        return {}
    delta: dict[str, int] = {}
    for key in ("stamina", "gold", "diamonds"):
        b_val = before.get(key)
        a_val = after.get(key)
        if isinstance(b_val, int) and isinstance(a_val, int):
            delta[key] = a_val - b_val
    return delta


def format_resource_delta_text(
    before: dict[str, int | None] | None,
    after: dict[str, int | None] | None,
) -> str:
    """将资源前后对比格式化为紧凑中文摘要。"""
    if not before and not after:
        return ""
    parts: list[str] = []
    labels = (("stamina", "体力"), ("gold", "金币"), ("diamonds", "钻石"))
    for key, label in labels:
        b_val = (before or {}).get(key)
        a_val = (after or {}).get(key)
        if isinstance(b_val, int) and isinstance(a_val, int):
            diff = a_val - b_val
            if diff != 0:
                sign = "+" if diff > 0 else ""
                parts.append(f"{label} {b_val}→{a_val}({sign}{diff})")
            else:
                parts.append(f"{label} {a_val}")
        elif isinstance(a_val, int):
            parts.append(f"{label} {a_val}")
    return " | ".join(parts)


def compute_frame_diff_ratio(img_a: Any, img_b: Any) -> float | None:
    """计算两帧 BGR 图像的归一化平均像素差异 [0.0, 1.0]。"""
    if not isinstance(img_a, np.ndarray) or not isinstance(img_b, np.ndarray):
        return None
    if img_a.shape != img_b.shape or img_a.size == 0:
        return None
    diff = np.abs(img_a.astype(np.int16) - img_b.astype(np.int16))
    return round(float(diff.mean()) / 255.0, 4)


def save_audit_jpeg(
    image: Any,
    out_path: Path,
    *,
    max_height: int = 800,
    quality: int = 82,
) -> Path | None:
    """将 BGR 截帧压缩保存为轻量 JPEG 审计图（约 40-80KB/张）。"""
    if not isinstance(image, np.ndarray) or image.ndim != 3:
        return None
    try:
        rgb = image[:, :, ::-1]
        pil_img = Image.fromarray(rgb)
        if pil_img.height > max_height > 0:
            ratio = max_height / float(pil_img.height)
            new_size = (max(1, int(pil_img.width * ratio)), max_height)
            pil_img = pil_img.resize(new_size, Image.Resampling.LANCZOS)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        pil_img.save(out_path, format="JPEG", quality=quality, optimize=True)
        return out_path
    except Exception as exc:  # pragma: no cover
        logger.warning("保存审计截图失败 (%s): %s", out_path, exc)
        return None


def _rel_img_src(report_path: Path, img_path: str) -> str:
    if not img_path:
        return ""
    try:
        p = Path(img_path)
        if not p.is_absolute():
            # 相对当前工作目录时，转换为相对于 report_path.parent 的路径
            base_dir = report_path.parent
            if p.parts and p.parts[0] == base_dir.name:
                return Path(*p.parts[1:]).as_posix()
            return p.as_posix()
        return p.relative_to(report_path.parent.resolve()).as_posix()
    except Exception:
        return Path(img_path).as_posix()


def render_html_report(summary: dict[str, Any], out_path: Path) -> Path:
    """渲染单文件离线可视战报（含每个模块前后对比截图、资源变动与真实动作计数）。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tasks = summary.get("tasks", [])
    spends = summary.get("spend_records", [])
    notes = summary.get("notes", [])
    cfg = summary.get("config", {})
    overall_before = summary.get("resources_before") or {}
    overall_after = summary.get("resources_after") or {}
    overall_delta_txt = format_resource_delta_text(overall_before, overall_after) or "未采样到顶部资源栏"

    counts = {"completed": 0, "skipped": 0, "incomplete": 0, "warning": 0, "failed": 0}
    for t in tasks:
        st = str(t.get("status", "warning"))
        counts[st] = counts.get(st, 0) + 1

    task_cards_html: list[str] = []
    for idx, t in enumerate(tasks, 1):
        name = str(t.get("task_name", ""))
        label = str(t.get("label") or name)
        status = str(t.get("status", "warning"))
        badge_text, badge_color = STATUS_BADGE_MAP.get(status, (status, "#64748b"))
        message = str(t.get("message", ""))
        elapsed = t.get("elapsed_seconds")
        elapsed_str = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "-"
        res_txt = format_resource_delta_text(t.get("resources_before"), t.get("resources_after"))
        metrics = t.get("metrics") or {}
        metrics_html = ""
        if metrics:
            pills = [
                f"<span class='pill'>{html.escape(str(k))}: <b>{html.escape(str(v))}</b></span>"
                for k, v in metrics.items()
            ]
            metrics_html = f"<div class='metrics'>{''.join(pills)}</div>"

        shots: list[tuple[str, str]] = []
        if t.get("before_image"):
            shots.append(("执行前", str(t["before_image"])))
        if t.get("evidence_image"):
            shots.append(("关键现场", str(t["evidence_image"])))
        if t.get("after_image"):
            shots.append(("执行后", str(t["after_image"])))

        gallery_html = ""
        if shots:
            items = []
            for title, raw_p in shots:
                src = html.escape(_rel_img_src(out_path, raw_p))
                items.append(
                    "<figure class='shot'>"
                    f"<figcaption>{html.escape(title)}</figcaption>"
                    f"<a href='{src}' target='_blank'><img src='{src}' loading='lazy' alt='{html.escape(title)}'/></a>"
                    "</figure>"
                )
            gallery_html = f"<div class='gallery'>{''.join(items)}</div>"

        res_line = f"<div class='res-line'>资源变化：{html.escape(res_txt)}</div>" if res_txt else ""
        msg_line = f"<div class='msg'>{html.escape(message)}</div>" if message else ""

        task_cards_html.append(
            f"""
            <section class="card">
              <div class="card-head">
                <div>
                  <span class="idx">#{idx:02d}</span>
                  <span class="title">{html.escape(label)}</span>
                  <code class="task-key">{html.escape(name)}</code>
                </div>
                <div class="right-meta">
                  <span class="elapsed">耗时 {elapsed_str}</span>
                  <span class="badge" style="background:{badge_color}">{html.escape(badge_text)}</span>
                </div>
              </div>
              {msg_line}
              {res_line}
              {metrics_html}
              {gallery_html}
            </section>
            """
        )

    spend_rows = "".join(
        f"<tr><td>{html.escape(str(s.get('timestamp', '')))}</td>"
        f"<td><code>{html.escape(str(s.get('action_kind', '')))}</code></td>"
        f"<td class='neg'>-{int(s.get('amount', 0))} 钻</td>"
        f"<td>{html.escape(str(s.get('reason', '')))}</td></tr>"
        for s in spends
    ) or "<tr><td colspan='4' class='muted'>本次运行未发生钻石支出</td></tr>"

    notes_li = "".join(f"<li>{html.escape(str(n))}</li>" for n in notes) or "<li class='muted'>无备注</li>"

    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>雷霆战机助手 — 实效审计战报 ({html.escape(str(summary.get('finished_at', '')))})</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
         background: #0b1120; color: #e2e8f0; margin: 0; padding: 24px; line-height: 1.5; }}
  .wrap {{ max-width: 1180px; margin: 0 auto; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; color: #f8fafc; }}
  .sub {{ color: #94a3b8; font-size: 13px; margin-bottom: 18px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin-bottom: 22px; }}
  .stat {{ background: #111827; border: 1px solid #1f2937; border-radius: 10px; padding: 14px 16px; }}
  .stat .k {{ font-size: 12px; color: #94a3b8; }}
  .stat .v {{ font-size: 19px; font-weight: 700; margin-top: 4px; color: #f8fafc; }}
  .card {{ background: #111827; border: 1px solid #1f2937; border-radius: 12px; padding: 16px 18px; margin-bottom: 16px; }}
  .card-head {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }}
  .idx {{ color: #64748b; font-weight: 700; margin-right: 6px; }}
  .title {{ font-size: 17px; font-weight: 700; color: #f8fafc; margin-right: 8px; }}
  .task-key {{ font-size: 12px; color: #94a3b8; background: #1e293b; padding: 2px 6px; border-radius: 5px; }}
  .right-meta {{ display: flex; align-items: center; gap: 10px; }}
  .elapsed {{ font-size: 12px; color: #94a3b8; }}
  .badge {{ font-size: 12px; font-weight: 700; color: #fff; padding: 3px 10px; border-radius: 999px; }}
  .msg {{ margin-top: 8px; color: #cbd5e1; font-size: 14px; }}
  .res-line {{ margin-top: 6px; color: #38bdf8; font-size: 13px; font-weight: 600; }}
  .metrics {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }}
  .pill {{ background: #1e293b; border: 1px solid #334155; font-size: 12px; padding: 3px 8px; border-radius: 6px; color: #e2e8f0; }}
  .gallery {{ display: flex; gap: 14px; flex-wrap: wrap; margin-top: 12px; }}
  .shot {{ margin: 0; background: #0f172a; border: 1px solid #1e293b; border-radius: 8px; padding: 8px; width: 220px; }}
  .shot figcaption {{ font-size: 12px; color: #94a3b8; margin-bottom: 6px; text-align: center; }}
  .shot img {{ width: 100%; height: auto; border-radius: 6px; display: block; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #1f2937; }}
  th {{ color: #94a3b8; font-weight: 600; }}
  .neg {{ color: #f87171; font-weight: 700; }}
  .muted {{ color: #64748b; }}
  ul.notes {{ margin: 8px 0 0; padding-left: 20px; font-size: 13px; color: #cbd5e1; }}
  ul.notes li {{ margin-bottom: 4px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>雷霆战机：集结 — 实效审计战报</h1>
  <div class="sub">开始：{html.escape(str(summary.get('started_at', '')))} ｜ 结束：{html.escape(str(summary.get('finished_at', '')))} ｜ 运行 ID：<code>{html.escape(str(summary.get('run_id', '')))}</code></div>
  <div class="grid">
    <div class="stat"><div class="k">任务执行统计</div><div class="v">执行 {counts['completed']} / 跳过 {counts['skipped']} / 未完成 {counts['incomplete'] + counts['warning']} / 失败 {counts['failed']}</div></div>
    <div class="stat"><div class="k">钻石支出 / 预算上限</div><div class="v">{int(summary.get('diamonds_spent', 0))} / {int(cfg.get('diamond_budget', 0))}</div></div>
    <div class="stat"><div class="k">VIP 免广告</div><div class="v">{'开启' if cfg.get('vip_no_ads') else '关闭'}</div></div>
    <div class="stat"><div class="k">全程资源净变化</div><div class="v" style="font-size:14px">{html.escape(overall_delta_txt)}</div></div>
  </div>

  <h2>分模块执行实效（点击截图可看大图）</h2>
  {''.join(task_cards_html) or '<p class="muted">暂无任务记录</p>'}

  <section class="card">
    <h2>钻石支出账本</h2>
    <table>
      <thead><tr><th>时间</th><th>类型</th><th>扣钻</th><th>校验说明</th></tr></thead>
      <tbody>{spend_rows}</tbody>
    </table>
  </section>

  <section class="card">
    <h2>详细执行日志</h2>
    <ul class="notes">{notes_li}</ul>
  </section>
</div>
</body>
</html>
"""
    out_path.write_text(page, encoding="utf-8")
    return out_path
