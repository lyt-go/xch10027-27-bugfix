"""评价报告入稿联动：污染来源确认后，把已确认材料登记进同海域、同监测期的报告草稿。

设计要点：
- 联动只写入仍在编报流程内（编写中/已提交）且海域、监测期同时匹配的草稿；
  邻海域记录与已审定/已发布报告保持原结论，不做任何改动。
- 每份报告维护一组「入稿材料」（_intake_materials），主要结论与环境等级始终
  取自同一套被引用的材料，避免结论用新来源、等级还停留在旧稿的半套状态。
- 同一条污染来源的重复确认（重试）只保留一条入稿记录，可查回原来源与实际生效时点。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

# 仍允许接收新入稿材料的报告状态；已审定/已发布视为冻结，联动不得改写。
DRAFT_STATUSES = ("编写中", "已提交")
ORIGINAL_SET = "原分析"
SOURCE_SET = "已确认来源"

MATERIAL_ID_PREFIX = "MAT"


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ── 海域与监测期匹配 ────────────────────────────────────────

def area_matches(report_area: str, source_area: str) -> bool:
    """同一海域判定：任一方包含另一方即视为同一海域（站点名与海域名粒度不同）。"""
    if not report_area or not source_area:
        return False
    return report_area in source_area or source_area in report_area


def _month_numbers(text: str) -> list[int]:
    """从一段中文/数字文本中抽取所有月份数字（1-12）。"""
    months: list[int] = []
    for raw in re.findall(r"(\d{1,2})\s*月", str(text)):
        value = int(raw)
        if 1 <= value <= 12:
            months.append(value)
    if months:
        return months
    # 形如 2026-09 / 2026/09 的 ISO 月份
    iso = re.findall(r"(?:^|[^\d])(\d{4})[-/](\d{1,2})(?:[^\d]|$)", str(text))
    return [int(month) for _, month in iso if 1 <= int(month) <= 12]


def _years(text: str) -> list[int]:
    return [int(year) for year in re.findall(r"(20\d{2})", str(text))]


def period_covers(period_text: str, date_text: str) -> bool:
    """判断污染来源的发生/排查日期是否落在报告监测周期内。

    支持「2026年9月」「2026年7-9月」「2026-09」「2026年1-8月」等表述；
    任一侧无法解析时退回到年月子串匹配，避免误判跨期报告。
    """
    period_text = str(period_text or "")
    date_text = str(date_text or "")
    if not period_text:
        return False
    if not date_text:
        # 没有日期可比时，仅在报告周期无明确月份信息时才放行。
        return not _month_numbers(period_text)

    date_years = _years(date_text)
    date_months = _month_numbers(date_text)
    iso_match = re.search(r"(20\d{2})[-/](\d{1,2})", date_text)
    if iso_match and not date_months:
        date_months = [int(iso_match.group(2))]
    if not date_years or not date_months:
        # 日期不可解析：用年月直接子串兜底。
        token = f"{date_years[0]}-{date_months[0]:02d}" if date_years and date_months else date_text[:7]
        return token[:7] in period_text.replace("年", "-").replace("/", "-")

    year, month = date_years[0], date_months[0]
    period_years = _years(period_text) or [year]
    if year not in period_years:
        return False
    period_months = _month_numbers(period_text)
    if not period_months:
        # 周期只写了年份（如「2026年」），同年即视为覆盖。
        return True
    start_month, end_month = min(period_months), max(period_months)
    return start_month <= month <= end_month


# ── 入稿材料维护 ────────────────────────────────────────────

def _next_material_id(materials: list[dict[str, Any]]) -> str:
    biggest = 0
    for material in materials:
        raw = str(material.get("材料编号", ""))
        match = re.match(rf"{MATERIAL_ID_PREFIX}(\d+)$", raw)
        if match:
            biggest = max(biggest, int(match.group(1)))
    return f"{MATERIAL_ID_PREFIX}{biggest + 1:03d}"


def ensure_baseline_material(report: dict[str, Any]) -> dict[str, Any] | None:
    """确保报告持有「原分析」材料（登记时的结论与等级快照），返回该材料。

    历史数据没有入稿材料时惰性补齐；已存在原分析材料时直接返回，不重复建档。
    """
    materials = report.setdefault("_intake_materials", [])
    for material in materials:
        if material.get("材料类型") == ORIGINAL_SET:
            return material
    material = {
        "材料编号": _next_material_id(materials),
        "材料类型": ORIGINAL_SET,
        "材料状态": "待用",
        "来源模块": "assessment_report",
        "来源记录": report.get("id"),
        "来源名称": report.get("报告标题", ""),
        "主要结论": report.get("主要结论", "") or "",
        "环境等级": report.get("环境等级", "") or "",
        "入稿时间": now_iso(),
        "生效时间": None,
        "最近重试时间": None,
        "材料说明": "报告登记时的原分析结论与环境等级",
    }
    materials.append(material)
    if not report.get("_cited_material_id"):
        report["_cited_material_id"] = material["材料编号"]
        material["材料状态"] = "引用中"
    return material


def find_source_material(
    materials: list[dict[str, Any]], source_module: str, source_record: Any
) -> dict[str, Any] | None:
    """按来源模块与来源记录 id 定位一份入稿材料（用于重试去重与反馈回查）。"""
    for material in materials:
        if (
            material.get("来源模块") == source_module
            and material.get("来源记录") == source_record
        ):
            return material
    return None


def _grade_for_pollution(pollution: dict[str, Any]) -> str:
    """已确认污染来源对应的环境等级：沿用历史联动口径，统一评为「较差」。"""
    return "较差"


def _conclusion_for_pollution(pollution: dict[str, Any]) -> str:
    pollution_type = pollution.get("污染类型", "")
    source = pollution.get("疑似来源", "")
    area = pollution.get("排查区域", "")
    summary = f"确认{area}{pollution_type}污染" if area else f"确认{pollution_type}污染"
    if source:
        summary = f"{summary}，来源为{source}"
    return summary


def build_source_material(report: dict[str, Any], pollution: dict[str, Any], occurred_at: str) -> dict[str, Any]:
    """把一条已确认污染来源组装成报告的入稿材料（不处理去重，去重在调用方）。"""
    materials = report.setdefault("_intake_materials", [])
    return {
        "材料编号": _next_material_id(materials),
        "材料类型": SOURCE_SET,
        "材料状态": "待用",
        "来源模块": "pollution_source",
        "来源记录": pollution.get("id"),
        "来源名称": (
            f"排查记录{pollution.get('id')} "
            f"{pollution.get('污染类型', '')}/{pollution.get('疑似来源', '')}"
        ).strip(),
        "主要结论": _conclusion_for_pollution(pollution),
        "环境等级": _grade_for_pollution(pollution),
        "入稿时间": occurred_at,
        "生效时间": None,
        "最近重试时间": None,
        "材料说明": (
            f"污染专员确认来源（排查日期 {pollution.get('排查日期', '未记录')}），"
            f"污染程度：{pollution.get('污染程度', '未记录')}"
        ),
    }


def cited_material(report: dict[str, Any]) -> dict[str, Any] | None:
    materials = report.get("_intake_materials", [])
    cited_id = report.get("_cited_material_id")
    for material in materials:
        if material.get("材料编号") == cited_id:
            return material
    return None


def apply_intake_to_report(
    report: dict[str, Any], pollution: dict[str, Any], occurred_at: str
) -> dict[str, Any]:
    """把已确认污染来源写入一份候选报告，返回该报告的联动结果说明。

    返回字段：matched / reason / material_id / duplicated / report_id / report_status。
    只处理单份报告，候选筛选（海域、监测期、状态）由调用方完成。
    """
    report_id = report.get("id")
    if report.get("status") not in DRAFT_STATUSES:
        return {
            "report_id": report_id, "matched": False,
            "reason": f"报告状态为{report.get('status')}，材料已冻结，保持原结论",
        }
    if not area_matches(str(report.get("评价海域", "")), str(pollution.get("排查区域", ""))):
        return {"report_id": report_id, "matched": False, "reason": "评价海域不一致，属邻海域报告"}
    if not period_covers(str(report.get("监测周期", "")), str(pollution.get("排查日期", ""))):
        return {"report_id": report_id, "matched": False, "reason": "监测期不覆盖污染排查日期，属往期报告"}

    ensure_baseline_material(report)
    materials = report.setdefault("_intake_materials", [])
    existing = find_source_material(materials, "pollution_source", pollution.get("id"))
    if existing is not None:
        # 同一来源的确认重试：只更新重试时点，绝不新增第二份入稿记录。
        existing["最近重试时间"] = occurred_at
        existing["材料说明"] = (
            f"{existing.get('材料说明', '')}；{occurred_at} 收到同一来源的确认重试，不重复入稿"
        )
        return {
            "report_id": report_id, "matched": True, "duplicated": True,
            "material_id": existing["材料编号"],
            "report_status": report.get("status"),
            "reason": "同一污染来源的确认重试，沿用原入稿记录",
        }

    material = build_source_material(report, pollution, occurred_at)
    materials.append(material)

    if report.get("status") == "编写中":
        # 草稿仍在编报：新确认材料即时生效，结论与等级成套切换。
        material["材料状态"] = "引用中"
        material["生效时间"] = occurred_at
        previous = cited_material(report)
        if previous is not None and previous is not material:
            previous["材料状态"] = "待用"
        report["_cited_material_id"] = material["材料编号"]
        report["主要结论"] = material["主要结论"]
        report["环境等级"] = material["环境等级"]
        action = "已切换为已确认来源材料"
    else:
        # 报告已在送审流程：沿用原送审材料，新来源留待下一轮，结论与等级不拆套。
        material["材料状态"] = "待用"
        action = "报告已送审，已确认来源留作下一轮材料，本次审定仍引用原分析"

    return {
        "report_id": report_id, "matched": True, "duplicated": False,
        "material_id": material["材料编号"],
        "report_status": report.get("status"),
        "reason": action,
    }


def intake_confirmed_pollution(store, pollution: dict[str, Any], occurred_at: str | None = None) -> dict[str, Any]:
    """污染来源确认后的全量联动：扫描评价报告，逐份判定是否接收材料。"""
    occurred_at = occurred_at or now_iso()
    area = str(pollution.get("排查区域", ""))
    poll_date = str(pollution.get("排查日期", ""))
    touched: list[dict[str, Any]] = []
    for report in store.rows("assessment_report"):
        if not area_matches(str(report.get("评价海域", "")), area):
            continue
        if not period_covers(str(report.get("监测周期", "")), poll_date):
            continue
        touched.append(apply_intake_to_report(report, pollution, occurred_at))

    matched = [item for item in touched if item.get("matched")]
    skipped = [
        {
            "report_id": report.get("id"),
            "报告标题": report.get("报告标题", ""),
            "reason": "邻海域或监测期不匹配，保持原结论",
        }
        for report in store.rows("assessment_report")
        if area_matches(str(report.get("评价海域", "")), area)
        and not period_covers(str(report.get("监测周期", "")), poll_date)
    ]
    return {
        "source_id": pollution.get("id"),
        "area": area,
        "pollution_date": poll_date,
        "matched_reports": matched,
        "skipped_reports": skipped,
        "matched_count": len(matched),
    }


# ── 审定反馈 ────────────────────────────────────────────────

def review_feedback(report: dict[str, Any]) -> dict[str, Any]:
    """审定入口的材料核对反馈：本次可引用哪套材料、另一套如何交接。"""
    ensure_baseline_material(report)
    materials = report.get("_intake_materials", [])
    cited = cited_material(report)
    cited_id = cited.get("材料编号") if cited else report.get("_cited_material_id")
    material_views = []
    for material in materials:
        material_views.append({
            "材料编号": material.get("材料编号"),
            "材料类型": material.get("材料类型"),
            "材料状态": material.get("材料状态"),
            "来源模块": material.get("来源模块"),
            "来源记录": material.get("来源记录"),
            "来源名称": material.get("来源名称"),
            "主要结论": material.get("主要结论"),
            "环境等级": material.get("环境等级"),
            "入稿时间": material.get("入稿时间"),
            "生效时间": material.get("生效时间"),
            "最近重试时间": material.get("最近重试时间"),
            "材料说明": material.get("材料说明"),
        })
    alternatives = [m for m in materials if m.get("材料编号") != cited_id]
    return {
        "report_id": report.get("id"),
        "report_status": report.get("status"),
        "cited_material_id": cited_id,
        "cited_conclusion": cited.get("主要结论") if cited else report.get("主要结论", ""),
        "cited_grade": cited.get("环境等级") if cited else report.get("环境等级", ""),
        "materials": material_views,
        "alternative_count": len(alternatives),
        "alternatives": [
            {
                "材料编号": item.get("材料编号"),
                "材料类型": item.get("材料类型"),
                "来源记录": item.get("来源记录"),
                "交接说明": "转入下一轮审定材料，本轮不引用",
            }
            for item in alternatives
        ],
    }


def finalize_review(report: dict[str, Any], occurred_at: str | None = None) -> dict[str, Any]:
    """审定通过：锁定引用材料，其余材料标记转下一轮，结论与等级按引用材料定稿。"""
    occurred_at = occurred_at or now_iso()
    ensure_baseline_material(report)
    materials = report.get("_intake_materials", [])
    cited = cited_material(report) or ensure_baseline_material(report)
    report["_cited_material_id"] = cited["材料编号"]
    # 结论与等级始终来自同一套引用材料，杜绝一半旧稿一半新来源。
    report["主要结论"] = cited.get("主要结论", report.get("主要结论", ""))
    report["环境等级"] = cited.get("环境等级", report.get("环境等级", ""))

    handed_over: list[dict[str, Any]] = []
    for material in materials:
        if material.get("材料编号") == cited["材料编号"]:
            material["材料状态"] = "审定引用"
            if not material.get("生效时间"):
                material["生效时间"] = occurred_at
        else:
            material["材料状态"] = "转下一轮"
            material["材料说明"] = (
                f"{material.get('材料说明', '')}；{occurred_at} 审定未引用，转交下一轮报告"
            )
            handed_over.append({
                "材料编号": material.get("材料编号"),
                "材料类型": material.get("材料类型"),
                "来源记录": material.get("来源记录"),
            })

    cited_label = f"{cited.get('材料类型')}材料（{cited.get('材料编号')}）"
    if handed_over:
        handoff_text = "；".join(
            f"{item['材料类型']}材料{item['材料编号']}转入下一轮审定" for item in handed_over
        )
    else:
        handoff_text = "无待用材料，无需下一轮交接"
    message = (
        f"报告{report.get('id')}审定通过：本次审定引用{cited_label}，"
        f"主要结论与环境等级按该套材料定稿；{handoff_text}。"
    )
    report["_review_feedback"] = {
        "审定时间": occurred_at,
        "引用材料": cited["材料编号"],
        "引用材料类型": cited.get("材料类型"),
        "转下一轮材料": handed_over,
        "反馈说明": message,
    }
    return {"message": message, "cited_material_id": cited["材料编号"],
            "handed_over": handed_over}


def freeze_on_publish(report: dict[str, Any], occurred_at: str | None = None) -> None:
    """发布：全部入稿材料随报告冻结，保留可追溯的来源与生效时点。"""
    occurred_at = occurred_at or now_iso()
    for material in report.get("_intake_materials", []):
        if material.get("材料状态") not in ("审定引用",):
            material["材料状态"] = "随报告归档"
    report.setdefault("_review_feedback", {})["发布时间"] = occurred_at
