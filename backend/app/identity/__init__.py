"""设备身份域：旧编号与可兼容旧编码的设备身份之间的归属切换。

子模块：
  models       物理设备、旧号占用、定位点等领域模型与枚举
  registry     设备身份登记处：占用登记、归属解析、切换依据、读法模式
  ingest       定位上报接入：归属判定、并发去重、人工核查队列
  recollection 重采批次：库管按实际设备组织回收核查
  migration    存量位置记录迁移与回滚（回滚不清除新号已接收有效点）
"""
from __future__ import annotations

from app.identity.registry import DeviceRegistry, device_registry
from app.identity.ingest import LocationIngestService, location_ingest
from app.identity.migration import MigrationService, migration_service
from app.identity.recollection import RecollectionService, recollection_service
from app.identity import models

__all__ = [
    "DeviceRegistry",
    "device_registry",
    "LocationIngestService",
    "location_ingest",
    "MigrationService",
    "migration_service",
    "RecollectionService",
    "recollection_service",
    "models",
]
