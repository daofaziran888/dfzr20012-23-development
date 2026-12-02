"""审批流程领域服务：审批通过后触发签章流程。

审批单可能来自单个修正建议，也可能来自修订核认回执。回执审批只能消费
回执记录的核认结果：只批准有真实来源且彼此兼容的一组修改，并把批准
范围带到签章环节。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.revision_receipt import RevisionReceiptService
from app.store import store


class ApprovalService(BaseModuleService):
    MODULE = "approval"
    ENTITY = "审批节点"
    OPERATION_TERM = "审批通过"
    LIST_FIELDS = ["审批人", "审批意见", "审批时间", "流转状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["审批人", "审批意见", "审批时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"审批通过": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """审批通过后自动创建签章记录；回执审批按批准范围生成。"""
        if action != "审批通过":
            with store.edit(self.MODULE):
                return super()._run_action(entry_id, action)

        approval = store.find(self.MODULE, entry_id)
        if approval is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        receipts = RevisionReceiptService()
        if approval.get("_receipt_id") is not None:
            approved, message, result = receipts.approve(approval)
            if not approved:
                return None, message
            approval = store.find(self.MODULE, entry_id) or approval
            if not approval.get("_stamp_created"):
                with store.edit(self.MODULE):
                    entry = store.find(self.MODULE, entry_id)
                    if entry is None:
                        return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
                    entry["status"] = "已确认"
                    entry["pending"] = False
                    entry["abnormal"] = False
                    entry["流转状态"] = "已审批"
                    entry["审批意见"] = entry.get("审批意见") or "按核认回执批准范围审批通过"
                    entry["审批时间"] = entry.get("审批时间") or _today()
                    entry["_stamp_created"] = True
                    approval = entry
                self._create_receipt_stamp_record(approval, result or {})
            return approval, message

        with store.edit(self.MODULE):
            entry, msg = super()._run_action(entry_id, action)
        if entry and action == "审批通过":
            entry["流转状态"] = str(entry.get("流转状态", "")).replace("待审批", "已审批")
            self._create_stamp_record(entry)
        return entry, msg

    def _create_stamp_record(self, approval: dict[str, Any]) -> None:
        """审批通过后自动创建签章记录到签章管理模块。"""
        with store.edit("stamp"):
            stamp_rows = store.rows("stamp")
            max_id = max((int(row.get("id", 0)) for row in stamp_rows), default=0) + 1

            stamp_record = {
                "id": max_id,
                "签章类型": "合同专用章",
                "用章时间": approval.get("审批时间", ""),
                "用章人员": approval.get("审批人", ""),
                "审批单号": approval.get("登记编号", ""),
                "登记编号": f"STAM-{max_id:04d}",
                "负责人": approval.get("审批人", ""),
                "生效版本": approval.get("生效版本", ""),
                "备注说明": f"审批通过后自动生成签章申请\n"
                           f"关联审批：{approval.get('登记编号', '')}\n"
                           f"原修正建议：{approval.get('_replacement_code', '')}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_approval_id": approval.get("id"),
                "_approval_code": approval.get("登记编号", ""),
            }
            stamp_rows.append(stamp_record)

    def _create_receipt_stamp_record(
        self, approval: dict[str, Any], result: dict[str, Any]
    ) -> None:
        """按回执批准范围逐条生成签章记录，签章办理只覆盖被批准的条文。

        逐条生成让各条文可以分开办理：第 11 条这种独立来源、不与其他建议
        冲突的修订可以先盖章，互斥未决或被排除的条文不会搭车。
        """
        with store.edit("stamp"):
            stamp_rows = store.rows("stamp")
            if any(
                row.get("_approval_id") == approval.get("id")
                for row in stamp_rows
            ):
                return
            scope = result.get("approved_scope") or []
            contract_name = str(result.get("contract_name") or "")
            target_version = result.get("target_version", approval.get("生效版本", ""))
            for item in scope:
                max_id = max(
                    (int(row.get("id", 0)) for row in stamp_rows), default=0
                ) + 1
                position = str(item.get("条文位置", ""))
                stamp_record = {
                    "id": max_id,
                    "签章类型": "合同专用章",
                    "用章时间": "",
                    "用章人员": approval.get("审批人", ""),
                    "审批单号": approval.get("登记编号", ""),
                    "登记编号": f"STAM-{max_id:04d}",
                    "负责人": approval.get("审批人", ""),
                    "生效版本": target_version,
                    "备注说明": (
                        "核认回执审批通过后自动生成签章申请\n"
                        f"关联审批：{approval.get('登记编号', '')}\n"
                        f"回执：{approval.get('_receipt_code', '')}\n"
                        f"条文：{position}（{item.get('建议编号', '')}）"
                    ),
                    "status": "草稿",
                    "pending": True,
                    "abnormal": False,
                    "_approval_id": approval.get("id"),
                    "_approval_code": approval.get("登记编号", ""),
                    "_receipt_id": approval.get("_receipt_id"),
                    "_receipt_code": approval.get("_receipt_code", ""),
                    "_positions": [position],
                    "_approved_scope": [dict(item)],
                    "_contract": contract_name,
                }
                stamp_rows.append(stamp_record)

    def get_approval_chain(self, replacement_id: int) -> list[dict[str, Any]]:
        """获取某个修正建议的审批流转链。"""
        rows = store.rows(self.MODULE)
        return sorted(
            [row for row in rows if row.get("_replacement_id") == replacement_id],
            key=lambda r: r.get("id", 0),
        )


def _today() -> str:
    from datetime import date

    return date.today().isoformat()
