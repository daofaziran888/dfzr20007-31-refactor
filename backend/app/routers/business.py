"""业务API路由：跨模块流程、预警检测、超标判定等核心业务接口。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from app.business_engine import (
    auto_create_eco_restore_from_rectify,
    auto_create_rectify_from_public_report,
    auto_create_rectify_order_from_discharge,
    auto_create_restore_check,
    check_discharge_exceedance,
    check_rectify_deadline,
    check_station_maintenance_overdue,
    claim_retest_boat_with_voucher,
    create_justice_case_from_patrol,
    create_pollution_source_from_patrol,
    create_sample_point_for_water_body,
    cross_module_dashboard,
    dispatch_retest_boat,
    get_algae_trend_for_water_body,
    get_quality_alert_round,
    get_quality_round_by_event,
    get_retest_boat_status,
    get_round_recovery_plan,
    get_station_context_for_water_quality,
    issue_round_boat_voucher,
    link_restore_check_to_water_quality,
    link_sediment_to_eco_restore,
    list_round_completed_drafts,
    list_round_missing_drafts,
    modules_for_persona,
    persona_for_module,
    resume_quality_alert_round,
    return_boat_receipt,
    run_quality_alert_round,
)
from app.schemas import BoatDispatchPayload, BoatVoucherPayload
from app.store import store

router = APIRouter(prefix="/api/biz", tags=["业务引擎"])

# ============================================================
# 仪表板
# ============================================================


@router.get("/dashboard")
def biz_dashboard() -> dict[str, Any]:
    """跨模块业务数据仪表板。"""
    return cross_module_dashboard()


# ============================================================
# 角色操作准入
# ============================================================


@router.get("/persona/{module_key}")
def module_persona(module_key: str) -> dict[str, Any]:
    """查询模块所属角色。"""
    persona = persona_for_module(module_key)
    if persona is None:
        raise HTTPException(status_code=404, detail=f"未找到模块{module_key}的角色归属")
    return {"module": module_key, "persona": persona, "modules": sorted(modules_for_persona(persona))}


# ============================================================
# 流程1：水质检测 → 预警规则交叉校验
# ============================================================


@router.post("/check-quality-threshold/{quality_id}")
def check_quality_threshold(quality_id: int) -> dict[str, Any]:
    """对指定水质检测记录运行全部预警规则，返回触发情况。

    交叉模块：水质检测 × 预警规则 → 预警事件
    触发规则结果在原轮次一次性收拢并固化规则快照，预警事件按命中顺序逐张
    写入；同一轮重复调用直接回查原轮，不按当前阈值重复组装或重复建事件。
    响应字段与历史版本保持一致。
    """
    quality_entry = store.find("water_quality", quality_id)
    if quality_entry is None:
        raise HTTPException(status_code=404, detail=f"水质检测记录{quality_id}不存在")

    round_row = run_quality_alert_round(quality_id)
    events_created = [
        store.find("alert_event", link["event_id"])
        for link in round_row["event_links"]
        if store.find("alert_event", link["event_id"]) is not None
    ]

    return {
        "quality_id": quality_id,
        "rules_checked": round_row["rules_checked"],
        "triggered_count": len(round_row["triggered_rules"]),
        "triggered_rules": round_row["triggered_rules"],
        "events_created": events_created,
    }


@router.post("/resume-quality-alert-round/{quality_id}")
def resume_quality_alert_round_api(quality_id: int) -> dict[str, Any]:
    """从原检测详情页续办中断轮次：按原轮快照补齐缺失草稿。

    运维调整阈值后，续办仍以原轮固化的触发规则结果为准，不会用新阈值给
    原轮次凑事件，也不会改动已经签发或已生成的事件。
    """
    quality_entry = store.find("water_quality", quality_id)
    if quality_entry is None:
        raise HTTPException(status_code=404, detail=f"水质检测记录{quality_id}不存在")

    round_row = resume_quality_alert_round(quality_id)
    return {
        "quality_id": quality_id,
        "round_id": round_row["round_id"],
        "round_status": round_row["round_status"],
        "triggered_rules": round_row["triggered_rules"],
        "events_created": [
            store.find("alert_event", link["event_id"])
            for link in round_row["event_links"]
            if store.find("alert_event", link["event_id"]) is not None
        ],
        "missing_drafts": list_round_missing_drafts(quality_id),
        "recovery_plan": get_round_recovery_plan(quality_id),
    }


@router.get("/quality-alert-round/{quality_id}")
def quality_alert_round_detail(quality_id: int) -> dict[str, Any]:
    """回查原轮次：固化快照、命中顺序、已完成草稿、缺失草稿与追回方案。"""
    round_row = get_quality_alert_round(quality_id)
    if round_row is None:
        raise HTTPException(status_code=404, detail=f"检测{quality_id}没有可回查的预警原轮次")
    return {
        "round": round_row,
        "completed_drafts": list_round_completed_drafts(quality_id),
        "missing_drafts": list_round_missing_drafts(quality_id),
        "recovery_plan": get_round_recovery_plan(quality_id),
    }


@router.get("/alert-event/{event_id}/source-round")
def alert_event_source_round(event_id: int) -> dict[str, Any]:
    """预警事件回查所属原轮次，支撑受理中草稿签发后的原轮回查。"""
    if store.find("alert_event", event_id) is None:
        raise HTTPException(status_code=404, detail=f"预警事件{event_id}不存在")
    round_row = get_quality_round_by_event(event_id)
    if round_row is None:
        raise HTTPException(status_code=404, detail=f"事件{event_id}未关联预警原轮次")
    return {"event_id": event_id, "round": round_row}


@router.post("/quality-alert-round/{quality_id}/dispatch-boat")
def dispatch_retest_boat_api(quality_id: int, payload: BoatDispatchPayload) -> dict[str, Any]:
    """首张事件接走本轮唯一复测船。"""
    if not payload.boat_id:
        raise HTTPException(status_code=400, detail="派船必须提供 boat_id")
    try:
        round_row = dispatch_retest_boat(quality_id, payload.boat_id, payload.event_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"quality_id": quality_id, "round": round_row}


@router.post("/quality-alert-round/{quality_id}/boat-voucher")
def issue_boat_voucher_api(quality_id: int, payload: BoatVoucherPayload) -> dict[str, Any]:
    """阈值更新后向第二张事件补发只限原轮的派船凭据。"""
    try:
        round_row = issue_round_boat_voucher(quality_id, payload.event_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"quality_id": quality_id, "round": round_row}


@router.post("/quality-alert-round/{quality_id}/claim-boat")
def claim_boat_api(quality_id: int, payload: BoatVoucherPayload) -> dict[str, Any]:
    """续办时第二张事件先凭原轮凭据领船。"""
    try:
        round_row = claim_retest_boat_with_voucher(quality_id, payload.event_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"quality_id": quality_id, "round": round_row}


@router.post("/quality-alert-round/{quality_id}/return-receipt")
def return_receipt_api(quality_id: int, payload: BoatVoucherPayload) -> dict[str, Any]:
    """第一张事件随后交回回港凭据。"""
    try:
        round_row = return_boat_receipt(quality_id, payload.event_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"quality_id": quality_id, "round": round_row}


@router.get("/quality-alert-round/{quality_id}/retest-status")
def retest_boat_status_api(quality_id: int) -> dict[str, Any]:
    """补办时刻查询：负责事件、哪张能开始复测、回港凭据状态。"""
    try:
        return get_retest_boat_status(quality_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ============================================================
# 流程2：排放记录 → 超标判定 → 督办整改
# ============================================================


@router.post("/check-discharge-exceed/{discharge_id}")
def check_discharge_exceed(discharge_id: int) -> dict[str, Any]:
    """检测排放记录是否超标，超标则自动发起督办。

    交叉模块：排放记录 → 督办整改
    """
    discharge_entry = store.find("discharge_rec", discharge_id)
    if discharge_entry is None:
        raise HTTPException(status_code=404, detail=f"排放记录{discharge_id}不存在")

    exceeded = check_discharge_exceedance(discharge_entry)
    result = {
        "discharge_id": discharge_id,
        "exceeded": exceeded,
    }

    if exceeded:
        order = auto_create_rectify_order_from_discharge(discharge_entry)
        result["rectify_order_created"] = order

    return result


# ============================================================
# 流程3：巡河记录 → 排污溯源 / 执法案件
# ============================================================


@router.post("/process-patrol-finding/{patrol_id}")
def process_patrol_finding(patrol_id: int) -> dict[str, Any]:
    """处理巡河记录发现的问题，可能创建排污溯源或执法案件。

    交叉模块：巡河记录 → 排污溯源 | 执法案件
    """
    patrol_entry = store.find("river_patrol", patrol_id)
    if patrol_entry is None:
        raise HTTPException(status_code=404, detail=f"巡河记录{patrol_id}不存在")

    result = {"patrol_id": patrol_id, "finding": patrol_entry.get("发现问题", "")}

    # 创建排污溯源
    src = create_pollution_source_from_patrol(patrol_entry)
    if src:
        result["pollution_src_created"] = src

    # 创建执法案件
    case = create_justice_case_from_patrol(patrol_entry)
    if case:
        result["justice_case_created"] = case

    if not result.get("pollution_src_created") and not result.get("justice_case_created"):
        result["action"] = "no_action_needed"
        result["message"] = "巡河发现问题不严重，无需创建污染源或执法案件"

    return result


# ============================================================
# 流程4：督办整改 → 生态修复
# ============================================================


@router.post("/trigger-eco-restore/{rectify_id}")
def trigger_eco_restore(rectify_id: int) -> dict[str, Any]:
    """根据督办单内容判断是否需要生态修复，自动创建修复项目。

    交叉模块：督办整改 → 生态修复
    """
    rectify_entry = store.find("rectify_order", rectify_id)
    if rectify_entry is None:
        raise HTTPException(status_code=404, detail=f"督办单{rectify_id}不存在")

    deadline_info = check_rectify_deadline(rectify_entry)
    result = {
        "rectify_id": rectify_id,
        "deadline": deadline_info,
    }

    restore = auto_create_eco_restore_from_rectify(rectify_entry)
    if restore:
        result["eco_restore_created"] = restore
    else:
        result["eco_restore_created"] = None
        result["message"] = "督办内容不涉及生态问题，无需创建生态修复项目"

    return result


# ============================================================
# 流程5：生态修复 → 修复验收
# ============================================================


@router.post("/trigger-restore-check/{restore_id}")
def trigger_restore_check(restore_id: int) -> dict[str, Any]:
    """生态修复完成后自动创建验收报告及水质复测。

    交叉模块：生态修复 → 修复验收 → 水质复测
    """
    restore_entry = store.find("eco_restore", restore_id)
    if restore_entry is None:
        raise HTTPException(status_code=404, detail=f"修复项目{restore_id}不存在")

    result = {"restore_id": restore_id}

    check = auto_create_restore_check(restore_entry)
    if check:
        result["restore_check_created"] = check
        # 关联水质复测
        wq = link_restore_check_to_water_quality(check)
        if wq:
            result["water_quality_retest_created"] = wq
    else:
        result["message"] = "修复项目未完成，暂不生成验收"

    return result


# ============================================================
# 流程6：水体登记 → 采样布点 → 水质检测
# ============================================================


@router.post("/create-sample-point/{water_body_id}")
def create_sample_point(water_body_id: int) -> dict[str, Any]:
    """为已确认水体自动创建采样点。

    交叉模块：水体登记 → 采样布点
    """
    wb_entry = store.find("water_body", water_body_id)
    if wb_entry is None:
        raise HTTPException(status_code=404, detail=f"水体{water_body_id}不存在")

    sp = create_sample_point_for_water_body(wb_entry)
    if sp:
        return {"water_body_id": water_body_id, "sample_point_created": sp}
    else:
        return {
            "water_body_id": water_body_id,
            "sample_point_created": None,
            "message": "水体状态未确认，无法创建采样点",
        }


# ============================================================
# 流程7：监测站点 → 水质检测关联
# ============================================================


@router.get("/station-context/{station_name}")
def station_context(station_name: str) -> dict[str, Any]:
    """查询监测站点信息，供水质检测参考。

    交叉模块：监测站点 → 水质检测
    """
    context = get_station_context_for_water_quality(station_name)
    if context is None:
        raise HTTPException(status_code=404, detail=f"监测站点{station_name}不存在")
    return context


@router.get("/station-maintenance-overdue")
def station_maintenance_overdue() -> dict[str, Any]:
    """检查监测站点运维超期情况。"""
    overdue = check_station_maintenance_overdue()
    return {"overdue_stations": overdue, "total_overdue": len(overdue)}


# ============================================================
# 流程8：藻华防控 → 水质趋势
# ============================================================


@router.get("/algae-trend/{water_name}")
def algae_trend(water_name: str) -> dict[str, Any]:
    """获取指定水域的藻华防控趋势。

    交叉模块：藻华防控 → 水质检测
    """
    return get_algae_trend_for_water_body(water_name)


# ============================================================
# 流程9：底泥治理 → 生态修复
# ============================================================


@router.post("/link-sediment-restore/{sediment_id}")
def link_sediment_restore(sediment_id: int) -> dict[str, Any]:
    """底泥治理项目关联生态修复计划。

    交叉模块：底泥治理 → 生态修复
    """
    sediment_entry = store.find("sediment", sediment_id)
    if sediment_entry is None:
        raise HTTPException(status_code=404, detail=f"底泥治理项目{sediment_id}不存在")

    restore = link_sediment_to_eco_restore(sediment_entry)
    if restore:
        return {"sediment_id": sediment_id, "eco_restore_created": restore}
    else:
        return {
            "sediment_id": sediment_id,
            "eco_restore_created": None,
            "message": "底泥治理项目未确认，无法关联生态修复",
        }


# ============================================================
# 流程10：公众举报 → 督办整改
# ============================================================


@router.post("/process-public-report/{report_id}")
def process_public_report(report_id: int) -> dict[str, Any]:
    """公众举报受理后自动发起督办整改。

    交叉模块：公众举报 → 督办整改
    """
    report_entry = store.find("public_report", report_id)
    if report_entry is None:
        raise HTTPException(status_code=404, detail=f"举报记录{report_id}不存在")

    result = {"report_id": report_id}
    order = auto_create_rectify_from_public_report(report_entry)
    if order:
        result["rectify_order_created"] = order
    else:
        result["rectify_order_created"] = None
        result["message"] = "举报尚未受理，无法发起督办"

    return result


# ============================================================
# 督办整改期限检查
# ============================================================


@router.get("/check-rectify-deadline/{rectify_id}")
def check_rectify_deadline_api(rectify_id: int) -> dict[str, Any]:
    """检查指定督办单的整改期限。"""
    rectify_entry = store.find("rectify_order", rectify_id)
    if rectify_entry is None:
        raise HTTPException(status_code=404, detail=f"督办单{rectify_id}不存在")
    return {
        "rectify_id": rectify_id,
        "problem": rectify_entry.get("污染问题", ""),
        **check_rectify_deadline(rectify_entry),
    }