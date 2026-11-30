"""气象报告领域服务：报告生成、航线影响评估与分发联动。

区域气象报告的签发受恶化评估批签单约束：
- 只能从气象报告提交区域签发申请，且仅批签单「已签认」的站点结论可写入报告；
- 已撤回的结论不得写为确定结果，只能列入「未采用」说明；
- 已签发的区域报告列清此次覆盖范围和实际采用版本；
- 申请未办结时可在原申请继续办理（如撤回站补签后），无需另开一轮。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReportService(BaseModuleService):
    MODULE = "report"
    ENTITY = "报告单"
    OPERATION_TERM = "签发生效"
    LIST_FIELDS = ["报告类型", "发布单位", "有效时段", "影响范围", "签发人员", "签发日期", "报告状态", "备注说明"]
    REQUIRED_FIELDS = ["报告类型", "发布单位", "有效时段"]
    STATUS_ORDER = ["草稿", "待签发", "已生效", "已废止"]
    ACTION_RULES = {"签发生效": "已生效", "修订内容": "待签发", "废止报告": "已废止"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """区域签发申请的「签发生效」改为按批签单启用本轮剩余站点。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is not None and action == "签发生效" and entry.get("申请站点"):
            result, message = self.activate_regional_report(entry_id)
            if result is None or not result["request"].get("已采用站点"):
                return None, message
            return result["request"], message
        return super().run_action(entry_id, action)

    # ---- 区域报告签发（受恶化评估批签单约束） ----

    @staticmethod
    def _signoff_row(batch_no: str, station_code: str) -> dict[str, Any] | None:
        for row in store.rows("det_signoff"):
            if row.get("批次编号") == batch_no and row.get("站点代码") == station_code:
                return row
        return None

    def _station_eligibility(self, batch_no: str, stations: list[str]) -> list[dict[str, Any]]:
        """按批签单核对各站结论是否允许签发。"""
        result = []
        for code in stations:
            row = self._signoff_row(batch_no, code)
            if row is None:
                result.append({"站点代码": code, "可否签发": "否", "原因": f"批签单{batch_no}未覆盖该站"})
            elif row.get("status") == "已签认":
                result.append({
                    "站点代码": code,
                    "区域名称": row.get("区域名称"),
                    "结论版本": row.get("结论版本"),
                    "可否签发": "是",
                })
            elif row.get("status") == "已撤回":
                result.append({
                    "站点代码": code,
                    "区域名称": row.get("区域名称"),
                    "可否签发": "否",
                    "原因": "结论已撤回，需补签新版后方可引用",
                })
            else:
                result.append({
                    "站点代码": code,
                    "区域名称": row.get("区域名称"),
                    "可否签发": "否",
                    "原因": f"结论状态「{row.get('status')}」尚未签认",
                })
        return result

    def request_regional_issuance(
        self,
        batch_no: str,
        stations: list[str],
        publisher: str = "气象中心",
        valid_period: str | None = None,
        issuer: str = "签派员",
    ) -> dict[str, Any]:
        """从气象报告提交区域报告签发申请，可发布区域以批签单已签认结论为限。"""
        rows = store.rows(self.MODULE)
        next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {
            "id": next_id,
            "报告类型": "区域气象报告",
            "发布单位": publisher,
            "有效时段": valid_period or datetime.now().strftime("%Y-%m-%d"),
            "影响范围": "待启用",
            "签发人员": issuer,
            "签发日期": "",
            "报告状态": "待签发",
            "备注说明": f"签发申请REQ-{next_id};依据批签单{batch_no};申请站点:{','.join(stations)}",
            "status": "待签发",
            "pending": True,
            "abnormal": False,
            "批次编号": batch_no,
            "申请站点": list(stations),
            "已采用站点": [],
            "未采用站点": [],
        }
        rows.append(entry)
        return {"request": entry, "preview": self._station_eligibility(batch_no, list(stations))}

    def activate_regional_report(
        self, report_id: int, stations: list[str] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """签派员启用区域结果：仅批签单已签认的站点结论可写入区域报告。

        返回 (结果, 说明)；结果中列出当前可用区域、被撤回站点与后续办理方式。
        """
        entry = store.find(self.MODULE, report_id)
        if entry is None:
            return None, f"报告单 {report_id} 不存在或已归档"
        requested = entry.get("申请站点")
        if not requested:
            return None, "该报告单不是区域签发申请，无法按批签单启用"
        batch_no = str(entry.get("批次编号", ""))
        adopted: list[dict[str, Any]] = entry.setdefault("已采用站点", [])
        rejected: list[dict[str, Any]] = entry.setdefault("未采用站点", [])
        adopted_codes = [s["站点代码"] for s in adopted]
        targets = list(stations) if stations else [c for c in requested if c not in adopted_codes]
        adopted_now: list[dict[str, Any]] = []
        rejected_now: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for code in targets:
            if code in adopted_codes:
                skipped.append({"站点代码": code, "说明": "已采用，无需重复启用"})
                continue
            if code not in requested:
                rejected_now.append({"站点代码": code, "原因": "不在本申请站点范围内"})
                continue
            row = self._signoff_row(batch_no, code)
            if row is not None and row.get("status") == "已签认":
                adopted.append({
                    "站点代码": code,
                    "区域名称": row.get("区域名称", "未登记区域"),
                    "恶化结论": row.get("恶化结论", ""),
                    "结论版本": row.get("结论版本", ""),
                })
                adopted_codes.append(code)
                adopted_now.append({
                    "站点代码": code,
                    "区域名称": row.get("区域名称"),
                    "结论版本": row.get("结论版本"),
                })
                rejected[:] = [r for r in rejected if r.get("站点代码") != code]
            else:
                if row is None:
                    reason = f"批签单{batch_no}未覆盖该站"
                elif row.get("status") == "已撤回":
                    reason = "结论已撤回，需补签新版后方可引用"
                else:
                    reason = f"结论状态「{row.get('status')}」尚未签认"
                existing = next((r for r in rejected if r.get("站点代码") == code), None)
                if existing is None:
                    rejected.append({"站点代码": code, "原因": reason})
                else:
                    existing["原因"] = reason
                rejected_now.append({"站点代码": code, "原因": reason})
        # 覆盖范围与实际采用版本只来自已签认结论，撤回结论不写成确定结果
        regions = list(dict.fromkeys(s["区域名称"] for s in adopted))
        versions = ";".join(f"{s['站点代码']}:{s['结论版本']}" for s in adopted)
        entry["影响范围"] = "、".join(regions) if regions else "待启用"
        remaining = [c for c in requested if c not in adopted_codes]
        note_parts = [f"签发申请REQ-{entry['id']}", f"依据批签单{batch_no}"]
        if versions:
            note_parts.append(f"实际采用版本:{versions}")
        if rejected:
            note_parts.append("未采用:" + ",".join(f"{r['站点代码']}({r['原因']})" for r in rejected))
        note_parts.append("待启用站点:" + ",".join(remaining) if remaining else "申请站点全部启用,本申请办结")
        entry["备注说明"] = ";".join(note_parts)
        if adopted:
            entry["status"] = "已生效"
            entry["报告状态"] = "已生效"
            entry["签发日期"] = datetime.now().strftime("%Y-%m-%d")
        entry["pending"] = bool(remaining)
        entry["abnormal"] = bool(rejected)
        # 给签派员的办理说明：现在能用哪些区域、还差什么、怎么继续
        signed_pending = [
            c for c in remaining
            if (self._signoff_row(batch_no, c) or {}).get("status") == "已签认"
        ]
        withdrawn_pending = [
            c for c in remaining
            if (self._signoff_row(batch_no, c) or {}).get("status") == "已撤回"
        ]
        if not remaining:
            next_step = "申请站点已全部启用，本申请办结；如需新增区域请另开一轮签发申请"
        elif withdrawn_pending:
            next_step = (
                f"站点{','.join(withdrawn_pending)}结论已撤回，补签新版后可在本申请继续启用，无需另开一轮"
            )
        else:
            next_step = "可在本申请继续启用其余已签认站点"
        message_parts = []
        if adopted_now:
            message_parts.append(
                "已启用区域:" + "、".join(
                    f"{a['区域名称']}({a['站点代码']}:{a['结论版本']})" for a in adopted_now
                )
            )
        if rejected_now:
            message_parts.append(
                "未启用:" + "、".join(f"{r['站点代码']}({r['原因']})" for r in rejected_now)
            )
        if skipped:
            message_parts.append("、".join(f"{s['站点代码']}{s['说明']}" for s in skipped))
        message_parts.append(f"当前可用区域:{'、'.join(regions) if regions else '无'}")
        message_parts.append(next_step)
        result = {
            "request": entry,
            "本次启用": adopted_now,
            "本次未启用": rejected_now,
            "跳过": skipped,
            "当前可用区域": regions,
            "已签认待启用": signed_pending,
            "后续办理": next_step,
        }
        return result, ";".join(message_parts)

    def regional_report_status(self) -> dict[str, Any]:
        """核对区域报告实际可用情况：已生效覆盖范围、实际采用版本与未办结申请。"""
        effective: list[dict[str, Any]] = []
        open_requests: list[dict[str, Any]] = []
        for row in store.rows(self.MODULE):
            if not row.get("申请站点"):
                continue
            adopted = row.get("已采用站点", [])
            item = {
                "id": row.get("id"),
                "批次编号": row.get("批次编号"),
                "影响范围": row.get("影响范围"),
                "实际采用版本": {s["站点代码"]: s["结论版本"] for s in adopted},
                "申请站点": row.get("申请站点"),
                "未采用站点": row.get("未采用站点", []),
                "签发日期": row.get("签发日期"),
                "报告状态": row.get("status"),
                "已办结": not row.get("pending"),
            }
            (effective if row.get("status") == "已生效" else open_requests).append(item)
        return {"已生效区域报告": effective, "未办结签发申请": open_requests}


    def generate_from_routes(self, route_ids: list[str]) -> dict[str, Any]:
        """基于航线列表生成汇总气象报告。"""
        route_alerts = [
            r for r in store.rows("route_alert")
            if r.get("航线编号") in route_ids
        ]
        route_summary = "; ".join(
            f"{r.get('航线编号','')}({r.get('预警等级','')}/{r.get('预警类型','')})"
            for r in route_alerts
        )
        rows = store.rows(self.MODULE)
        next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {
            "id": next_id,
            "报告类型": "航线气象报告",
            "发布单位": "气象中心",
            "有效时段": datetime.now().strftime("%Y-%m-%d"),
            "影响范围": f"{len(route_ids)}条航线",
            "签发人员": "自动生成",
            "签发日期": datetime.now().strftime("%Y-%m-%d"),
            "报告状态": "已生效",
            "备注说明": f"航线覆盖:{route_summary}",
            "status": "已生效",
            "pending": False,
            "abnormal": any(r.get("预警等级") in ("红色", "橙色") for r in route_alerts),
        }
        rows.append(entry)
        return entry

    def get_effective_reports(self) -> list[dict[str, Any]]:
        """获取当前有效的报告清单。"""
        return [
            r for r in store.rows(self.MODULE)
            if r.get("status") == "已生效"
        ]

    def auto_expire_old_reports(self, days_old: int = 30) -> int:
        """自动废止超过指定天数的已生效报告。"""
        import datetime as dt
        from datetime import timedelta
        cutoff = dt.date.today() - timedelta(days=days_old)
        count = 0
        for r in store.rows(self.MODULE):
            if r.get("status") != "已生效":
                continue
            try:
                issue_date = dt.date.fromisoformat(r.get("签发日期", "1970-01-01"))
            except (ValueError, TypeError):
                continue
            if issue_date <= cutoff:
                r["status"] = "已废止"
                r["pending"] = False
                count += 1
        return count