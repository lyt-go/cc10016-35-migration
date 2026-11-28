"""设备身份归属切换测试。

覆盖业务规则：
  1. 旧号按有效期对应实际设备，旧号重用前后的定位不合并；
  2. 切换期间迟到的旧号定位按采集时间归属，进入正确设备的重采批次；
  3. 无法判明归属的旧点转人工核查队列，不进入任何设备重采；
  4. 旧号/新号并发上报同一采集事件只落一个点；
  5. 历史定位可按旧号 + 采集日期查回；回滚不清除新号已接收有效点；
  6. 缺少归属材料不允许把调查结果改写到设备；
  7. 存量迁移走同一接入规则；
  8. 信号检查消费设备归属切换依据；
  9. 完整 T01 场景：9 月/10 月两次占用、回收补传并重发、切回旧读法。

可直接运行：python3 backend/tests/test_device_identity.py
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.identity.ingest import location_ingest
from app.identity.migration import migration_service
from app.identity.recollection import recollection_service
from app.identity.registry import device_registry
from app.identity.models import MANUAL_REVIEW_QUEUE, ReadingMode


def fresh_domain() -> None:
    device_registry.reset()
    location_ingest.reset()
    recollection_service.reset()
    migration_service.reset()


def build_t01_registry() -> tuple[str, str]:
    """T01：设备 A 9 月占用、设备 B 10 月占用同一旧号 T01。"""
    fresh_domain()
    device_registry.register_device(
        "DEV-A", device_type="项圈", wear_target="羚牛A", evidence_refs=["EA-入库单"]
    )
    device_registry.register_device(
        "DEV-B", device_type="项圈", wear_target="羚牛B", evidence_refs=["EB-入库单"]
    )
    device_registry.register_occupancy(
        "T01", "DEV-A", "2026-09-01", "2026-10-01",
        evidence_refs=["EA-9月部署单"], note="9月占用",
    )
    device_registry.register_occupancy(
        "T01", "DEV-B", "2026-10-01", "2026-11-01",
        evidence_refs=["EB-10月部署单"], note="10月占用",
    )
    return "DEV-A", "DEV-B"


class TestOccupancyRules(unittest.TestCase):
    def setUp(self) -> None:
        fresh_domain()

    def test_occupancy_requires_evidence(self):
        device_registry.register_device("DEV-X", evidence_refs=["EX"])
        with self.assertRaises(ValueError):
            device_registry.register_occupancy(
                "T99", "DEV-X", "2026-09-01", "2026-10-01", evidence_refs=[]
            )

    def test_overlapping_occupancy_rejected(self):
        device_registry.register_device("DEV-X", evidence_refs=["EX"])
        device_registry.register_device("DEV-Y", evidence_refs=["EY"])
        device_registry.register_occupancy(
            "T99", "DEV-X", "2026-09-01", "2026-10-01", evidence_refs=["E1"]
        )
        # 同一旧号有效期重叠即拒绝，从登记层面保证旧号重用前后定位不合并。
        with self.assertRaises(ValueError):
            device_registry.register_occupancy(
                "T99", "DEV-Y", "2026-09-15", "2026-10-15", evidence_refs=["E2"]
            )
        # 相邻半开区间（10-01 接续）允许登记。
        device_registry.register_occupancy(
            "T99", "DEV-Y", "2026-10-01", "2026-11-01", evidence_refs=["E2"]
        )
        self.assertEqual(len(device_registry.occupancies_for("T99")), 2)

    def test_unknown_device_occupancy_rejected(self):
        with self.assertRaises(ValueError):
            device_registry.register_occupancy(
                "T99", "DEV-NOPE", "2026-09-01", "2026-10-01", evidence_refs=["E"]
            )


class TestAttributionAndHandover(unittest.TestCase):
    def setUp(self) -> None:
        self.dev_a, self.dev_b = build_t01_registry()

    def test_legacy_reuse_points_not_merged(self):
        # 同一旧号 T01：9 月点归 A，10 月点归 B。
        sept = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-09-15T08:00",
            "coords": "30.1,102.1", "event_uid": "evt-sep",
        })
        octo = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-10-10T08:00",
            "coords": "30.2,102.2", "event_uid": "evt-oct",
        })
        self.assertEqual(sept["point"]["device_id"], "DEV-A")
        self.assertEqual(octo["point"]["device_id"], "DEV-B")
        self.assertNotEqual(
            sept["point"]["recollection_batch_id"], octo["point"]["recollection_batch_id"]
        )
        self.assertEqual(location_ingest.received_count("DEV-A"), 1)
        self.assertEqual(location_ingest.received_count("DEV-B"), 1)

    def test_late_legacy_point_during_handover(self):
        """10 月回收期间才收到一笔 9 月采集的迟到旧号定位：按采集时间归 A。"""
        # B 已开始回收核查，先产生 B 的 10 月点并建立 B 的重采批次。
        b_point = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-10-05T09:00",
            "coords": "31.0,103.0", "event_uid": "evt-b1",
        })
        late = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-09-20T07:30",  # 实际采集在 9 月
            "coords": "29.9,101.9", "event_uid": "evt-late-sep",
        })
        self.assertEqual(late["point"]["device_id"], "DEV-A")
        self.assertEqual(late["point"]["occupancy_id"], 1)
        # 库管视角：迟到点进入 A 的重采批次，而非 B 的回收核查批次。
        a_batches = recollection_service.list_batches("DEV-A")
        b_batches = recollection_service.list_batches("DEV-B")
        self.assertEqual(len(a_batches), 1)
        self.assertEqual(len(b_batches), 1)
        self.assertIn(late["point"]["point_id"], a_batches[0]["point_ids"])
        self.assertIn(b_point["point"]["point_id"], b_batches[0]["point_ids"])
        self.assertNotIn(late["point"]["point_id"], b_batches[0]["point_ids"])

    def test_unresolved_old_point_goes_manual_queue(self):
        """占用段之间/之外的旧点无法判明归属：只进人工队列，不进任何重采。"""
        point = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-08-20T08:00",
            "coords": "30.0,102.0", "event_uid": "evt-gap",
        })
        self.assertIsNone(point["point"]["device_id"])
        self.assertEqual(point["point"]["disposition"], "人工核查队列")
        self.assertIsNone(point["point"]["recollection_batch_id"])
        queue = location_ingest.manual_review_queue()
        self.assertEqual([p["point_id"] for p in queue], [point["point"]["point_id"]])
        verify = location_ingest.verify_point_attribution(point["point"]["point_id"])
        self.assertIn(MANUAL_REVIEW_QUEUE, verify["handling_hint"])
        self.assertFalse(verify["basis_consistent"] or verify["resolved_device_id"])

    def test_concurrent_legacy_and_new_code_single_event(self):
        """同一实际采集事件用旧号 T01 与新号 DEV-B 并发上报，只处理一次。"""
        common = {"collected_at": "2026-10-12T10:00", "coords": "30.5,102.5"}
        outcomes: list[dict] = []

        def report(code: str) -> None:
            outcomes.append(location_ingest.ingest({
                **common, "code": code, "event_uid": "evt-same",
            }))

        t1 = threading.Thread(target=report, args=("T01",))
        t2 = threading.Thread(target=report, args=("DEV-B",))
        t1.start(); t2.start(); t1.join(); t2.join()

        points = location_ingest.list_points()
        self.assertEqual(len(points), 1, "并发新旧号上报不得形成两个待核点")
        self.assertEqual(sum(1 for o in outcomes if not o["deduplicated"]), 1)
        self.assertEqual(sum(1 for o in outcomes if o["deduplicated"]), 1)
        self.assertEqual(points[0]["device_id"], "DEV-B")
        # 新号参与过该事件：点受回滚保护。
        self.assertTrue(points[0]["protected_new_code_point"])

    def test_resend_without_event_uid_dedup_by_fingerprint(self):
        first = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-09-10T08:00", "coords": "30.1,102.1",
        })
        resent = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-09-10T08:00", "coords": "30.1,102.1",
        })
        self.assertTrue(resent["deduplicated"])
        self.assertEqual(resent["duplicate_of"], first["point"]["point_id"])
        self.assertEqual(len(location_ingest.list_points()), 1)

    def test_history_query_by_legacy_and_date(self):
        location_ingest.ingest({
            "code": "T01", "collected_at": "2026-09-05T08:00",
            "coords": "30.1,102.1", "event_uid": "h1",
        })
        location_ingest.ingest({
            "code": "T01", "collected_at": "2026-10-05T08:00",
            "coords": "30.2,102.2", "event_uid": "h2",
        })
        location_ingest.ingest({
            "code": "DEV-B", "collected_at": "2026-10-20T08:00",
            "coords": "30.3,102.3", "event_uid": "h3",
        })
        # 新号点也能反查到旧号 T01。
        full = location_ingest.history_by_legacy("T01")
        self.assertEqual(len(full), 3)
        sept = location_ingest.history_by_legacy(
            "T01", date_from="2026-09-01", date_to="2026-09-30"
        )
        self.assertEqual([p["event_uid"] for p in sept], ["h1"])


class TestInvestigationGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.dev_a, self.dev_b = build_t01_registry()

    def test_reassign_without_evidence_rejected(self):
        point = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-08-15T08:00",
            "coords": "30.0,102.0", "event_uid": "iv1",
        })
        result = location_ingest.reassign_in_investigation(
            point["point"]["point_id"], "DEV-A", evidence_refs=[]
        )
        self.assertFalse(result["ok"])
        # 归属保持无法判明，未被改写到任何设备。
        again = location_ingest.get_point(point["point"]["point_id"])
        self.assertIsNone(again["device_id"])
        self.assertEqual(again["status"], "无法判明归属")

    def test_reassign_with_evidence_allowed(self):
        point = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-08-15T08:00",
            "coords": "30.0,102.0", "event_uid": "iv2",
        })
        result = location_ingest.reassign_in_investigation(
            point["point"]["point_id"], "DEV-A", evidence_refs=["人工核查笔录P-01"]
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["point"]["device_id"], "DEV-A")
        self.assertEqual(result["point"]["status"], "已判明归属")
        self.assertIsNotNone(result["point"]["recollection_batch_id"])


class TestReadingModeAndBasis(unittest.TestCase):
    def setUp(self) -> None:
        self.dev_a, self.dev_b = build_t01_registry()

    def test_switch_basis_structure(self):
        basis = device_registry.switch_basis()
        t01 = next(item for item in basis["legacy_codes"] if item["legacy_code"] == "T01")
        self.assertEqual([s["device_id"] for s in t01["segments"]], ["DEV-A", "DEV-B"])
        self.assertEqual(t01["manual_queue"], MANUAL_REVIEW_QUEUE)
        self.assertEqual(basis["reading_mode"], "legacy")

    def test_reading_mode_switch_and_canonical_code(self):
        # 旧读法：规范编码即上报旧号。
        self.assertEqual(
            device_registry.canonical_code("T01", "2026-10-10T08:00"), "T01"
        )
        device_registry.set_reading_mode(ReadingMode.IDENTITY)
        # 身份读法：同一旧号按采集时间解析成对应新设备身份。
        self.assertEqual(
            device_registry.canonical_code("T01", "2026-10-10T08:00"), "DEV-B"
        )
        self.assertEqual(
            device_registry.canonical_code("T01", "2026-09-10T08:00"), "DEV-A"
        )
        # 切回旧读法。
        device_registry.set_reading_mode(ReadingMode.LEGACY)
        self.assertEqual(
            device_registry.canonical_code("T01", "2026-10-10T08:00"), "T01"
        )
        # 无依据的编号两种模式都原样返回，不猜测。
        self.assertEqual(
            device_registry.canonical_code("T01", "2026-08-01T08:00"), "T01"
        )


class TestMigrationAndRollback(unittest.TestCase):
    def setUp(self) -> None:
        fresh_domain()

    def test_migration_and_rollback_protects_new_code_points(self):
        result = migration_service.migrate_legacy_records()
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["location_rows_replayed"], 3)
        # 种子位置编号（LOCA-*）在切换依据中无占用，全部进人工队列。
        self.assertEqual(
            result["manual_queue_size"], result["location_rows_replayed"]
        )

        # 迁移后新号收到一笔有效点。
        device_registry.register_occupancy(
            "TRAC-0001", "TRAC-0001", "2026-09-01", "2026-12-01",
            evidence_refs=["迁移后补登记部署单"],
        )
        new_point = location_ingest.ingest({
            "code": "TRAC-0001", "collected_at": "2026-10-01T08:00",
            "coords": "30.0,102.0", "event_uid": "post-migration-1",
        })
        self.assertTrue(new_point["point"]["protected_new_code_point"])
        kept_id = new_point["point"]["point_id"]

        rollback = migration_service.rollback()
        self.assertTrue(rollback["ok"])
        # 回滚不清除任何点，新号有效点及其设备建档保留。
        self.assertEqual(
            rollback["total_points_kept"], len(location_ingest.list_points())
        )
        self.assertIn(kept_id, rollback["protected_point_ids"])
        surviving = location_ingest.get_point(kept_id)
        self.assertEqual(surviving["device_id"], "TRAC-0001")
        self.assertEqual(surviving["status"], "已判明归属")
        self.assertIsNotNone(device_registry.get_device("TRAC-0001"))
        # 旧号历史查询不受回滚影响。
        self.assertTrue(
            all(p["legacy_code"] for p in location_ingest.history_by_legacy("LOCA-0001"))
        )


class TestT01FullScenario(unittest.TestCase):
    """题面 T01 端到端：两次占用、10 月回收补传 9 月定位并重发、切回旧读法。"""

    def setUp(self) -> None:
        self.dev_a, self.dev_b = build_t01_registry()

    def test_full_t01(self):
        # 1. 9 月正常采集两笔（A）。
        for day, uid in (("2026-09-10T08:00", "t01-0910"), ("2026-09-20T08:00", "t01-0920")):
            location_ingest.ingest({
                "code": "T01", "collected_at": day, "coords": f"30.1,102.{day[9:11]}",
                "event_uid": uid,
            })

        # 2. 10 月 B 接手，开始回收核查并产生 10 月点。
        b_point = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-10-08T08:00",
            "coords": "30.9,102.9", "event_uid": "t01-1008",
        })
        self.assertEqual(b_point["point"]["device_id"], "DEV-B")

        # 3. 10 月回收时补传一笔 9 月迟到定位，随后重发同一事件。
        backfill = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-09-25T08:00",
            "coords": "29.8,101.8", "event_uid": "t01-backfill",
        })
        resend = location_ingest.ingest({
            "code": "T01", "collected_at": "2026-09-25T08:00",
            "coords": "29.8,101.8", "event_uid": "t01-backfill",
        })
        self.assertEqual(backfill["point"]["device_id"], "DEV-A")
        self.assertTrue(resend["deduplicated"])
        self.assertEqual(resend["duplicate_of"], backfill["point"]["point_id"])

        # 4. 新号 DEV-B 也上报同一 10 月采集事件（并发兼容），仍只有一个点。
        concurrent = location_ingest.ingest({
            "code": "DEV-B", "collected_at": "2026-10-08T08:00",
            "coords": "30.9,102.9", "event_uid": "t01-1008",
        })
        self.assertTrue(concurrent["deduplicated"])

        # 5. 切到身份读法再切回旧读法，归属结论不变。
        device_registry.set_reading_mode(ReadingMode.IDENTITY)
        self.assertEqual(
            device_registry.canonical_code("T01", "2026-09-25T08:00"), "DEV-A"
        )
        device_registry.set_reading_mode(ReadingMode.LEGACY)
        self.assertEqual(
            device_registry.canonical_code("T01", "2026-09-25T08:00"), "T01"
        )

        # ---- 核对来源设备、实际重采对象与已接收位置数量 ----
        self.assertEqual(location_ingest.received_count("DEV-A"), 3)  # 0910/0920/补传
        self.assertEqual(location_ingest.received_count("DEV-B"), 1)  # 1008
        total = len(location_ingest.list_points())
        self.assertEqual(total, 4, "重发与并发上报均不得产生新点")

        a_batch = recollection_service.list_batches("DEV-A")[0]
        b_batch = recollection_service.list_batches("DEV-B")[0]
        self.assertIn(backfill["point"]["point_id"], a_batch["point_ids"])
        self.assertIn(b_point["point"]["point_id"], b_batch["point_ids"])

        # 异常核查：迟到补传点核对为 A 的 9 月部署期。
        verify = location_ingest.verify_point_attribution(backfill["point"]["point_id"])
        self.assertTrue(verify["basis_consistent"])
        self.assertEqual(verify["resolved_device_id"], "DEV-A")
        self.assertEqual(verify["resolved_occupancy_id"], 1)

        # 历史定位按旧号 T01 + 采集日期可查回全部点。
        sept_history = location_ingest.history_by_legacy(
            "T01", date_from="2026-09-01", date_to="2026-09-30"
        )
        self.assertEqual(len(sept_history), 3)


def run_unittest() -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for cls in [
        TestOccupancyRules,
        TestAttributionAndHandover,
        TestInvestigationGuard,
        TestReadingModeAndBasis,
        TestMigrationAndRollback,
        TestT01FullScenario,
    ]:
        suite.addTests(loader.loadTestsFromTestCase(cls))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(run_unittest())
