"""恶化评估批签单领域服务：多站恶化结论的批量签认、撤回与单独补签。

业务约定：
- 每行是「批次 × 站点」的一条恶化结论签认记录，值班组按批次一次处理本轮所选站点；
- 批签只处理本轮所选的气象站点，同名区域其他批次的结论保持各自的签认；
- 重复提交同一批次按站点更新原行，只保留一份各站签认结果；
- 批次提交时被撤回的站点结论状态为「已撤回」，允许单独补签新版本；
- 气象报告只允许引用「已签认」的站点结论。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class DetSignoffService(BaseModuleService):
    MODULE = "det_signoff"
    ENTITY = "批签单"
    OPERATION_TERM = "签认结论"
    LIST_FIELDS = ["批次编号", "站点代码", "区域名称", "恶化结论", "结论版本", "签认人员", "签认日期", "备注说明"]
    REQUIRED_FIELDS = ["批次编号", "站点代码", "恶化结论"]
    STATUS_ORDER = ["草稿", "待签认", "已签认", "已撤回"]
    ACTION_RULES = {"提交批签": "待签认", "签认结论": "已签认", "撤回结论": "已撤回", "补签新版": "已签认"}
    NEGATIVE_ACTIONS = ["撤回结论"]

    # 各动作允许的起始状态，避免已签认结论被误回退
    ACTION_FROM: dict[str, set[str]] = {
        "提交批签": {"草稿"},
        "签认结论": {"草稿", "待签认"},
        "撤回结论": {"草稿", "待签认", "已签认"},
        "补签新版": {"已撤回"},
    }

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        current = str(entry.get("status", "草稿"))
        if current not in self.ACTION_FROM.get(action, set()):
            return None, f"当前状态「{current}」不允许执行「{action}」"
        if action == "补签新版":
            entry["结论版本"] = self._bump_version(entry.get("结论版本", "V1"))
            entry["备注说明"] = f"补签{entry['结论版本']}替代原撤回结论"
        if action in ("签认结论", "补签新版"):
            entry["签认日期"] = datetime.now().strftime("%Y-%m-%d")
        entry["status"] = target
        entry["pending"] = target != "已签认"
        entry["abnormal"] = target == "已撤回"
        return entry, f"{self.ENTITY}已{action}"

    @staticmethod
    def _bump_version(version: Any) -> str:
        """结论版本自动升版：V1→V2，非标准版本号追加修订后缀。"""
        text = str(version or "V1").strip() or "V1"
        if len(text) > 1 and text[0] in ("V", "v") and text[1:].isdigit():
            return f"V{int(text[1:]) + 1}"
        return f"{text}-R1"

    def _find_row(self, batch_no: str, station_code: str) -> dict[str, Any] | None:
        for row in store.rows(self.MODULE):
            if row.get("批次编号") == batch_no and row.get("站点代码") == station_code:
                return row
        return None

    @staticmethod
    def _region_of(station_code: str, provided: str | None = None) -> str:
        if provided and str(provided).strip():
            return str(provided).strip()
        for row in store.rows("station"):
            if row.get("站点代码") == station_code:
                return str(row.get("所属区域") or "未登记区域")
        return "未登记区域"

    def submit_batch(
        self,
        batch_no: str,
        stations: list[dict[str, Any]],
        withdrawn: list[str] | None = None,
        operator: str = "值班组",
        withdrawer: str = "值班分析员",
    ) -> dict[str, Any]:
        """值班组按批次一次签认本轮所选站点结论。

        - 仅处理 stations 列出的站点，本批次其他行与其他批次同名区域结论保持不变；
        - 同一（批次, 站点）重复提交时更新原行，不重复建行；
        - withdrawn 中的站点视为批次提交时被另一分析员撤回，状态记为「已撤回」。
        """
        withdrawn_set = {str(code).strip() for code in (withdrawn or [])}
        rows = store.rows(self.MODULE)
        today = datetime.now().strftime("%Y-%m-%d")
        created = updated = 0
        signed: list[str] = []
        withdrawn_codes: list[str] = []
        for item in stations:
            code = str(item.get("站点代码", "")).strip()
            if not code:
                continue
            conclusion = str(item.get("恶化结论", "")).strip()
            version = str(item.get("结论版本") or "V1").strip()
            region = self._region_of(code, item.get("区域名称"))
            is_withdrawn = code in withdrawn_set
            status = "已撤回" if is_withdrawn else "已签认"
            handler = withdrawer if is_withdrawn else operator
            remark = (
                f"批次提交时由{withdrawer}撤回原结论，允许单独补签"
                if is_withdrawn else f"批次{batch_no}统一签认"
            )
            existing = self._find_row(batch_no, code)
            if existing is None:
                next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
                rows.append({
                    "id": next_id,
                    "批次编号": batch_no,
                    "站点代码": code,
                    "区域名称": region,
                    "恶化结论": conclusion,
                    "结论版本": version,
                    "签认人员": handler,
                    "签认日期": today,
                    "备注说明": remark,
                    "status": status,
                    "pending": is_withdrawn,
                    "abnormal": is_withdrawn,
                })
                created += 1
            else:
                existing.update({
                    "区域名称": region,
                    "恶化结论": conclusion,
                    "结论版本": version,
                    "签认人员": handler,
                    "签认日期": today,
                    "备注说明": remark,
                    "status": status,
                    "pending": is_withdrawn,
                    "abnormal": is_withdrawn,
                })
                updated += 1
            (withdrawn_codes if is_withdrawn else signed).append(code)
        return {
            "批次编号": batch_no,
            "已签认": signed,
            "已撤回": withdrawn_codes,
            "新建": created,
            "更新": updated,
            "说明": "本批次仅处理所选站点；同名区域其他批次结论保持各自签认；重复提交按站点更新不重复建行",
        }

    def resign_station(
        self,
        batch_no: str,
        station_code: str,
        conclusion: str = "",
        version: str = "",
        operator: str = "值班组",
    ) -> tuple[dict[str, Any] | None, str]:
        """对已撤回的站点结论单独补签新版本。"""
        row = self._find_row(batch_no, station_code)
        if row is None:
            return None, f"批次{batch_no}中不存在站点{station_code}的结论记录"
        if row.get("status") != "已撤回":
            return None, f"站点{station_code}当前状态「{row.get('status')}」，仅已撤回结论可补签"
        row["恶化结论"] = conclusion.strip() if conclusion.strip() else row.get("恶化结论")
        row["结论版本"] = version.strip() if version.strip() else self._bump_version(row.get("结论版本"))
        row["签认人员"] = operator
        row["签认日期"] = datetime.now().strftime("%Y-%m-%d")
        row["备注说明"] = f"补签{row['结论版本']}替代原撤回结论"
        row["status"] = "已签认"
        row["pending"] = False
        row["abnormal"] = False
        return row, f"站点{station_code}已补签{row['结论版本']}"

    def approved_conclusions(self, batch_no: str | None = None) -> list[dict[str, Any]]:
        """当前允许气象报告引用的站点结论（仅已签认）。"""
        return [
            row for row in store.rows(self.MODULE)
            if row.get("status") == "已签认"
            and (batch_no is None or row.get("批次编号") == batch_no)
        ]
