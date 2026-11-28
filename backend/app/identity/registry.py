"""设备身份登记处：物理设备登记、旧号占用登记、归属解析与切换依据。

「设备归属切换依据」是本模块对外的核心产物：信号检查、异常核查等消费方不直接
解读上报编号，而是按采集时间在切换依据里查实际设备与部署期。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from app.identity.models import (
    MANUAL_REVIEW_QUEUE,
    NumberOccupancy,
    PhysicalDevice,
    ReadingMode,
)


def now_stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_day(day: str) -> bool:
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except (TypeError, ValueError):
        return False
    return True


class DeviceRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._devices: dict[str, PhysicalDevice] = {}
        self._occupancies: list[NumberOccupancy] = []
        self._occupancy_seq = 0
        self._reading_mode = ReadingMode.LEGACY
        self._basis_version = 0

    @property
    def lock(self) -> threading.RLock:
        """接入服务与登记处共用同一把锁，保证并发上报的判定与落点原子化。"""
        return self._lock

    def reset(self) -> None:
        with self._lock:
            self._devices.clear()
            self._occupancies.clear()
            self._occupancy_seq = 0
            self._reading_mode = ReadingMode.LEGACY
            self._basis_version = 0

    # ------------------------------------------------------------------ 设备
    def register_device(
        self,
        device_id: str,
        *,
        device_type: str = "",
        wear_target: str = "",
        evidence_refs: list[str] | None = None,
        note: str = "",
    ) -> PhysicalDevice:
        device_id = device_id.strip()
        if not device_id:
            raise ValueError("设备身份编码不能为空")
        with self._lock:
            if device_id in self._devices:
                raise ValueError(f"设备身份 {device_id} 已登记，不能重复建档")
            device = PhysicalDevice(
                device_id=device_id,
                device_type=device_type,
                wear_target=wear_target,
                evidence_refs=list(evidence_refs or []),
                note=note,
            )
            self._devices[device_id] = device
            self._basis_version += 1
            return device

    def get_device(self, device_id: str) -> PhysicalDevice | None:
        with self._lock:
            return self._devices.get(device_id)

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [d.to_dict() for d in self._devices.values()]

    # ------------------------------------------------------------- 旧号占用
    def register_occupancy(
        self,
        legacy_code: str,
        device_id: str,
        valid_from: str,
        valid_to: str,
        evidence_refs: list[str],
        note: str = "",
    ) -> NumberOccupancy:
        """登记一次旧号占用。

        约束：设备必须已建档；必须提供归属材料；区间为合法半开区间；同一旧号的
        占用区间互不重叠——这是「旧号重用前后定位不合并」的硬保证。
        """
        legacy_code = legacy_code.strip()
        if not legacy_code:
            raise ValueError("旧编号不能为空")
        if not evidence_refs:
            raise ValueError("登记旧号占用必须提供能证明实际设备的归属材料")
        if not _valid_day(valid_from) or not _valid_day(valid_to):
            raise ValueError("有效期必须是 YYYY-MM-DD 日期")
        if not valid_from < valid_to:
            raise ValueError("占用区间无效：开始日必须早于结束日（半开区间 [起, 止)）")
        with self._lock:
            if device_id not in self._devices:
                raise ValueError(f"设备 {device_id} 尚未建档，不能登记旧号占用")
            for occ in self._occupancies:
                if occ.legacy_code != legacy_code:
                    continue
                overlap = not (valid_to <= occ.valid_from or valid_from >= occ.valid_to)
                if overlap:
                    raise ValueError(
                        f"旧号 {legacy_code} 在 {valid_from}~{valid_to} 与占用 "
                        f"#{occ.occupancy_id}（{occ.valid_from}~{occ.valid_to}，"
                        f"设备 {occ.device_id}）有效期重叠"
                    )
            self._occupancy_seq += 1
            occupancy = NumberOccupancy(
                occupancy_id=self._occupancy_seq,
                legacy_code=legacy_code,
                device_id=device_id,
                valid_from=valid_from,
                valid_to=valid_to,
                evidence_refs=list(evidence_refs),
                registered_at=now_stamp(),
                note=note,
            )
            self._occupancies.append(occupancy)
            self._basis_version += 1
            return occupancy

    def occupancies_for(self, legacy_code: str) -> list[NumberOccupancy]:
        with self._lock:
            return sorted(
                (o for o in self._occupancies if o.legacy_code == legacy_code),
                key=lambda o: o.valid_from,
            )

    def list_occupancies(self) -> list[dict[str, Any]]:
        with self._lock:
            return [o.to_dict() for o in sorted(self._occupancies, key=lambda o: o.occupancy_id)]

    def remove_device(self, device_id: str) -> bool:
        """移除设备建档（仅供迁移回滚使用）；返回是否实际移除。"""
        with self._lock:
            return self._devices.pop(device_id, None) is not None

    def remove_occupancies_note(self, note: str) -> int:
        """移除带指定备注的占用登记（迁移回滚使用），返回移除数。"""
        with self._lock:
            before = len(self._occupancies)
            self._occupancies = [o for o in self._occupancies if o.note != note]
            removed = before - len(self._occupancies)
            if removed:
                self._basis_version += 1
            return removed

    # ------------------------------------------------------------- 读法模式
    def set_reading_mode(self, mode: str | ReadingMode) -> ReadingMode:
        mode = ReadingMode(mode)
        with self._lock:
            self._reading_mode = mode
            self._basis_version += 1
            return mode

    @property
    def reading_mode(self) -> ReadingMode:
        return self._reading_mode

    def canonical_code(self, code: str, collected_at: str) -> str:
        """按当前读法给出规范编码；解析不到设备时原样返回，绝不猜测归属。"""
        code = code.strip()
        with self._lock:
            if self._reading_mode is ReadingMode.IDENTITY:
                device_id, _ = self._resolve_locked(code, collected_at)
                if device_id:
                    return device_id
            return code

    # ---------------------------------------------------------------- 解析
    def resolve(self, code: str, collected_at: str) -> tuple[str | None, NumberOccupancy | None]:
        with self._lock:
            return self._resolve_locked(code, collected_at)

    def _resolve_locked(
        self, code: str, collected_at: str
    ) -> tuple[str | None, NumberOccupancy | None]:
        code = code.strip()
        day = collected_at[:10]
        # 新号（设备身份编码）直接定位物理设备。
        if code in self._devices:
            return code, None
        # 旧号：只按采集日期命中占用区间，与上报时刻无关。
        for occ in self._occupancies:
            if occ.legacy_code == code and occ.covers(day):
                return occ.device_id, occ
        return None, None

    # --------------------------------------------------------- 切换依据导出
    def switch_basis(self) -> dict[str, Any]:
        """生成供信号检查消费的设备归属切换依据。

        每个旧号给出按时间排序的占用段（实际设备、部署期、归属材料），并显式标出
        占用段之间无主人的「无法判明窗口」，消费方据此知道哪些日期的旧点必须转人工。
        """
        with self._lock:
            legacy_codes = sorted({o.legacy_code for o in self._occupancies})
            entries: list[dict[str, Any]] = []
            for legacy in legacy_codes:
                occs = self.occupancies_for(legacy)
                segments = [
                    {
                        "occupancy_id": o.occupancy_id,
                        "device_id": o.device_id,
                        "valid_from": o.valid_from,
                        "valid_to": o.valid_to,
                        "evidence_refs": list(o.evidence_refs),
                        "note": o.note,
                    }
                    for o in occs
                ]
                unowned_gaps: list[dict[str, str]] = []
                for prev, nxt in zip(occs, occs[1:]):
                    if prev.valid_to < nxt.valid_from:
                        unowned_gaps.append({"valid_from": prev.valid_to, "valid_to": nxt.valid_from})
                entries.append({
                    "legacy_code": legacy,
                    "segments": segments,
                    "unowned_gaps": unowned_gaps,
                    "manual_queue": MANUAL_REVIEW_QUEUE,
                })
            return {
                "basis_version": self._basis_version,
                "reading_mode": self._reading_mode.value,
                "generated_at": now_stamp(),
                "devices": self.list_devices(),
                "legacy_codes": entries,
            }


device_registry = DeviceRegistry()
