"""评价报告领域服务：整合多样性评估和污染数据，生成环境质量评价报告。

报告的主要结论与环境等级始终来自同一套入稿材料（_intake_materials 中被引用的一份）：
- 提交报告时固化「原分析」材料；
- 污染来源确认后由 report_intake 登记「已确认来源」材料，编写中草稿成套切换，
  已送审报告保留原分析材料待审定，新来源转下一轮；
- 审定通过时锁定引用材料并给出材料核对反馈，发布后全部材料随报告归档。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.cross_module import CrossModule
from app.services.report_intake import (
    ensure_baseline_material,
    finalize_review,
    freeze_on_publish,
    now_iso,
    review_feedback,
    cited_material,
)
from app.store import store


class AssessmentReportService(BaseModuleService):
    MODULE = "assessment_report"
    ENTITY = "报告档案"
    OPERATION_TERM = "提交报告"
    ACTION_HOLD = None
    LIST_FIELDS = ["报告标题", "监测周期", "评价海域", "环境等级", "主要结论", "编制人", "报告状态", "备注说明"]
    REQUIRED_FIELDS = ["报告标题", "监测周期", "评价海域"]
    STATUS_ORDER = ["编写中", "已提交", "已审定", "已发布"]
    ACTION_RULES = {"提交报告": "已提交", "审定通过": "已审定", "发布报告": "已发布"}
    NEGATIVE_ACTIONS = []

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        items, total = super().list_entries(filters=filters, keyword=keyword, status=status, page=page, size=size)
        for item in items:
            area = item.get("评价海域", "")
            biodiversity = CrossModule.biodiversity_for_area(store, area)
            pollution = CrossModule.pollution_for_area(store, area)
            chain = CrossModule.chain_bio_to_assessment(store, area)
            item["_link_biodiversity"] = len(biodiversity)
            item["_link_pollution"] = len(pollution)
            item["_bio_health"] = chain.get("health", "未知")
            item["_avg_shannon"] = chain.get("avg_shannon", 0)
            self._annotate_intake(item)
        return items, total

    @staticmethod
    def _annotate_intake(item: dict) -> None:
        """给工作台列表补充入稿材料与送审反馈，编制人可直接核对实际送审材料。"""
        materials = item.get("_intake_materials", [])
        if not materials:
            item["_link_入稿材料"] = "原分析未归档"
            item["_link_引用材料"] = "—"
            return
        cited = cited_material(item)
        item["_link_入稿材料"] = f"{len(materials)}套待用/归档材料"
        if cited:
            item["_link_引用材料"] = (
                f"{cited.get('材料编号')} {cited.get('材料类型')} "
                f"（结论/等级同源：{cited.get('环境等级', '')}）"
            )
        source_materials = [m for m in materials if m.get("来源模块") == "pollution_source"]
        if source_materials:
            item["_link_来源入稿"] = "；".join(
                f"{m.get('材料编号')} {m.get('材料状态')} 生效{m.get('生效时间') or m.get('入稿时间', '')}"
                for m in source_materials
            )
        review = item.get("_review_feedback")
        if review:
            item["_link_审定反馈"] = str(review.get("反馈说明", ""))[:80]

    def run_action(self, entry_id: int, action: str) -> tuple[dict | None, str]:
        # 报告自身的状态流转与材料处理放在同一事务。
        entry, message = super().run_action(entry_id, action)
        if entry is None:
            return entry, message

        feedback = message
        if action == "提交报告":
            feedback = self._submit_feedback(entry)
        elif action == "审定通过":
            feedback = entry.get("_review_message", message)
        elif action == "发布报告":
            feedback = f"报告{entry_id}已发布，全部入稿材料随报告归档，来源与生效时点可追溯"

        # 站点备注属于另一个模块：在独立事务里更新，避免跨模块写入被静默丢弃。
        if action == "审定通过":
            self._mark_station_after_review(entry)
        entry["_action_feedback"] = feedback
        return entry, feedback

    def _on_status_change(self, entry_id: int, action: str, target: str) -> None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return
        occurred_at = now_iso()
        if target == "已提交":
            # 送审即固化原分析材料，之后到达的确认来源只能作为另一套待用材料。
            ensure_baseline_material(entry)
            entry["_submit_feedback"] = self._material_feedback_text(entry, occurred_at)
        elif target == "已审定":
            result = finalize_review(entry, occurred_at)
            entry["_review_message"] = result["message"]
        elif target == "已发布":
            freeze_on_publish(entry, occurred_at)

    @staticmethod
    def _material_feedback_text(entry: dict, occurred_at: str) -> dict:
        feedback = review_feedback(entry)
        feedback["送审时间"] = occurred_at
        return feedback

    @staticmethod
    def _submit_feedback(entry: dict) -> str:
        feedback = entry.get("_submit_feedback") or review_feedback(entry)
        materials = feedback.get("materials", [])
        lines = [
            f"报告{entry.get('id')}已提交审定，送审材料共{len(materials)}套："
        ]
        for material in materials:
            lines.append(
                f"· {material['材料编号']}（{material['材料类型']}，{material['材料状态']}）："
                f"{material['主要结论']}｜等级{material['环境等级']}"
            )
        cited_id = feedback.get("cited_material_id")
        lines.append(f"本次审定引用 {cited_id}，主要结论与环境等级同源于该套材料。")
        alternatives = feedback.get("alternatives", [])
        if alternatives:
            lines.append("其余材料：" + "；".join(
                f"{item['材料类型']}材料{item['材料编号']}{item['交接说明']}"
                for item in alternatives
            ))
        else:
            lines.append("暂无待用的第二套材料，如送审期间出现新确认来源，将自动登记并转交下一轮。")
        return "\n".join(lines)

    @staticmethod
    def _mark_station_after_review(entry: dict) -> None:
        area = entry.get("评价海域", "")
        with store.edit("station_register"):
            for row in store.rows("station_register"):
                if area in row.get("所属海域", "") and row.get("status") == "运行中":
                    row["备注说明"] = f"已关联报告{entry.get('id')}"

    def material_feedback(self, entry_id: int) -> dict | None:
        """详情页/重新打开报告时读取的来源入稿反馈。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        feedback = review_feedback(entry)
        feedback["submit_feedback"] = entry.get("_submit_feedback")
        feedback["review_feedback"] = entry.get("_review_feedback")
        feedback["intake_materials"] = entry.get("_intake_materials", [])
        return feedback
