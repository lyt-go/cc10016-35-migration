"""设备重采批次：库管按实际设备组织回收核查。

切换期间迟到的旧号定位，接入层按采集时间判明实际设备后挂到对应设备的重采批次；
库管据此知道「这条记录还能进入哪台设备的重采」，无法判明的点不会进入任何批次，
而是留在人工核查队列等待先人工核对。
"""
from __future__ import annotations

import threading

from app.identity.models import RecollectionBatch
from app.identity.registry import now_stamp


class RecollectionService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._batches: dict[int, RecollectionBatch] = {}
        self._seq = 0

    def reset(self) -> None:
        with self._lock:
            self._batches.clear()
            self._seq = 0

    def open_batch(self, device_id: str, reason: str) -> RecollectionBatch:
        with self._lock:
            self._seq += 1
            batch = RecollectionBatch(
                batch_id=self._seq,
                device_id=device_id,
                reason=reason,
                created_at=now_stamp(),
            )
            self._batches[batch.batch_id] = batch
            return batch

    def ensure_open_batch(self, device_id: str, reason: str = "回收核查") -> RecollectionBatch:
        """取该设备当前未关闭的重采批次，没有则开一个。"""
        with self._lock:
            for batch in self._batches.values():
                if batch.device_id == device_id and not batch.closed:
                    return batch
            return self.open_batch(device_id, reason)

    def attach(self, batch_id: int, point_id: int) -> None:
        with self._lock:
            batch = self._batches[batch_id]
            if point_id not in batch.point_ids:
                batch.point_ids.append(point_id)

    def close_batch(self, batch_id: int) -> RecollectionBatch:
        with self._lock:
            batch = self._batches[batch_id]
            batch.closed = True
            return batch

    def get(self, batch_id: int) -> RecollectionBatch | None:
        with self._lock:
            return self._batches.get(batch_id)

    def list_batches(self, device_id: str | None = None) -> list[dict]:
        with self._lock:
            rows = [b.to_dict() for b in self._batches.values()]
        if device_id:
            rows = [b for b in rows if b["device_id"] == device_id]
        return rows


recollection_service = RecollectionService()
