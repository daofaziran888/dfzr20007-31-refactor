"""水质预警原轮次办理服务。

承载“同一轮检测命中多项规则”的可恢复办理过程：

- 收拢 check_water_quality_threshold 的触发规则结果，组装时一次性抽取
  原轮次业务证据（规则阈值快照），后续续办只消费快照，不按新阈值重算；
- 多张预警草稿逐条写入，中途中断后可从原检测续办，已签发/已生成的事件
  不会被抹掉，缺失的草稿按原顺序补齐；
- 记录本轮换用的复测船与“只限原轮”的派船凭据，支持领船、交回回港回执
  与复测可开始判定。

轮次状态保存在内存仓库的 quality_round 表中（不纳入18个业务模块，
不影响模块健康检查与种子完整性）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.business_engine import auto_create_alert_event, check_water_quality_threshold
from app.store import store

ROUND_TABLE = "quality_round"

# 轮次状态：办理中 → 已中断（草稿未写完）→ 已完成（草稿全部写完）
ROUND_IN_PROGRESS = "办理中"
ROUND_INTERRUPTED = "已中断"
ROUND_COMPLETED = "已完成"


class RoundWriteInterrupted(RuntimeError):
    """模拟试算回包途中草稿写入中断：抛出前轮次状态已落库。"""


class QualityRoundService:
    """一轮水质预警核对的状态机，全部状态落在 store 的 quality_round 表。"""

    # ----------------------------------------------------------
    # 轮次读写
    # ----------------------------------------------------------
    def _rows(self) -> list[dict[str, Any]]:
        return store.rows(ROUND_TABLE)

    def get_round(self, quality_id: int) -> dict[str, Any] | None:
        for round_row in self._rows():
            if round_row.get("quality_id") == quality_id:
                return round_row
        return None

    def get_round_by_event(self, event_id: int) -> dict[str, Any] | None:
        """预警事件反查所属原轮次。"""
        for round_row in self._rows():
            if any(link.get("event_id") == event_id for link in round_row.get("event_links", [])):
                return round_row
        return None

    # ----------------------------------------------------------
    # 首轮办理：收拢结果 + 原轮证据快照 + 草稿逐条写入
    # ----------------------------------------------------------
    def run_round(
        self,
        quality_entry: dict[str, Any],
        *,
        fail_after_events: int | None = None,
    ) -> dict[str, Any]:
        """对一轮检测执行预警核对并逐张写入预警草稿。

        fail_after_events 用于复现“回包途中第二张草稿没能写完”：
        写完指定数量的事件后抛出 RoundWriteInterrupted，轮次标记为已中断，
        已写入的事件保留。正常办理不传该参数。
        """
        quality_id = int(quality_entry.get("id", 0))
        existing = self.get_round(quality_id)
        if existing is not None:
            # 同一轮不重复组装：已办过的直接回查，不重算、不补事件
            return existing

        alert_rules = store.rows("alert_rule")
        triggered = check_water_quality_threshold(quality_entry, alert_rules)

        round_row = {
            "round_id": max((int(r.get("round_id", 0)) for r in self._rows()), default=0) + 1,
            "quality_id": quality_id,
            "quality_code": quality_entry.get("登记编号", ""),
            "water_name": quality_entry.get("所属水域", "未知"),
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "rules_checked": len(alert_rules),
            "round_status": ROUND_IN_PROGRESS,
            # 原轮次业务证据：触发时规则的阈值/等级/通知对象原样固化
            "rule_snapshot": [self._snapshot_rule(rule) for rule in alert_rules],
            "triggered_rules": [dict(evidence) for evidence in triggered],
            "event_links": [],
            "missing_rule_ids": [evidence["rule_id"] for evidence in triggered],
            # 复测船与派船凭据
            "boat_id": None,
            "boat_holder_event_id": None,
            "return_receipt_event_id": None,
            "voucher_event_id": None,
            "voucher_scope": None,
        }
        self._rows().append(round_row)

        self._write_events(quality_entry, round_row, fail_after_events=fail_after_events)
        return round_row

    def resume_round(
        self,
        quality_entry: dict[str, Any],
        *,
        fail_after_events: int | None = None,
    ) -> dict[str, Any]:
        """从原检测详情页续办：只按原轮快照补齐缺失草稿，绝不按新阈值重算。"""
        quality_id = int(quality_entry.get("id", 0))
        round_row = self.get_round(quality_id)
        if round_row is None:
            # 没有可续办的原轮，按首轮办理
            return self.run_round(quality_entry, fail_after_events=fail_after_events)

        self._write_events(quality_entry, round_row, fail_after_events=fail_after_events)
        return round_row

    def _write_events(
        self,
        quality_entry: dict[str, Any],
        round_row: dict[str, Any],
        *,
        fail_after_events: int | None,
    ) -> None:
        """按触发规则命中顺序逐张写草稿；已生成的跳过，缺的按快照补齐。"""
        existing_rule_ids = {link.get("rule_id") for link in round_row["event_links"]}
        for evidence in round_row["triggered_rules"]:
            rule_id = evidence["rule_id"]
            if rule_id in existing_rule_ids:
                continue

            event = auto_create_alert_event(quality_entry, evidence)
            # 回链原轮次，支持预警事件回查来自哪一轮实际检测
            event["_source_quality_id"] = round_row["quality_id"]
            event["_source_rule_id"] = rule_id
            round_row["event_links"].append({
                "event_id": event["id"],
                "rule_id": rule_id,
                "rule_indicator": evidence["rule_indicator"],
            })
            round_row["missing_rule_ids"] = [
                rid for rid in round_row["missing_rule_ids"] if rid != rule_id
            ]

            if fail_after_events is not None and len(round_row["event_links"]) >= fail_after_events:
                round_row["round_status"] = ROUND_INTERRUPTED
                raise RoundWriteInterrupted(
                    f"轮次{round_row['round_id']}在写入第{len(round_row['event_links'])}张"
                    "预警草稿后中断"
                )

        round_row["round_status"] = (
            ROUND_COMPLETED if not round_row["missing_rule_ids"] else ROUND_INTERRUPTED
        )

    @staticmethod
    def _snapshot_rule(rule: dict[str, Any]) -> dict[str, Any]:
        """固化核对时刻的规则证据，未确认规则同样留痕但不参与判定。"""
        return {
            "rule_id": rule.get("id"),
            "indicator": rule.get("指标名称", ""),
            "threshold": rule.get("预警阈值", ""),
            "trigger_level": rule.get("触发等级", ""),
            "notify_target": rule.get("通知对象", ""),
            "status": rule.get("status", ""),
        }

    # ----------------------------------------------------------
    # 草稿核对与追回
    # ----------------------------------------------------------
    def completed_drafts(self, quality_id: int) -> list[dict[str, Any]]:
        """原轮已生成的预警草稿/事件。"""
        round_row = self.get_round(quality_id)
        if round_row is None:
            return []
        return [
            store.find("alert_event", link["event_id"])
            for link in round_row.get("event_links", [])
            if store.find("alert_event", link["event_id"]) is not None
        ]

    def missing_drafts(self, quality_id: int) -> list[dict[str, Any]]:
        """原轮尚未办成的草稿（来自原快照触发结果，供检测员追回）。"""
        round_row = self.get_round(quality_id)
        if round_row is None:
            return []
        return [
            dict(evidence)
            for evidence in round_row.get("triggered_rules", [])
            if evidence["rule_id"] in round_row.get("missing_rule_ids", [])
        ]

    def recovery_plan(self, quality_id: int) -> dict[str, Any]:
        """未办成草稿的追回方案：续办时按原轮快照补齐，不使用新阈值。"""
        round_row = self.get_round(quality_id)
        if round_row is None:
            return {"quality_id": quality_id, "resumable": False, "missing_drafts": []}
        missing = self.missing_drafts(quality_id)
        return {
            "quality_id": quality_id,
            "round_id": round_row["round_id"],
            "round_status": round_row["round_status"],
            "resumable": round_row["round_status"] != ROUND_COMPLETED and bool(missing),
            "missing_drafts": missing,
            "recover_with": "resume_round",
            "note": "按原轮次规则快照补齐缺失草稿，后续阈值调整不影响本轮",
        }

    # ----------------------------------------------------------
    # 复测船与派船凭据（同船可被两张事件先后使用）
    # ----------------------------------------------------------
    def dispatch_boat(self, quality_id: int, boat_id: str, event_id: int) -> dict[str, Any]:
        """首张事件接走本轮唯一复测船。"""
        round_row = self._require_round(quality_id)
        if round_row.get("boat_holder_event_id") is not None:
            raise ValueError(
                f"复测船{round_row.get('boat_id')}已被事件"
                f"{round_row['boat_holder_event_id']}接走，不能重复派船"
            )
        round_row["boat_id"] = boat_id
        round_row["boat_holder_event_id"] = event_id
        return round_row

    def issue_round_voucher(self, quality_id: int, event_id: int) -> dict[str, Any]:
        """阈值更新后向第二张事件补发一份只限原轮的派船凭据。"""
        round_row = self._require_round(quality_id)
        if not any(link["event_id"] == event_id for link in round_row["event_links"]):
            raise ValueError(f"事件{event_id}不属于原轮次{round_row['round_id']}，不能发凭据")
        round_row["voucher_event_id"] = event_id
        round_row["voucher_scope"] = f"仅限原轮次{round_row['round_id']}（检测{round_row['quality_id']}）"
        return round_row

    def claim_boat_with_voucher(self, quality_id: int, event_id: int) -> dict[str, Any]:
        """续办时第二张事件凭原轮凭据领船（第一张回港回执仍在路上也可领）。"""
        round_row = self._require_round(quality_id)
        if round_row.get("voucher_event_id") != event_id:
            raise ValueError("该事件未持有本轮派船凭据，不能领船")
        if round_row.get("boat_holder_event_id") is None:
            raise ValueError("本轮复测船尚未派出，无船可领")
        round_row["boat_holder_event_id"] = event_id
        return round_row

    def return_boat_receipt(self, quality_id: int, event_id: int) -> dict[str, Any]:
        """第一张事件交回回港凭据（回执到达）。

        第二张已凭原轮凭据领船后，船的持有方变更为第二张，但回港回执仍由
        最早接走船的第一张事件交回，因此回执校验与当前持船人解耦。
        """
        round_row = self._require_round(quality_id)
        if round_row.get("boat_id") is None:
            raise ValueError("本轮复测船尚未派出，没有回港凭据可交")
        if round_row.get("return_receipt_event_id") is not None:
            raise ValueError("回港凭据已交回，不能重复提交")
        round_row["return_receipt_event_id"] = event_id
        return round_row

    def retest_status(self, quality_id: int) -> dict[str, Any]:
        """补办时刻查询：负责事件、哪张能开始复测、回执状态。"""
        round_row = self._require_round(quality_id)
        holder = round_row.get("boat_holder_event_id")
        receipt_from = round_row.get("return_receipt_event_id")
        voucher_holder = round_row.get("voucher_event_id")

        # 回港凭据已交回，且当前持船事件持有原轮凭据时，复测可以开始
        can_start = (
            holder is not None
            and receipt_from is not None
            and holder == voucher_holder
        )
        return {
            "quality_id": quality_id,
            "round_id": round_row["round_id"],
            "boat_id": round_row.get("boat_id"),
            "responsible_event_id": holder,
            "voucher_event_id": voucher_holder,
            "voucher_scope": round_row.get("voucher_scope"),
            "return_receipt_event_id": receipt_from,
            "retest_ready": can_start,
            "retest_start_event_id": holder if can_start else None,
        }

    def _require_round(self, quality_id: int) -> dict[str, Any]:
        round_row = self.get_round(quality_id)
        if round_row is None:
            raise ValueError(f"检测{quality_id}不存在可办理的原轮次")
        return round_row


quality_round_service = QualityRoundService()
