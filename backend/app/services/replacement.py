"""修正建议领域服务：采纳建议后触发审批流程，审批通过后触发签章。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReplacementService(BaseModuleService):
    MODULE = "replacement"
    ENTITY = "建议条目"
    OPERATION_TERM = "采纳建议"
    LIST_FIELDS = [
        "原文摘录", "风险说明", "修正方案", "增补条款", "登记编号",
        "负责人", "生效版本", "备注说明",
        "条文位置", "源版本", "关联合同", "来源类型", "来源编号",
    ]
    REQUIRED_FIELDS = ["原文摘录", "风险说明", "修正方案"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"采纳建议": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # 建议生成/登记时随建议保留的定位与出处字段。
    EXTRA_FIELDS = [
        "条文位置", "源版本", "关联合同", "来源类型", "来源编号",
        "来源记录编号", "替换文本",
    ]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        for field in self.EXTRA_FIELDS:
            if values.get(field) not in (None, ""):
                entry[field] = values.get(field)
        # 未单独给出替换文本时，修正方案就是实际替换文本。
        entry.setdefault("替换文本", entry.get("修正方案", ""))
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """采纳建议后自动创建审批节点。"""
        with store.edit(self.MODULE):
            entry, msg = super()._run_action(entry_id, action)
        # 在 edit 上下文外创建跨模块记录
        if entry and action == "采纳建议":
            self._create_approval_node(entry)
        return entry, msg

    def _create_approval_node(self, replacement: dict[str, Any]) -> None:
        """为采纳的修正建议创建审批节点到审批流程模块。"""
        with store.edit("approval"):
            approval_rows = store.rows("approval")
            max_id = max((int(row.get("id", 0)) for row in approval_rows), default=0) + 1

            approval_record = {
                "id": max_id,
                "审批人": replacement.get("负责人", ""),
                "审批意见": "",
                "审批时间": "",
                "流转状态": "待审批",
                "登记编号": f"APPR-{max_id:04d}",
                "负责人": replacement.get("负责人", ""),
                "生效版本": replacement.get("生效版本", ""),
                "备注说明": f"修正建议「{replacement.get('登记编号', '')}」已采纳，待审批\n"
                           f"修正方案：{replacement.get('修正方案', '')}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_replacement_id": replacement.get("id"),
                "_replacement_code": replacement.get("登记编号", ""),
            }
            approval_rows.append(approval_record)

    def get_suggestions_for_contract(self, contract_name: str) -> list[dict[str, Any]]:
        """获取指定合同的所有修正建议。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if contract_name in str(row.get("原文摘录", ""))
        ]
