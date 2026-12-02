"""签章管理领域服务：审批通过后签章登记，与审批流程联动。

登记用章必须核对审批单和批准范围：回执审批按条文生成签章记录，只覆盖
被批准的条文；被排除的互斥建议不能借签章重新带进来，未写成的条文也
不会因为整单审批就被盖章。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app.services.base import BaseModuleService
from app.services.clauses import find_clause, normalize_text
from app.services.contract_text import ContractTextService, canonical_version
from app.store import store


class StampService(BaseModuleService):
    MODULE = "stamp"
    ENTITY = "签章记录"
    OPERATION_TERM = "登记用章"
    LIST_FIELDS = ["签章类型", "用章时间", "用章人员", "审批单号", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["签章类型", "用章时间", "用章人员"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记用章": "已确认", "确认登记": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def get_stamps_by_approval(self, approval_code: str) -> list[dict[str, Any]]:
        """获取某审批单号下的所有签章记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if row.get("审批单号") == approval_code
        ]

    def get_pending_stamps(self) -> list[dict[str, Any]]:
        """获取所有待签章的记录。"""
        rows = store.rows(self.MODULE)
        return [row for row in rows if row.get("pending")]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """动作分派：登记用章必须走审批与批准范围核对。"""
        if action in ("登记用章", "确认登记"):
            return self.register_use(entry_id)
        with store.edit(self.MODULE):
            return super()._run_action(entry_id, action)

    # ------------------------------------------------------------------
    # 登记用章
    # ------------------------------------------------------------------
    def register_use(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """登记用章：核对审批单真实通过，且正文落在批准范围内。"""
        stamp = store.find(self.MODULE, entry_id)
        if stamp is None:
            return None, f"签章记录 {entry_id} 不存在或已归档"

        approval_code = str(stamp.get("审批单号") or "")
        if not approval_code:
            return None, "签章记录缺少审批单号，无法登记用章"
        approval = next(
            (row for row in store.rows("approval")
             if str(row.get("登记编号", "")) == approval_code),
            None,
        )
        if approval is None:
            return None, f"审批单 {approval_code} 不存在，不能登记用章"
        if approval.get("status") != "已确认":
            return None, f"审批单 {approval_code} 尚未审批通过，不能登记用章"

        stamp_positions: list[str] = []
        receipt: dict[str, Any] | None = None
        if approval.get("_receipt_id") is not None:
            receipt = store.find("revision_receipt", approval.get("_receipt_id"))
            if receipt is None:
                return None, "审批单关联的核认回执不存在，不能登记用章"
            if receipt.get("status") != "已确认":
                return None, "核认回执尚未批准，不能登记用章"

            approved_scope = receipt.get("_approved_scope") or []
            contract_name = str(receipt.get("关联合同", ""))
            target_version = canonical_version(receipt.get("_target_version"))
            latest_version = ContractTextService().latest_version(contract_name)
            if not latest_version:
                return None, f"合同「{contract_name}」没有正文版本，不能登记用章"
            if latest_version != target_version:
                return None, (
                    f"批准范围为 {target_version}，当前正文为 {latest_version}，"
                    "不能按旧批准范围登记用章"
                )

            # 本条签章记录只覆盖它自己声明的条文；默认覆盖整张批准范围。
            stamp_scope = stamp.get("_approved_scope")
            if stamp_scope is None:
                stamp_scope = approved_scope
                stamp_positions = [
                    str(item.get("条文位置", "")) for item in approved_scope
                ]
            else:
                stamp_positions = [str(item.get("条文位置", "")) for item in stamp_scope]
                scope_error = self._scope_subset(stamp_scope, approved_scope)
                if scope_error:
                    return None, scope_error

            missing = [
                position for position in stamp_positions
                if not position
            ]
            if missing or not stamp_positions:
                return None, "签章记录没有可办理的条文位置"
            errors = self.body_matches_positions(
                contract_name, target_version, approved_scope, stamp_positions
            )
            if errors:
                return None, "正文尚未按批准范围写成，不能登记用章：" + "；".join(errors)

            if any(
                other.get("_approval_id") == approval.get("id")
                and other.get("status") == "已确认"
                and set(other.get("_positions") or []) & set(stamp_positions)
                and other.get("id") != entry_id
                for other in store.rows(self.MODULE)
            ):
                return None, "该条文已经用章，不能重复登记"

        if stamp.get("status") == "已确认":
            # 幂等：重复点击不叠加审批或签章条目。
            return stamp, "该签章记录已登记用章，未重复登记"
        with store.edit(self.MODULE):
            current = store.find(self.MODULE, entry_id)
            if current is None:
                return None, f"签章记录 {entry_id} 不存在或已归档"
            if current.get("status") == "已确认":
                return current, "该签章记录已登记用章，未重复登记"
            current["status"] = "已确认"
            current["pending"] = False
            current["abnormal"] = False
            if not current.get("用章时间"):
                current["用章时间"] = date.today().isoformat()
            if stamp_positions:
                current["_positions"] = sorted(set(stamp_positions))
                current["_approved_scope"] = stamp.get("_approved_scope") or [
                    item for item in ((receipt or {}).get("_approved_scope") or [])
                    if str(item.get("条文位置")) in set(stamp_positions)
                ]
            return current, "签章记录已登记用章"

    def _scope_subset(
        self,
        stamp_scope: list[dict[str, Any]],
        approved_scope: list[dict[str, Any]],
    ) -> str:
        """签章范围必须是批准范围的子集，且条文与替换文本一致。"""
        approved = {
            (
                str(item.get("条文位置", "")),
                normalize_text(item.get("替换文本", "")),
            )
            for item in approved_scope
        }
        for item in stamp_scope:
            key = (
                str(item.get("条文位置", "")),
                normalize_text(item.get("替换文本", "")),
            )
            if key not in approved:
                return (
                    f"签章范围包含未批准的修订 {item.get('条文位置', '')}"
                    f"「{item.get('替换文本', '')}」，不能登记用章"
                )
        return ""

    def body_matches_positions(
        self,
        contract_name: str,
        version: str,
        approved_scope: list[dict[str, Any]],
        positions: list[str],
    ) -> list[str]:
        """只核对本次要盖章的条文，允许其余条文稍后补齐。"""
        wanted = set(positions)
        scope = [
            item for item in approved_scope
            if str(item.get("条文位置", "")) in wanted
        ]
        errors: list[str] = []
        clauses = ContractTextService().get_clauses(contract_name, version)
        if clauses is None:
            return [f"合同正文 {version} 尚未登记"]
        for item in scope:
            clause = find_clause(clauses, item.get("条文位置"))
            if clause is None:
                errors.append(f"正文缺少 {item.get('条文位置')}")
                continue
            actual = normalize_text(clause.get("原文", ""))
            expected = normalize_text(item.get("替换文本", ""))
            if expected and expected not in actual:
                errors.append(
                    f"{item.get('条文位置')} 未包含批准修订「{item.get('替换文本')}」"
                )
        # 同一处原文写入多个互斥替换同样视为不一致。
        by_position: dict[str, set[str]] = {}
        for item in scope:
            by_position.setdefault(str(item.get("条文位置", "")), set()).add(
                normalize_text(item.get("替换文本", ""))
            )
        for position, texts in by_position.items():
            clause = find_clause(clauses, position)
            if clause is None:
                continue
            actual = normalize_text(clause.get("原文", ""))
            present = [text for text in texts if text and text in actual]
            if len(present) > 1:
                errors.append(f"{position} 同时写入了多个互斥替换")
        return errors

    def approved_scope_for_approval(self, approval_code: str) -> dict[str, Any]:
        """返回某审批单实际可办理的范围；供核对『第 11 条能否先办』。"""
        approval = next(
            (row for row in store.rows("approval")
             if str(row.get("登记编号", "")) == approval_code),
            None,
        )
        if approval is None:
            return {"approval": None, "scope": [], "message": "审批单不存在"}
        if approval.get("status") != "已确认":
            return {
                "approval": approval,
                "scope": [],
                "message": "审批单尚未审批通过",
            }
        if approval.get("_receipt_id") is None:
            return {
                "approval": approval,
                "scope": [],
                "message": "审批单未关联核认回执，按原修正建议办理",
            }
        receipt = store.find("revision_receipt", approval.get("_receipt_id"))
        if receipt is None:
            return {"approval": approval, "scope": [], "message": "核认回执不存在"}
        scope = receipt.get("_approved_scope") or []
        stamps = self.get_stamps_by_approval(approval_code)
        by_position = {
            position: [
                stamp for stamp in stamps
                if position in (stamp.get("_positions") or [])
                and stamp.get("status") == "已确认"
            ]
            for position in {str(item.get("条文位置", "")) for item in scope}
        }
        return {
            "approval": approval,
            "receipt": receipt,
            "scope": scope,
            "excluded": receipt.get("_excluded_scope") or [],
            "target_version": receipt.get("_target_version"),
            "stamps": stamps,
            "stamped_positions": sorted(
                position for position, done in by_position.items() if done
            ),
            "message": f"批准 {len(scope)} 项修订",
        }
