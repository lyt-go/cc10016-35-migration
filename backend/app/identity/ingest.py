"""定位上报接入服务。

职责
----
1. 把每一笔上报（旧号或新号）归一化为一次「实际采集事件」并判明来源设备与部署期；
2. 同一实际采集事件并发/重发上报只落一个点，不因新旧编号形成两个待核点；
3. 无法判明归属的旧点转人工核查队列，并标明可从哪处理；
4. 迟到的旧号定位按采集时间（而非接收时间）归属，进入对应实际设备的重采批次；
5. 调查结论改写归属必须出示归属材料，缺少材料一律拒绝。
"""
from __future__ import annotations

import hashlib
import threading
from typing import Any

from app.identity.models import (
    MANUAL_REVIEW_QUEUE,
    AttributionStatus,
    Disposition,
    LocationPoint,
)
from app.identity.recollection import recollection_service
from app.identity.registry import device_registry, now_stamp


class LocationIngestService:
    def __init__(self) -> None:
        self._points: list[LocationPoint] = []
        self._seq = 0
        self._event_index: dict[str, int] = {}
        self._fingerprint_index: dict[str, int] = {}
        self._lock = threading.RLock()

    def reset(self) -> None:
        with self._lock:
            self._points.clear()
            self._seq = 0
            self._event_index.clear()
            self._fingerprint_index.clear()

    # ------------------------------------------------------------- 工具方法
    @staticmethod
    def _fingerprint(report: dict[str, Any]) -> str:
        raw = "|".join(
            str(report.get(key, "")).strip()
            for key in ("collected_at", "coords", "altitude", "source")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _legacy_of(self, code: str, collected_at: str) -> str | None:
        """把上报编号归一到旧号：新号经占用表反查同部署期旧号，旧号原样返回。"""
        device_id, occ = device_registry.resolve(code, collected_at)
        if occ is not None:
            return occ.legacy_code
        if device_id:
            day = collected_at[:10]
            for item in device_registry.list_occupancies():
                if item["device_id"] == device_id and item["valid_from"] <= day < item["valid_to"]:
                    return item["legacy_code"]
        # 登记处无依据时：旧号形态原样保留，保证历史定位仍可按旧号查回。
        return code if device_registry.get_device(code) is None else None

    # ------------------------------------------------------------- 上报接入
    def ingest(self, report: dict[str, Any]) -> dict[str, Any]:
        required = ("code", "collected_at", "coords")
        missing = [key for key in required if not str(report.get(key, "")).strip()]
        if missing:
            raise ValueError(f"上报缺少必填字段：{'、'.join(missing)}")

        code = str(report["code"]).strip()
        collected_at = str(report["collected_at"]).strip()
        event_uid = str(report.get("event_uid", "")).strip()
        fingerprint = self._fingerprint(report)

        # 与登记处共用锁：归属解析与落点原子化，并发上报串行判定。
        with device_registry.lock, self._lock:
            duplicate_key = None
            if event_uid and event_uid in self._event_index:
                duplicate_key = ("event", self._event_index[event_uid])
            elif fingerprint in self._fingerprint_index:
                duplicate_key = ("fingerprint", self._fingerprint_index[fingerprint])

            if duplicate_key is not None:
                original = self._points[duplicate_key[1] - 1]
                # 并发的新号/旧号上报只处理一次：新号上报为已存在的点补上回滚保护。
                if device_registry.get_device(code) is not None:
                    original.protected_new_code_point = True
                return {
                    "deduplicated": True,
                    "duplicate_of": original.point_id,
                    "point": original.to_dict(),
                    "message": "同一实际采集事件已处理，本次上报合并，不新增待核点",
                }

            device_id, occupancy = device_registry.resolve(code, collected_at)
            self._seq += 1
            point = LocationPoint(
                point_id=self._seq,
                event_uid=event_uid or f"fp-{fingerprint}",
                fingerprint=fingerprint,
                reported_code=code,
                legacy_code=self._legacy_of(code, collected_at),
                collected_at=collected_at,
                received_at=now_stamp(),
                coords=str(report["coords"]),
                altitude=str(report.get("altitude", "")),
                source=str(report.get("source", "")),
                device_id=device_id,
                occupancy_id=occupancy.occupancy_id if occupancy else None,
                protected_new_code_point=device_registry.get_device(code) is not None,
            )

            if device_id is None:
                # 无任何占用依据：归属无法判明，只能进人工队列，不猜设备、不进重采。
                point.status = AttributionStatus.UNRESOLVED.value
                point.disposition = Disposition.MANUAL_REVIEW_QUEUE.value
                point.note = "切换依据中无匹配占用段，转人工核查队列核对来源设备及部署期"
            else:
                point.status = AttributionStatus.ATTRIBUTED.value
                point.disposition = Disposition.RECOLLECTION_BATCH.value
                batch = recollection_service.ensure_open_batch(device_id)
                point.recollection_batch_id = batch.batch_id
                recollection_service.attach(batch.batch_id, point.point_id)
                point.note = (
                    f"按采集日期命中占用 #{point.occupancy_id}，归属设备 {device_id}"
                    if occupancy else f"按设备身份编码归属设备 {device_id}"
                )

            self._points.append(point)
            self._fingerprint_index[fingerprint] = point.point_id
            if event_uid:
                self._event_index[event_uid] = point.point_id
            return {"deduplicated": False, "duplicate_of": None, "point": point.to_dict()}

    # ------------------------------------------------------------- 查询能力
    def list_points(self, *, device_id: str | None = None, status: str | None = None) -> list[dict]:
        with self._lock:
            rows = [p.to_dict() for p in self._points]
        if device_id:
            rows = [p for p in rows if p["device_id"] == device_id]
        if status:
            rows = [p for p in rows if p["status"] == status]
        return rows

    def get_point(self, point_id: int) -> dict | None:
        with self._lock:
            for point in self._points:
                if point.point_id == point_id:
                    return point.to_dict()
        return None

    def history_by_legacy(
        self, legacy_code: str, *, date_from: str | None = None, date_to: str | None = None
    ) -> list[dict]:
        """历史定位按旧号 + 采集日期查回；读法切换与迁移回滚都不影响该查询。"""
        with self._lock:
            rows = [p.to_dict() for p in self._points if p.legacy_code == legacy_code]
        if date_from:
            rows = [p for p in rows if p["collected_at"][:10] >= date_from]
        if date_to:
            rows = [p for p in rows if p["collected_at"][:10] <= date_to]
        return rows

    def manual_review_queue(self) -> list[dict]:
        with self._lock:
            return [
                p.to_dict() for p in self._points
                if p.status == AttributionStatus.UNRESOLVED.value
            ]

    def received_count(self, device_id: str) -> int:
        """某台实际设备已接收的有效定位数量（不含重复合并与无法判明点）。"""
        with self._lock:
            return sum(
                1 for p in self._points
                if p.device_id == device_id and p.status == AttributionStatus.ATTRIBUTED.value
            )

    # ------------------------------------------------------------- 异常核查
    def verify_point_attribution(self, point_id: int) -> dict[str, Any]:
        """位置记录异常核查：用设备归属切换依据核对来源设备及部署期。"""
        point = self.get_point(point_id)
        if point is None:
            return {"ok": False, "error": f"定位点 {point_id} 不存在"}
        device_id, occupancy = device_registry.resolve(
            point["reported_code"], point["collected_at"]
        )
        basis_consistent = (
            device_id is not None and device_id == point["device_id"]
        )
        result = {
            "ok": True,
            "point_id": point_id,
            "reported_code": point["reported_code"],
            "legacy_code": point["legacy_code"],
            "collected_at": point["collected_at"],
            "resolved_device_id": device_id,
            "resolved_occupancy_id": occupancy.occupancy_id if occupancy else None,
            "recorded_device_id": point["device_id"],
            "basis_consistent": basis_consistent,
            "disposition": point["disposition"],
            "recollection_batch_id": point["recollection_batch_id"],
        }
        if device_id is None:
            result["handling_hint"] = (
                f"无法判明归属，不进入任何设备重采；请从{MANUAL_REVIEW_QUEUE}人工核查队列处理"
            )
        return result

    def reassign_in_investigation(
        self, point_id: int, target_device_id: str, evidence_refs: list[str]
    ) -> dict[str, Any]:
        """调查结论改写归属：缺少能证明实际设备的归属材料时一律拒绝。"""
        if not evidence_refs:
            return {
                "ok": False,
                "error": "缺少能证明实际设备的归属材料，不允许把调查结果改写到任何设备",
            }
        with self._lock:
            target = next((p for p in self._points if p.point_id == point_id), None)
            if target is None:
                return {"ok": False, "error": f"定位点 {point_id} 不存在"}
            device = device_registry.get_device(target_device_id)
            if device is None:
                return {"ok": False, "error": f"设备 {target_device_id} 未建档"}

            target.device_id = target_device_id
            target.status = AttributionStatus.ATTRIBUTED.value
            target.disposition = Disposition.RECOLLECTION_BATCH.value
            batch = recollection_service.ensure_open_batch(
                target_device_id, "调查归属改写重采"
            )
            target.recollection_batch_id = batch.batch_id
            recollection_service.attach(batch.batch_id, target.point_id)
            target.note = (
                f"经人工调查并核验归属材料后改写到设备 {target_device_id}；"
                f"材料：{'、'.join(evidence_refs)}"
            )
            return {"ok": True, "point": target.to_dict(), "evidence_refs": list(evidence_refs)}


location_ingest = LocationIngestService()
