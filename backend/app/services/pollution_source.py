"""污染源排查领域服务：链接水质监测、营养盐监测和评价报告。

确认来源后的报告联动放在独立事务里执行：store.edit 只会持久化当前模块的快照，
跨模块改写必须等污染源事务提交后，在评价报告自己的事务中完成，否则写入会被静默丢弃。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.cross_module import CrossModule
from app.services.report_intake import (
    area_matches,
    find_source_material,
    intake_confirmed_pollution,
    now_iso,
    period_covers,
)
from app.store import store


class PollutionSourceService(BaseModuleService):
    MODULE = "pollution_source"
    ENTITY = "排查记录"
    OPERATION_TERM = "开始排查"
    ACTION_HOLD = None
    LIST_FIELDS = ["排查区域", "污染类型", "疑似来源", "污染程度", "排查人员", "排查日期", "排查状态", "备注说明"]
    REQUIRED_FIELDS = ["排查区域", "污染类型", "疑似来源"]
    STATUS_ORDER = ["待排查", "排查中", "已提交", "已确认"]
    ACTION_RULES = {"开始排查": "排查中", "提交结果": "已提交", "确认来源": "已确认"}
    NEGATIVE_ACTIONS = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        items, total = super().list_entries(filters=filters, keyword=keyword, status=status, page=page, size=size)
        for item in items:
            area = item.get("排查区域", "")
            quality = [r for r in store.rows("water_quality") if area in r.get("监测站点", "")]
            nutrient = [r for r in store.rows("nutrient_monitor") if area in r.get("监测站点", "")]
            assessment = [r for r in store.rows("assessment_report") if area in r.get("评价海域", "")]
            item["_link_quality"] = len(quality)
            item["_link_nutrient"] = len(nutrient)
            item["_link_assessment"] = len(assessment)
            item["_pollution_level"] = "严重" if item.get("status") == "已确认" else "排查中"
            if item.get("status") == "已确认":
                # 来源入稿反馈：编制人可据此核对实际送审材料与生效时点。
                item["_link_入稿反馈"] = self._intake_feedback_text(item)
        return items, total

    @staticmethod
    def _intake_feedback_text(item: dict) -> str:
        area = item.get("排查区域", "")
        poll_date = str(item.get("排查日期", ""))
        lines: list[str] = []
        for report in store.rows("assessment_report"):
            if not area_matches(str(report.get("评价海域", "")), area):
                continue
            if not period_covers(str(report.get("监测周期", "")), poll_date):
                lines.append(f"报告{report.get('id')}监测期不匹配，保持原结论")
                continue
            material = find_source_material(
                report.get("_intake_materials", []), "pollution_source", item.get("id")
            )
            if material is None:
                lines.append(f"报告{report.get('id')}未入稿")
                continue
            effective = material.get("生效时间") or material.get("入稿时间", "")
            lines.append(
                f"报告{report.get('id')}入稿{material.get('材料编号')}"
                f"（{material.get('材料状态')}，生效{effective}）"
            )
        return "；".join(lines) if lines else "暂无同海域同监测期报告"

    def run_action(self, entry_id: int, action: str) -> tuple[dict | None, str]:
        # 先在污染源自己的事务里完成状态流转并提交。
        entry, message = super().run_action(entry_id, action)
        if entry is None or action != "确认来源":
            return entry, message
        # 再在评价报告事务里做跨模块入稿，保证两份模块数据各自持久化。
        occurred_at = now_iso()
        with store.edit("assessment_report"):
            latest = store.find(self.MODULE, entry_id) or entry
            result = intake_confirmed_pollution(store, latest, occurred_at)
        feedback = self._build_confirm_message(entry, result)
        entry["_intake_result"] = result
        entry["_action_feedback"] = feedback
        return entry, feedback

    @staticmethod
    def _build_confirm_message(entry: dict, result: dict) -> str:
        head = f"排查记录{entry.get('id')}污染来源已确认"
        matched = result.get("matched_reports", [])
        if not matched:
            if result.get("skipped_reports"):
                skipped = "、".join(
                    f"报告{item.get('report_id')}（{item.get('reason')}）"
                    for item in result["skipped_reports"]
                )
                return f"{head}；无同海域同监测期在编草稿，{skipped}"
            return f"{head}；当前没有可入稿的评价报告草稿，来源材料已留存待编报引用"
        parts = []
        for item in matched:
            label = "重试不重复入稿" if item.get("duplicated") else item.get("reason", "已入稿")
            parts.append(f"报告{item['report_id']}→材料{item['material_id']}（{label}）")
        skipped = result.get("skipped_reports", [])
        text = f"{head}，来源入稿反馈：{'；'.join(parts)}"
        if skipped:
            text += "；" + "、".join(
                f"报告{item.get('report_id')}保持原结论（{item.get('reason')}）" for item in skipped
            )
        return text

    def cross_module_snapshot(self) -> dict:
        pollution = store.rows(self.MODULE)
        areas = {r.get("排查区域") for r in pollution}
        return {
            "polluted_areas": len(areas),
            "confirmed_sources": len([r for r in pollution if r.get("status") == "已确认"]),
            "area_details": [CrossModule.chain_pollution_to_assessment(store, a) for a in areas],
        }
