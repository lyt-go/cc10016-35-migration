"""存量位置记录迁移与回滚。

迁移把内存仓库中既有的 location_record / tracking_device 行接入设备身份域：
- tracking_device 的「设备编号」登记为物理设备身份（新号）；
- location_record 按「设备编号 + 记录时间」走标准接入流程判归属；
- 切换依据覆盖不到的旧点不猜归属，留在人工核查队列。

回滚只撤销迁移带来的映射痕迹，绝不删除任何定位点；其中以新号接收的有效点带
``protected_new_code_point`` 标记，回滚后仍按新号可查。
"""
from __future__ import annotations

from app.identity.ingest import location_ingest
from app.identity.registry import device_registry, now_stamp


class MigrationService:
    def __init__(self) -> None:
        self._migrated_location_ids: list[int] = []
        self._migrated_device_ids: list[str] = []
        self._basis_version_at_migration: int | None = None
        self._rolled_back = False

    def reset(self) -> None:
        self._migrated_location_ids.clear()
        self._migrated_device_ids.clear()
        self._basis_version_at_migration = None
        self._rolled_back = False

    @property
    def migrated(self) -> bool:
        return bool(self._migrated_location_ids or self._migrated_device_ids)

    def migrate_legacy_records(self) -> dict:
        from app.store import store

        if self.migrated:
            return {"ok": False, "error": "存量迁移已执行，不能重复迁移；如需重放请先回滚"}

        with device_registry.lock:
            # 1. 既有设备档案登记为物理设备（新号即原设备编号，兼容旧编码体系）。
            for row in store.rows("tracking_device"):
                code = str(row.get("设备编号", "")).strip()
                if not code or device_registry.get_device(code) is not None:
                    continue
                device_registry.register_device(
                    code,
                    device_type=str(row.get("设备类型", "")),
                    wear_target=str(row.get("佩戴对象", "")),
                    evidence_refs=[f"存量设备档案#{row.get('id')}"],
                    note="存量迁移建档",
                )
                self._migrated_device_ids.append(code)

            # 2. 既有位置记录按标准接入流程重放，去重/归属/人工队列规则完全一致。
            results = {"attributed": 0, "unresolved": 0, "duplicated": 0}
            for row in store.rows("location_record"):
                report = {
                    "code": str(row.get("设备编号", "")).strip(),
                    "collected_at": str(row.get("记录时间", "")).strip() or "1970-01-01",
                    "coords": str(row.get("经纬度", "")),
                    "altitude": str(row.get("海拔高度", "")),
                    "source": str(row.get("数据来源", "存量位置记录")),
                    "event_uid": f"legacy-row-{row.get('id')}",
                }
                outcome = location_ingest.ingest(report)
                self._migrated_location_ids.append(int(row["id"]))
                if outcome["deduplicated"]:
                    results["duplicated"] += 1
                elif outcome["point"]["status"] == "已判明归属":
                    results["attributed"] += 1
                else:
                    results["unresolved"] += 1

            self._basis_version_at_migration = device_registry.switch_basis()["basis_version"]
            self._rolled_back = False
            return {
                "ok": True,
                "migrated_at": now_stamp(),
                "devices_registered": list(self._migrated_device_ids),
                "location_rows_replayed": len(self._migrated_location_ids),
                "results": results,
                "manual_queue_size": len(location_ingest.manual_review_queue()),
            }

    def rollback(self) -> dict:
        """回滚迁移：解除身份域映射，但所有定位点（含新号有效点）保留可查。"""
        if not self.migrated:
            return {"ok": False, "error": "尚未执行过迁移，无可回滚内容"}
        with device_registry.lock:
            points = location_ingest._points
            protected_ids = {
                p.point_id for p in points if p.protected_new_code_point
            }
            # 新号有效点要继续按新号查回，其设备建档必须保留；只移除其余迁移设备。
            protected_devices = {
                p.device_id for p in points
                if p.point_id in protected_ids and p.device_id
            }
            removed_devices: list[str] = []
            for device_id in self._migrated_device_ids:
                if device_id not in protected_devices and device_registry.remove_device(device_id):
                    removed_devices.append(device_id)
            device_registry.remove_occupancies_note("存量迁移建档")

            for point in points:
                if point.point_id in protected_ids:
                    # 新号有效点：设备挂载与全部采集内容原样保留，回滚不予清除。
                    point.note = "迁移回滚保留点：新号已接收的有效定位，不予清除"
                    continue
                point.device_id = None
                point.occupancy_id = None
                point.status = "无法判明归属"
                point.disposition = "人工核查队列"
                point.recollection_batch_id = None
            response = {
                "ok": True,
                "rolled_back_at": now_stamp(),
                "removed_device_ids": removed_devices,
                "retained_device_ids": sorted(protected_devices),
                "protected_new_code_points": len(protected_ids),
                "protected_point_ids": sorted(protected_ids),
                "total_points_kept": len(points),
                "message": "回滚不清除任何定位点；新号有效点及其设备建档保留，可按新号查回",
            }
            # 迁移态清空，回滚可重复执行检查；定位点全部保留，历史查询不受影响。
            self._migrated_location_ids.clear()
            self._migrated_device_ids.clear()
            self._basis_version_at_migration = None
            self._rolled_back = True
            return response


migration_service = MigrationService()
