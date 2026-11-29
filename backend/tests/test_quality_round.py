"""水质预警原轮次办理测试。

覆盖叙述场景：
- 触发证据收拢为共用组装，pH 上下界/低溶解氧/高氨氮比较方向不变，未确认规则不参与；
- 同一轮命中多项规则，第二张草稿写入时中断，维护阈值后从原检测续办；
- 续办只认原轮快照阈值，不按新阈值凑事件，不抹掉已签发事件；
- 第二张事件先凭原轮凭据领船、第一张再交回回港凭据；
- 补办时刻负责事件、可开始复测事件、缺失草稿追回三类查询。
"""
from __future__ import annotations

import pytest

from app.services.quality_round import (
    ROUND_COMPLETED,
    ROUND_INTERRUPTED,
)


class TestThresholdEvidenceRefactor:
    """触发证据收拢后行为与字段保持不变。"""

    def test_multi_hit_order_and_shared_evidence_fields(self, engine, store):
        """一笔检查命中多项规则时，命中顺序与证据字段统一。"""
        quality = store.find("water_quality", 2)
        triggered = engine.check_water_quality_threshold(quality, store.rows("alert_rule"))
        assert [t["rule_id"] for t in triggered] == [1, 2, 3]
        expected_keys = {
            "rule_id", "rule_indicator", "threshold",
            "actual_value", "trigger_level", "notify_target",
        }
        for evidence in triggered:
            assert set(evidence.keys()) == expected_keys
            assert isinstance(evidence["threshold"], float)
            assert isinstance(evidence["actual_value"], float)

    def test_ph_keeps_lower_and_upper_bounds(self, engine, store):
        """pH 同时保留下界与上界两个比较方向。"""
        rules = store.rows("alert_rule")
        # 低 pH：5.8 < 6.0 触发
        low_ph = engine.check_water_quality_threshold(store.find("water_quality", 2), rules)
        assert {"rule_indicator": "pH值", "actual_value": 5.8} in [
            {"rule_indicator": t["rule_indicator"], "actual_value": t["actual_value"]}
            for t in low_ph
        ]
        # 高 pH：构造 9.6 > 9.0 触发
        high_entry = dict(store.find("water_quality", 3), **{"pH值": "9.6"})
        high_hit = engine.check_water_quality_threshold(high_entry, rules)
        assert any(t["rule_indicator"] == "pH值" and t["actual_value"] == 9.6 for t in high_hit)
        # 区间内 pH=8.9 不触发
        band_entry = dict(store.find("water_quality", 3), **{"pH值": "8.9"})
        assert not [t for t in engine.check_water_quality_threshold(band_entry, rules)
                    if t["rule_indicator"] == "pH值"]

    def test_low_do_and_high_ammonia_directions(self, engine, store):
        """溶解氧就低、氨氮就高的比较方向不变。"""
        triggered = engine.check_water_quality_threshold(
            store.find("water_quality", 2), store.rows("alert_rule"))
        do_hit = next(t for t in triggered if t["rule_indicator"] == "溶解氧")
        nh3_hit = next(t for t in triggered if t["rule_indicator"] == "氨氮浓度")
        assert do_hit["actual_value"] < do_hit["threshold"]  # 3.2 < 4.0
        assert nh3_hit["actual_value"] > nh3_hit["threshold"]  # 2.85 > 1.5

    def test_unconfirmed_rule_never_participates(self, engine, store):
        """草稿态藻类密度规则不参与判定。"""
        quality = dict(store.find("water_quality", 4), **{"藻类密度": "9999"})
        triggered = engine.check_water_quality_threshold(quality, store.rows("alert_rule"))
        assert all(t["rule_indicator"] != "藻类密度" for t in triggered)
        # 快照里仍留痕，状态为草稿
        round_row = engine.run_quality_alert_round(4)
        algae_snapshot = next(s for s in round_row["rule_snapshot"] if s["indicator"] == "藻类密度")
        assert algae_snapshot["status"] == "草稿"

    def test_normal_quality_still_no_trigger(self, engine, store):
        """正常水质不触发，且不产生轮次事件。"""
        triggered = engine.check_water_quality_threshold(
            store.find("water_quality", 3), store.rows("alert_rule"))
        assert triggered == []
        round_row = engine.run_quality_alert_round(3)
        assert round_row["triggered_rules"] == []
        assert round_row["round_status"] == ROUND_COMPLETED


class TestRoundInterruptionAndResume:
    """中断、阈值漂移与原轮续办。"""

    def test_second_draft_write_interrupts_round(self, engine, store):
        """第一张事件已接走，第二张草稿写入时中断。"""
        before = len(store.rows("alert_event"))
        with pytest.raises(Exception, match="草稿后中断"):
            engine.run_quality_alert_round(2, fail_after_events=1)

        round_row = engine.get_quality_alert_round(2)
        assert round_row["round_status"] == ROUND_INTERRUPTED
        assert len(round_row["event_links"]) == 1
        assert len(round_row["missing_rule_ids"]) == 2
        # 第一张草稿已落库，第二张未生成
        assert len(store.rows("alert_event")) == before + 1
        first_event = store.find("alert_event", round_row["event_links"][0]["event_id"])
        assert first_event["超标指标"] == "氨氮浓度"
        # 中断后可核对已完成与缺失草稿
        completed = engine.list_round_completed_drafts(2)
        missing = engine.list_round_missing_drafts(2)
        assert [e["超标指标"] for e in completed] == ["氨氮浓度"]
        assert [m["rule_indicator"] for m in missing] == ["溶解氧", "pH值"]

    def test_resume_uses_snapshot_threshold_after_rule_change(self, engine, store):
        """运维改阈值后续办，缺失事件仍按原轮实际检测阈值补齐。"""
        with pytest.raises(Exception, match="草稿后中断"):
            engine.run_quality_alert_round(2, fail_after_events=1)

        # 运维把氨氮阈值收紧到 1.0、溶解氧阈值放宽到 2.0（新阈值下 DO 3.2 不再超标）
        store.find("alert_rule", 1)["预警阈值"] = "1.0"
        store.find("alert_rule", 2)["预警阈值"] = "2.0"

        round_row = engine.resume_quality_alert_round(2)
        assert round_row["round_status"] == ROUND_COMPLETED
        assert round_row["missing_rule_ids"] == []
        # 三张事件齐了，顺序仍是原轮命中顺序
        indicators = [link["rule_indicator"] for link in round_row["event_links"]]
        assert indicators == ["氨氮浓度", "溶解氧", "pH值"]

        # 新阈值没有给原轮凑事件：DO 事件阈值仍是原快照的 4.0
        do_evidence = next(t for t in round_row["triggered_rules"] if t["rule_indicator"] == "溶解氧")
        assert do_evidence["threshold"] == 4.0
        do_event = next(
            store.find("alert_event", link["event_id"])
            for link in round_row["event_links"] if link["rule_indicator"] == "溶解氧"
        )
        assert do_event["实测数值"] == "3.2"
        assert "阈值4.0" in do_event["备注说明"]

    def test_resume_does_not_overwrite_existing_events(self, engine, store):
        """续办不抹掉已经签发的第一张事件，保留其状态与字段。"""
        with pytest.raises(Exception, match="草稿后中断"):
            engine.run_quality_alert_round(2, fail_after_events=1)
        round_row = engine.get_quality_alert_round(2)
        first_id = round_row["event_links"][0]["event_id"]
        first_event = store.find("alert_event", first_id)
        # 第一张走受理中流程并签发
        first_event["status"] = "待确认"
        from app.services import service_for
        issued, _ = service_for("alert_event").run_action(first_id, "签发预警")
        assert issued["status"] == "已确认"

        engine.resume_quality_alert_round(2)
        again = store.find("alert_event", first_id)
        assert again["status"] == "已确认"
        assert again["超标指标"] == "氨氮浓度"
        # 没有为第一张重复建事件
        ammonia_events = [
            link for link in engine.get_quality_alert_round(2)["event_links"]
            if link["rule_indicator"] == "氨氮浓度"
        ]
        assert len(ammonia_events) == 1

    def test_event_fields_and_types_preserved(self, engine, store):
        """触发规则结果与预警事件字段名称、取值类型保持现状。"""
        round_row = engine.run_quality_alert_round(5)  # 命中 DO、氨氮
        assert [t["rule_id"] for t in round_row["triggered_rules"]] == [1, 2]
        event = store.find("alert_event", round_row["event_links"][0]["event_id"])
        for field in ["超标指标", "实测数值", "所属水域", "触发时刻", "登记编号",
                      "负责人", "生效版本", "备注说明", "status", "pending", "abnormal"]:
            assert field in event
        assert isinstance(event["实测数值"], str)
        assert event["abnormal"] is True
        assert event["_source_quality_id"] == 5

    def test_recovery_plan_for_missing_drafts(self, engine, store):
        """未办成草稿可追回，追回方案指向原轮续办。"""
        with pytest.raises(Exception, match="草稿后中断"):
            engine.run_quality_alert_round(2, fail_after_events=2)
        plan = engine.get_round_recovery_plan(2)
        assert plan["resumable"] is True
        assert [m["rule_indicator"] for m in plan["missing_drafts"]] == ["pH值"]
        assert plan["recover_with"] == "resume_round"

        engine.resume_quality_alert_round(2)
        assert engine.get_round_recovery_plan(2)["resumable"] is False

    def test_event_can_trace_back_to_source_round(self, engine, store):
        """受理中草稿签发后可回查原轮次。"""
        round_row = engine.run_quality_alert_round(5)
        event_id = round_row["event_links"][0]["event_id"]
        traced = engine.get_quality_round_by_event(event_id)
        assert traced is not None
        assert traced["quality_id"] == 5


class TestRetestBoatVoucherFlow:
    """第二张先领船、第一张再交回港凭据。"""

    def _interrupted_round(self, engine):
        with pytest.raises(Exception, match="草稿后中断"):
            engine.run_quality_alert_round(2, fail_after_events=1)
        round_row = engine.get_quality_alert_round(2)
        engine.resume_quality_alert_round(2)
        return round_row

    def test_full_boat_handoff_sequence(self, engine, store):
        round_row = self._interrupted_round(engine)
        first_event_id = round_row["event_links"][0]["event_id"]
        second_event_id = round_row["event_links"][1]["event_id"]
        third_event_id = round_row["event_links"][2]["event_id"]

        # 失败前第一张事件已接走本轮唯一复测船，回港回执仍在路上
        engine.dispatch_retest_boat(2, "复测船-苏航08", first_event_id)
        status = engine.get_retest_boat_status(2)
        assert status["responsible_event_id"] == first_event_id
        assert status["return_receipt_event_id"] is None
        assert status["retest_ready"] is False

        # 阈值更新后向第二张补发只限原轮的派船凭据
        engine.issue_round_boat_voucher(2, second_event_id)
        # 续办时先让第二张领船
        engine.claim_retest_boat_with_voucher(2, second_event_id)
        status = engine.get_retest_boat_status(2)
        assert status["responsible_event_id"] == second_event_id
        assert status["voucher_scope"].startswith("仅限原轮次")
        # 第一张回执尚未交回，复测还不能开始
        assert status["retest_ready"] is False

        # 再让第一张交回回港凭据（它已不持船，但回执仍由原接船方交回）
        engine.return_boat_receipt(2, first_event_id)
        status = engine.get_retest_boat_status(2)
        assert status["return_receipt_event_id"] == first_event_id
        assert status["retest_ready"] is True
        assert status["retest_start_event_id"] == second_event_id
        # 回执不能重复提交
        with pytest.raises(ValueError):
            engine.return_boat_receipt(2, first_event_id)

    def test_boat_cannot_be_dispatched_twice(self, engine, store):
        self._interrupted_round(engine)
        first_id = engine.get_quality_alert_round(2)["event_links"][0]["event_id"]
        second_id = engine.get_quality_alert_round(2)["event_links"][1]["event_id"]
        engine.dispatch_retest_boat(2, "复测船-苏航08", first_id)
        with pytest.raises(ValueError):
            engine.dispatch_retest_boat(2, "复测船-苏航08", second_id)

    def test_voucher_only_for_same_round_event(self, engine, store):
        self._interrupted_round(engine)
        with pytest.raises(ValueError):
            engine.issue_round_boat_voucher(2, 99999)
        round_row = engine.get_quality_alert_round(2)
        second_id = round_row["event_links"][1]["event_id"]
        # 未发凭据不能领船
        with pytest.raises(ValueError):
            engine.claim_retest_boat_with_voucher(2, second_id)

    def test_receipt_requires_dispatched_boat(self, engine, store):
        self._interrupted_round(engine)
        ids = [link["event_id"] for link in engine.get_quality_alert_round(2)["event_links"]]
        # 船未派出时不能交回港凭据
        with pytest.raises(ValueError):
            engine.return_boat_receipt(2, ids[0])
        engine.dispatch_retest_boat(2, "复测船-苏航08", ids[0])
        engine.issue_round_boat_voucher(2, ids[1])
        engine.claim_retest_boat_with_voucher(2, ids[1])
        # 第一张交回回执后不能重复提交
        engine.return_boat_receipt(2, ids[0])
        with pytest.raises(ValueError):
            engine.return_boat_receipt(2, ids[0])


class TestCheckQualityThresholdAPI:
    """用现有 check-quality-threshold 样本核对回包。"""

    def test_check_quality_threshold_response_unchanged(self, client):
        response = client.post("/api/biz/check-quality-threshold/2")
        assert response.status_code == 200
        data = response.json()
        assert data["quality_id"] == 2
        assert data["rules_checked"] == 4
        assert data["triggered_count"] == 3
        assert [r["rule_indicator"] for r in data["triggered_rules"]] == [
            "氨氮浓度", "溶解氧", "pH值"]
        assert len(data["events_created"]) == 3
        assert all("超标指标" in event and "实测数值" in event for event in data["events_created"])

    def test_repeated_call_is_idempotent_same_round(self, client):
        first = client.post("/api/biz/check-quality-threshold/2").json()
        second = client.post("/api/biz/check-quality-threshold/2").json()
        assert first["triggered_rules"] == second["triggered_rules"]
        assert [e["id"] for e in first["events_created"]] == \
               [e["id"] for e in second["events_created"]]

    def test_round_detail_recovery_and_boat_apis(self, client, store):
        # 直接通过引擎制造中断轮
        from app import business_engine
        with pytest.raises(Exception, match="草稿后中断"):
            business_engine.run_quality_alert_round(4, fail_after_events=1)

        detail = client.get("/api/biz/quality-alert-round/4")
        assert detail.status_code == 200
        body = detail.json()
        assert body["round"]["round_status"] == ROUND_INTERRUPTED
        assert len(body["completed_drafts"]) == 1
        assert body["recovery_plan"]["resumable"] is True

        # 阈值变更后续办
        store.find("alert_rule", 1)["预警阈值"] = "0.5"
        resumed = client.post("/api/biz/resume-quality-alert-round/4")
        assert resumed.status_code == 200
        assert resumed.json()["round_status"] == ROUND_COMPLETED

        round_row = business_engine.get_quality_alert_round(4)
        first_id, second_id = (link["event_id"] for link in round_row["event_links"][:2])

        # 派船 → 凭据 → 领船 → 回执 的 HTTP 流程
        r = client.post("/api/biz/quality-alert-round/4/dispatch-boat",
                        json={"event_id": first_id, "boat_id": "复测船-苏航08"})
        assert r.status_code == 200
        r = client.post("/api/biz/quality-alert-round/4/boat-voucher",
                        json={"event_id": second_id})
        assert r.status_code == 200
        r = client.post("/api/biz/quality-alert-round/4/claim-boat",
                        json={"event_id": second_id})
        assert r.status_code == 200
        r = client.post("/api/biz/quality-alert-round/4/return-receipt",
                        json={"event_id": first_id})
        assert r.status_code == 200

        status = client.get("/api/biz/quality-alert-round/4/retest-status").json()
        assert status["responsible_event_id"] == second_id
        assert status["return_receipt_event_id"] == first_id
        assert status["retest_ready"] is True
        assert status["retest_start_event_id"] == second_id

        # 事件回查原轮
        traced = client.get(f"/api/biz/alert-event/{second_id}/source-round")
        assert traced.status_code == 200
        assert traced.json()["round"]["quality_id"] == 4

    def test_internal_round_table_not_exposed_as_module(self, client, store):
        """内部轮次表不改变18模块清单、健康检查与通用资源接口。"""
        from app import business_engine
        business_engine.run_quality_alert_round(2)
        assert "quality_round" not in store.module_names()
        assert len(store.module_names()) == 18

        health = client.get("/api/health").json()
        assert health["modules"] == 18
        overview = client.get("/api/overview").json()
        assert len(overview["modules"]) == 18
        # 通用资源路由不暴露内部表
        assert client.get("/api/quality_round").status_code == 404
