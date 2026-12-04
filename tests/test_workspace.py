import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from recovery_desk import Desk, jloads  # noqa: E402
from workspace_desk import WorkspaceDesk, WorkspaceError  # noqa: E402
import workspace_scenarios as ws_scn  # noqa: E402


class WorkspaceDeskTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.recovery_db = Path(self.tmp.name) / "desk.db"
        self.ws_db = Path(self.tmp.name) / "workspace.db"
        self.rd = Desk(self.recovery_db).reset()
        self.ws = WorkspaceDesk(self.ws_db, self.recovery_db).reset()
        ws_scn.build_world(self.ws, self.rd)

    def tearDown(self) -> None:
        self.ws.close()
        self.rd.close()
        self.tmp.cleanup()

    # ---- 恢复柜履历查询 ----

    def test_recovery_cabinet_facts(self) -> None:
        jia = self.ws.recovery_fact(ws_scn.JIA_NEW)
        self.assertTrue(jia.accepted)
        self.assertEqual(jia.effective_revision_no, 1)
        self.assertEqual(jia.claim_only_slot, ws_scn.SLOT1)
        self.assertIsNone(jia.paused_slot)

        ding = self.ws.recovery_fact(ws_scn.DING_NEW)
        self.assertFalse(ding.accepted)
        self.assertEqual(ding.state, "collected")
        self.assertEqual(ding.claim_only_slot, ws_scn.SLOT1)
        self.assertIsNone(ding.effective_revision_no)

        wu = self.ws.recovery_fact(ws_scn.WU_NEW)
        self.assertEqual(wu.state, "paused")
        self.assertEqual(wu.paused_slot, ws_scn.SLOT2)

    # ---- 主剧情：甲乙争一间干净备用空间 ----

    def test_contention_day_spare_to_yi_jia_waits_and_reuses(self) -> None:
        out = ws_scn.run_contention_day(self.ws)

        # 备用空间判给不能改约、最后一个在场档的乙。
        self.assertEqual(out["decision"]["winner_reservation"], "res-yi-1")
        self.assertEqual(out["decision"]["spare_space"], ws_scn.SPARE)
        self.assertIn("res-jia-1", out["decision"]["losers"])

        # 从独立设备查询实际能否打开各自新练习空间。
        self.assertTrue(self.ws.can_open(ws_scn.YI_NEW, ws_scn.SPARE))
        self.assertFalse(self.ws.can_open(ws_scn.YI_OLD, ws_scn.YI_SPACE))
        self.assertTrue(self.ws.can_open(ws_scn.JIA_NEW, ws_scn.JIA_SPACE))
        self.assertFalse(self.ws.can_open(ws_scn.JIA_OLD, ws_scn.JIA_SPACE))

        # 凭租约查：哪张单子仍待、退出与启用各在哪一档。
        jia_ho_id = self.ws.conn.execute(
            "SELECT id FROM handovers WHERE lease_id=?",
            (ws_scn.JIA_LEASE,)).fetchone()["id"]
        self.assertEqual(out["pending_after_slot1"], [jia_ho_id])
        self.assertEqual(out["yi_view"]["exit_slot"], ws_scn.SLOT1)
        self.assertEqual(out["yi_view"]["activated_slot"], ws_scn.SLOT1)
        self.assertEqual(out["jia_view"]["exit_slot"], ws_scn.SLOT2)
        self.assertEqual(out["jia_view"]["activated_slot"], ws_scn.SLOT2)
        self.assertEqual(out["jia_view"]["target_space_id"], ws_scn.JIA_SPACE)
        self.assertEqual(out["yi_view"]["target_space_id"], ws_scn.SPARE)

        # 旧空间与备用空间物理隔离：乙的旧空间待清洁，备用空间在用。
        self.assertEqual(self.ws.space_row(ws_scn.YI_SPACE)["state"],
                         "pending_clean")
        self.assertEqual(self.ws.space_row(ws_scn.SPARE)["state"], "in_use")
        # 甲复用同一独立资源，没有再消耗备用空间；SPARE 已被乙占用，
        # 剩余干净备用空间只有丁那间，旧空间并未被重新当成备用空间投放。
        self.assertEqual(self.ws.space_row(ws_scn.JIA_SPACE)["bound_device_id"],
                         ws_scn.JIA_NEW)
        self.assertEqual(out["clean_spares_left"], [ws_scn.DING_SPARE])

    def test_no_false_cleaning_and_no_draft_copy_before_return(self) -> None:
        # 甲旧设备本档未归还：即使空间被推进到待清洁，也不许登记清洁。
        ho = self.ws.issue_handover(
            ws_scn.JIA_LEASE, ws_scn.JIA_NEW, "reuse", ws_scn.SLOT1)
        with self.assertRaises(WorkspaceError) as ctx:
            self.ws.mark_pending_clean(ws_scn.JIA_SPACE, ws_scn.SLOT1)
        self.assertIn("DEVICE_NOT_RETURNED", str(ctx.exception))
        with self.assertRaises(WorkspaceError) as ctx:
            self.ws.activate_handover(ho["id"], ws_scn.SLOT1)
        self.assertIn("DEVICE_NOT_RETURNED", str(ctx.exception))

        # 即使走备用路线启用乙，旧草稿也绝不进入新空间。
        self.ws.add_reservation(
            "res-dc-yi", ws_scn.YI_LEASE, ws_scn.YI_NEW, ws_scn.SLOT1,
            "spare", can_reschedule=False, material_complete=True)
        decision = self.ws.decide_clean_spare(ws_scn.SLOT1)
        self.ws.activate_handover(decision["winner_handover"], ws_scn.SLOT1)
        with self.assertRaises(WorkspaceError) as ctx:
            self.ws.carry_drafts(decision["winner_handover"])
        self.assertIn("CONTENT_MIGRATION_FORBIDDEN", str(ctx.exception))
        # 新空间里没有任何旧文件。
        leaked = self.ws.conn.execute(
            "SELECT 1 FROM space_files WHERE space_id=?", (ws_scn.SPARE,)
        ).fetchone()
        self.assertIsNone(leaked)

    # ---- 正常交割 ----

    def test_normal_handover_with_real_cleaning_opens_one_space(self) -> None:
        result = ws_scn.run_normal_handover(self.ws)
        self.assertTrue(self.ws.can_open(ws_scn.BING_NEW, ws_scn.BING_SPACE))
        self.assertFalse(self.ws.can_open(ws_scn.BING_OLD, ws_scn.BING_SPACE))
        self.assertFalse(result["basis"]["content_carried"])
        self.assertNotIn("secret", result["basis"])
        # 有确定清洁记录。
        rec = self.ws.conn.execute(
            "SELECT COUNT(*) c FROM cleaning_records WHERE space_id=?",
            (ws_scn.BING_SPACE,),
        ).fetchone()["c"]
        self.assertEqual(rec, 1)

    # ---- 守卫：只领单未签收 / 待清洁不等于干净 ----

    def test_claim_only_order_cannot_get_basis(self) -> None:
        out = ws_scn.run_unsigned_guard(self.ws)
        self.assertIn("ORDER_NOT_SIGNED", out["unsigned_blocked"])
        self.assertIn("SPARE_NOT_CLEAN", out["pending_clean_blocked"])
        # 依据虽已颁，但始终没有开通；空间保持待清洁。
        self.assertEqual(self.ws.space_row(ws_scn.DING_SPARE)["state"],
                         "pending_clean")
        self.assertFalse(self.ws.can_open(ws_scn.DING_NEW, ws_scn.DING_SPARE))

    # ---- 守卫：暂停单 ----

    def test_paused_lease_rejected(self) -> None:
        err = ws_scn.run_paused_guard(self.ws)
        self.assertIn("LEASE_PAUSED", err)

    # ---- 守卫：幂等与换设备编号复核 ----

    def test_retry_is_idempotent_and_other_device_cannot_claim(self) -> None:
        out = ws_scn.run_idempotency_guard(self.ws)
        self.assertEqual(out["mismatch_error"].split(":")[0],
                         "HANDOVER_DEVICE_MISMATCH")
        handovers = self.ws.conn.execute(
            "SELECT COUNT(*) c FROM handovers WHERE lease_id='lease-geng'"
        ).fetchone()["c"]
        self.assertEqual(handovers, 1)
        self.assertTrue(self.ws.can_open("dev-geng-new", "space-geng-spare"))
        self.assertFalse(self.ws.can_open("dev-geng-other", "space-geng-spare"))

    # ---- 守卫：容量 ----

    def test_room_capacity_blocks_extra_opening(self) -> None:
        self.ws.add_reservation(
            "res-cap-yi", ws_scn.YI_LEASE, ws_scn.YI_NEW, ws_scn.SLOT1,
            "spare", can_reschedule=False, material_complete=True)
        self.ws.set_max_concurrent(self.ws.occupied_count())
        decision = self.ws.decide_clean_spare(ws_scn.SLOT1)
        with self.assertRaises(WorkspaceError) as ctx:
            self.ws.activate_handover(decision["winner_handover"], ws_scn.SLOT1)
        self.assertIn("ROOM_AT_CAPACITY", str(ctx.exception))
        # 失败不留半截开通。
        self.assertEqual(self.ws.space_row(ws_scn.SPARE)["state"], "clean")

    # ---- 守卫：当班许可 ----

    def test_missing_shift_permit_blocks_activation(self) -> None:
        self.ws.conn.execute(
            "DELETE FROM shift_permits WHERE student_id=? AND slot=?",
            (ws_scn.BING, ws_scn.SLOT1),
        )
        self.ws.return_device(ws_scn.BING_OLD, ws_scn.SLOT1)
        self.ws.mark_pending_clean(ws_scn.BING_SPACE, ws_scn.SLOT1)
        self.ws.clean_space(ws_scn.BING_SPACE, ws_scn.SLOT1)
        with self.assertRaises(WorkspaceError) as ctx:
            self.ws.issue_handover(
                ws_scn.BING_LEASE, ws_scn.BING_NEW, "reuse", ws_scn.SLOT1)
        self.assertIn("NO_SHIFT_PERMIT", str(ctx.exception))

    # ---- 持久化：重开进程仍可复查 ----

    def test_state_persists_across_reopen(self) -> None:
        ws_scn.run_normal_handover(self.ws)
        self.ws.close()
        with WorkspaceDesk(self.ws_db, self.recovery_db) as reopened:
            self.assertTrue(reopened.can_open(ws_scn.BING_NEW, ws_scn.BING_SPACE))
            self.assertFalse(reopened.can_open(ws_scn.BING_OLD, ws_scn.BING_SPACE))
            self.assertEqual(reopened.verify(), [])
            view = reopened.lease_view(ws_scn.BING_LEASE)
            self.assertEqual(view["state"], "closed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
