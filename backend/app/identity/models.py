"""设备身份域的领域模型与常量。

设计要点
--------
- ``PhysicalDevice`` 是真实硬件，拥有唯一新号（设备身份编码），可在不同部署期
  以同一个旧编号上报。
- ``NumberOccupancy`` 是一次「旧号占用」登记：声明某段有效期内，旧号由哪台物理
  设备占用，并必须附带归属材料。同一旧号的占用区间互不重叠，因此旧号重用前后的
  定位不会被合并到同一台设备。
- 所有区间统一采用半开区间 ``[valid_from, valid_to)``，按采集日期判定归属。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any


class ReadingMode(str, Enum):
    """上报编码读法：旧读法只认旧号；身份读法优先解析为新设备身份。"""

    LEGACY = "legacy"
    IDENTITY = "identity"


class AttributionStatus(str, Enum):
    """定位点的归属判定结果。"""

    ATTRIBUTED = "已判明归属"
    UNRESOLVED = "无法判明归属"
    SUPERSEDED = "重复事件已合并"


class Disposition(str, Enum):
    """无法判明归属的旧点的处理去向。"""

    MANUAL_REVIEW_QUEUE = "人工核查队列"
    RECOLLECTION_BATCH = "设备重采批次"


# 无法判明归属时统一转入的人工队列标识，供位置记录异常核查消费。
MANUAL_REVIEW_QUEUE = "MANUAL_REVIEW_QUEUE"


@dataclass
class PhysicalDevice:
    """物理追踪设备（真实硬件）。"""

    device_id: str                       # 设备身份编码（新号），全局唯一
    device_type: str = ""
    wear_target: str = ""                # 佩戴对象
    evidence_refs: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NumberOccupancy:
    """旧编号在一段有效期内被某台物理设备占用的登记。"""

    occupancy_id: int
    legacy_code: str
    device_id: str
    valid_from: str                      # YYYY-MM-DD，含
    valid_to: str                        # YYYY-MM-DD，不含（半开区间）
    evidence_refs: list[str]
    registered_at: str
    note: str = ""

    def covers(self, day: str) -> bool:
        return self.valid_from <= day < self.valid_to

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LocationPoint:
    """一次实际采集事件归一化后的定位点。

    同一实际采集事件无论用旧号还是新号、重发几次，只保留一个点（``duplicate_of``
    指向首次落点）。归属只按「上报编码 + 采集时间」解析，与上报时刻无关，因此切换
    期间迟到的旧号定位仍能落回正确设备与部署期。
    """

    point_id: int
    event_uid: str                       # 去重首选键：设备侧采集事件标识
    fingerprint: str                     # 去重兜底键：采集时间+坐标+来源
    reported_code: str                   # 实际上报使用的编号（旧号或新号）
    legacy_code: str | None              # 归一化出的旧号
    collected_at: str                    # 实际采集时间（归属判定依据）
    received_at: str                    # 平台接收时间
    coords: str
    altitude: str = ""
    source: str = ""
    device_id: str | None = None         # 判明后的实际设备
    occupancy_id: int | None = None      # 命中的旧号占用（部署期）
    status: str = AttributionStatus.UNRESOLVED.value
    disposition: str = Disposition.MANUAL_REVIEW_QUEUE.value
    recollection_batch_id: int | None = None
    protected_new_code_point: bool = False  # 新号接收的有效点，回滚不得清除
    duplicate_of: int | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecollectionBatch:
    """按实际设备组织的重采/回收核查批次，供库管跟踪。"""

    batch_id: int
    device_id: str
    reason: str
    created_at: str
    point_ids: list[int] = field(default_factory=list)
    closed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
