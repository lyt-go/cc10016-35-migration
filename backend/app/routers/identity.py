"""设备身份域 API：占用登记、切换依据、定位接入、异常核查、重采与迁移回滚。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.identity.ingest import location_ingest
from app.identity.migration import migration_service
from app.identity.recollection import recollection_service
from app.identity.registry import device_registry

router = APIRouter(prefix="/api/identity", tags=["设备身份归属"])


# ----------------------------------------------------------------- 请求体
class DevicePayload(BaseModel):
    device_id: str
    device_type: str = ""
    wear_target: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    note: str = ""


class OccupancyPayload(BaseModel):
    legacy_code: str
    device_id: str
    valid_from: str
    valid_to: str
    evidence_refs: list[str]
    note: str = ""


class ReadingModePayload(BaseModel):
    mode: str  # legacy | identity


class IngestPayload(BaseModel):
    code: str
    collected_at: str
    coords: str
    altitude: str = ""
    source: str = ""
    event_uid: str = ""


class ReassignPayload(BaseModel):
    target_device_id: str
    evidence_refs: list[str]


def _raise(exc: ValueError) -> None:
    raise HTTPException(status_code=400, detail=str(exc))


# ----------------------------------------------------------------- 设备建档
@router.post("/devices")
def register_device(payload: DevicePayload) -> dict[str, Any]:
    try:
        device = device_registry.register_device(
            payload.device_id,
            device_type=payload.device_type,
            wear_target=payload.wear_target,
            evidence_refs=payload.evidence_refs,
            note=payload.note,
        )
    except ValueError as exc:
        _raise(exc)
    return {"ok": True, "device": device.to_dict()}


@router.get("/devices")
def list_devices() -> dict[str, Any]:
    return {"items": device_registry.list_devices(), "total": len(device_registry.list_devices())}


# ------------------------------------------------------------- 旧号占用登记
@router.post("/occupancies")
def register_occupancy(payload: OccupancyPayload) -> dict[str, Any]:
    try:
        occ = device_registry.register_occupancy(
            payload.legacy_code,
            payload.device_id,
            payload.valid_from,
            payload.valid_to,
            payload.evidence_refs,
            payload.note,
        )
    except ValueError as exc:
        _raise(exc)
    return {"ok": True, "occupancy": occ.to_dict()}


@router.get("/occupancies")
def list_occupancies(legacy_code: str | None = None) -> dict[str, Any]:
    items = device_registry.list_occupancies()
    if legacy_code:
        items = [o for o in items if o["legacy_code"] == legacy_code]
    return {"items": items, "total": len(items)}


# ------------------------------------------------------------- 读法与依据
@router.post("/reading-mode")
def set_reading_mode(payload: ReadingModePayload) -> dict[str, Any]:
    try:
        mode = device_registry.set_reading_mode(payload.mode)
    except ValueError as exc:
        _raise(exc)
    return {"ok": True, "reading_mode": mode.value, "switch_basis": device_registry.switch_basis()}


@router.get("/switch-basis")
def get_switch_basis() -> dict[str, Any]:
    """设备归属切换依据：供信号检查等消费方按采集时间核对来源设备及部署期。"""
    return device_registry.switch_basis()


@router.get("/resolve")
def resolve_code(code: str, collected_at: str) -> dict[str, Any]:
    device_id, occupancy = device_registry.resolve(code, collected_at)
    return {
        "code": code,
        "collected_at": collected_at,
        "resolved_device_id": device_id,
        "occupancy": occupancy.to_dict() if occupancy else None,
        "canonical_code": device_registry.canonical_code(code, collected_at),
        "manual_queue": "MANUAL_REVIEW_QUEUE" if device_id is None else None,
    }


# ----------------------------------------------------------------- 定位接入
@router.post("/locations/ingest")
def ingest_location(payload: IngestPayload) -> dict[str, Any]:
    try:
        return location_ingest.ingest(payload.model_dump())
    except ValueError as exc:
        _raise(exc)


@router.get("/locations")
def list_locations(device_id: str | None = None, status: str | None = None) -> dict[str, Any]:
    items = location_ingest.list_points(device_id=device_id, status=status)
    return {"items": items, "total": len(items)}


@router.get("/locations/history")
def location_history(
    legacy_code: str, date_from: str | None = None, date_to: str | None = None
) -> dict[str, Any]:
    """历史定位按旧号 + 采集日期查回，读法切换与迁移回滚均不影响。"""
    items = location_ingest.history_by_legacy(
        legacy_code, date_from=date_from, date_to=date_to
    )
    return {"legacy_code": legacy_code, "items": items, "total": len(items)}


@router.get("/locations/manual-review")
def manual_review_queue() -> dict[str, Any]:
    items = location_ingest.manual_review_queue()
    return {"queue": "MANUAL_REVIEW_QUEUE", "items": items, "total": len(items)}


@router.get("/locations/{point_id}/verify")
def verify_location(point_id: int) -> dict[str, Any]:
    """位置记录异常核查：用切换依据核对来源设备、部署期与处理去向。"""
    result = location_ingest.verify_point_attribution(point_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/locations/{point_id}/reassign")
def reassign_location(point_id: int, payload: ReassignPayload) -> dict[str, Any]:
    """调查归属改写；缺少归属材料时拒绝，禁止把结论强行写到某台设备。"""
    result = location_ingest.reassign_in_investigation(
        point_id, payload.target_device_id, payload.evidence_refs
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


# ----------------------------------------------------------------- 重采批次
@router.get("/recollection-batches")
def list_batches(device_id: str | None = None) -> dict[str, Any]:
    items = recollection_service.list_batches(device_id)
    return {"items": items, "total": len(items)}


@router.post("/recollection-batches/{batch_id}/close")
def close_batch(batch_id: int) -> dict[str, Any]:
    batch = recollection_service.get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=f"重采批次 {batch_id} 不存在")
    return {"ok": True, "batch": recollection_service.close_batch(batch_id).to_dict()}


# ----------------------------------------------------------------- 迁移回滚
@router.post("/migration/run")
def run_migration() -> dict[str, Any]:
    return migration_service.migrate_legacy_records()


@router.post("/migration/rollback")
def rollback_migration() -> dict[str, Any]:
    result = migration_service.rollback()
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result
