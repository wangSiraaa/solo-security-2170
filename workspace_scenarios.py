"""Fictional tabletop scenarios for the practice-lease transfer desk.

Timeline uses two slots:

* 第 1 档 = 2026-11-26 晚间（本档）
* 第 2 档 = 2026-11-27 上午（下一档）

The recovery counter is seeded first; the workspace room then reads it through
the read-only 恢复柜 adapter.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from recovery_desk import Desk, DeskError, jdumps, jloads, now_iso
from workspace_desk import WorkspaceDesk, WorkspaceError

SLOT1 = 1
SLOT2 = 2
T1 = "2026-11-26T20:00:00"
T2 = "2026-11-27T09:00:00"

# 甲：已合法签收，旧设备下一档才归还，接受改约（复用路线）
JIA = "stu-jia"
JIA_OLD, JIA_NEW = "dev-jia-old", "dev-jia-new"
JIA_SPACE, JIA_LEASE = "space-jia-old", "lease-jia"
# 乙：预约稍晚、材料齐、只能用备用空间，最后一个在场档
YI = "stu-yi"
YI_OLD, YI_NEW = "dev-yi-old", "dev-yi-new"
YI_SPACE, YI_LEASE = "space-yi-old", "lease-yi"
# 丙：一笔有确定清洁记录、工位空闲的正常交割
BING = "stu-bing"
BING_OLD, BING_NEW = "dev-bing-old", "dev-bing-new"
BING_SPACE, BING_LEASE = "space-bing-old", "lease-bing"
# 丁：新设备只领单未签收
DING = "stu-ding"
DING_OLD, DING_NEW = "dev-ding-old", "dev-ding-new"
DING_SPACE, DING_SPARE = "space-ding-old", "space-ding-spare"
# 戊：单子在恢复柜被暂停
WU = "stu-wu"
WU_OLD, WU_NEW = "dev-wu-old", "dev-wu-new"
WU_SPACE, WU_LEASE = "space-wu-old", "lease-wu"

SPARE = "space-spare-1"


def expect_error(marker: str, fn: Any) -> str:
    try:
        fn()
    except (DeskError, WorkspaceError) as exc:
        if marker not in str(exc):
            raise AssertionError(f"期望错误包含 {marker!r}，实际：{exc}") from exc
        return str(exc)
    raise AssertionError(f"期望失败 {marker}，但调用成功了")


def _seed_signed_takeover(rd: Desk, account: str, old_dev: str, new_dev: str,
                          label: str, *, revision_value: str = "5") -> str:
    """在恢复柜造一笔：两个独立来源 -> 开单 -> 领单 -> 签收 -> 真实修订。"""
    rd.add_account(account, label, at=T1)
    rd.add_device(old_dev, account, f"{label}旧设备", role="old", at=T1)
    rd.add_device(new_dev, account, f"{label}新设备", role="new", at=T1)
    p, w = f"src-{account}-paper", f"src-{account}-witness"
    cp, cw = f"cred-{account}-paper", f"cred-{account}-witness"
    rd.add_source(p, account, "paper_booklet", f"{label}纸册", at=T1)
    rd.add_source(w, account, "witness_desk", f"{label}见证席", at=T1)
    rd.add_credential(cp, account, p, "纸册码", at=T1)
    rd.add_credential(cw, account, w, "见证码", at=T1)
    app = f"app-{account}"
    rd.submit_application(app, account, old_device_id=old_dev,
                          new_device_id=new_dev, at=T1)
    rd.add_confirmation(f"cnf-{account}-p", account, p, application_id=app,
                        credential_id=cp, at=T1)
    rd.add_confirmation(f"cnf-{account}-w", account, w, application_id=app,
                        credential_id=cw, at=T1)
    oid = f"ord-{account}"
    rd.issue_order(app, oid, at=T1)
    rd.claim_order(oid, new_dev, at=T1)
    rd.sign_order_receipt(oid, new_dev, at=T1)
    rd.change_setting(account, new_dev, revision_value, order_id=oid, at=T1)
    return oid


def _seed_unsigned_takeover(rd: Desk) -> None:
    """丁：新设备只领单、未签收；无生效修订。"""
    account, old_dev, new_dev = DING, DING_OLD, DING_NEW
    rd.add_account(account, "丁 Example", note="只领单未签收", at=T1)
    rd.add_device(old_dev, account, "丁旧设备", role="old", at=T1)
    rd.add_device(new_dev, account, "丁新设备", role="new", at=T1)
    p, w = f"src-{account}-paper", f"src-{account}-witness"
    rd.add_source(p, account, "paper_booklet", "丁纸册", at=T1)
    rd.add_source(w, account, "witness_desk", "丁见证席", at=T1)
    rd.add_credential(f"cred-{account}-p", account, p, "纸册码", at=T1)
    rd.add_credential(f"cred-{account}-w", account, w, "见证码", at=T1)
    app = f"app-{account}"
    rd.submit_application(app, account, old_device_id=old_dev,
                          new_device_id=new_dev, at=T1)
    rd.add_confirmation(f"cnf-{account}-p", account, p, application_id=app, at=T1)
    rd.add_confirmation(f"cnf-{account}-w", account, w, application_id=app, at=T1)
    oid = f"ord-{account}"
    rd.issue_order(app, oid, at=T1)
    rd.claim_order(oid, new_dev, at=T1)
    # 故意不签收。


def seed_recovery_facts(rd: Desk) -> None:
    """恢复柜履历：甲/乙/丙已签收并有真实修订；丁只领单；戊被暂停。"""
    _seed_signed_takeover(rd, JIA, JIA_OLD, JIA_NEW, "甲")
    _seed_signed_takeover(rd, YI, YI_OLD, YI_NEW, "乙")
    _seed_signed_takeover(rd, BING, BING_OLD, BING_NEW, "丙")
    _seed_unsigned_takeover(rd)

    # 戊：签收后来源撤销，单子暂停（暂停发生在第 2 档）。
    oid = _seed_signed_takeover(rd, WU, WU_OLD, WU_NEW, "戊")
    rd.conn.execute("UPDATE orders SET state='paused' WHERE id=?", (oid,))
    rd.conn.execute(
        """INSERT INTO audit_events(at, account_id, actor, action, result,
                                    error_code, detail_json)
           VALUES (?,?,'desk','order.validate','rejected','EVIDENCE_REVOKED',?)""",
        (T2, WU, jdumps({"order_id": oid})),
    )
    rd.conn.commit()


def build_world(ws: WorkspaceDesk, rd: Desk) -> None:
    """搭出展馆真实的模拟容量账：旧空间与备用空间物理隔离。"""
    seed_recovery_facts(rd)
    # 容量账：4 个在用旧空间 + 全天启用余量；竞赛日真正稀缺的是那 1 间干净备用空间。
    # 容量上限的强制效果由 test_room_capacity_blocks_extra_opening 单独收紧验证。
    ws.set_max_concurrent(10)

    for sid, name in (
        (JIA, "甲"), (YI, "乙"), (BING, "丙"), (DING, "丁"), (WU, "戊"),
    ):
        ws.add_student(sid, name)
        ws.grant_shift_permit(sid, SLOT1)
        ws.grant_shift_permit(sid, SLOT2)

    # 实际领还台账：甲/乙/丙/戊的旧设备本档仍借出；丙的旧设备稍后归还。
    for dev, stu, role in (
        (JIA_OLD, JIA, "old"), (JIA_NEW, JIA, "new"),
        (YI_OLD, YI, "old"), (YI_NEW, YI, "new"),
        (BING_OLD, BING, "old"), (BING_NEW, BING, "new"),
        (DING_OLD, DING, "old"), (DING_NEW, DING, "new"),
        (WU_OLD, WU, "old"), (WU_NEW, WU, "new"),
    ):
        ws.record_loan(dev, stu, role, SLOT1)

    # 独立空间：三台在用旧空间 + 一间干净备用空间（物理隔离）。
    ws.add_space(JIA_SPACE, "assigned", "in_use", SLOT1)
    ws.add_space(YI_SPACE, "assigned", "in_use", SLOT1)
    ws.add_space(BING_SPACE, "assigned", "in_use", SLOT1)
    ws.add_space(WU_SPACE, "assigned", "in_use", SLOT1)
    ws.add_space(DING_SPACE, "assigned", "in_use", SLOT1)
    ws.add_space(SPARE, "spare", "clean", SLOT1)
    ws.add_space(DING_SPARE, "spare", "clean", SLOT1)
    ws.set_contention_spare(SPARE)

    ws.add_lease(JIA_LEASE, JIA, JIA_OLD, JIA_SPACE, revision_no=1)
    ws.add_lease(YI_LEASE, YI, YI_OLD, YI_SPACE, revision_no=1)
    ws.add_lease(BING_LEASE, BING, BING_OLD, BING_SPACE, revision_no=1)
    ws.add_lease(WU_LEASE, WU, WU_OLD, WU_SPACE, revision_no=1)
    ws.add_lease("lease-ding", DING, DING_OLD, DING_SPACE, revision_no=None)

    # 旧设备留在旧空间的草稿：交割绝不能把它带到新空间。
    ws.add_file("file-jia-draft", JIA_SPACE, JIA_OLD, "jia-draft.txt",
                "secret: 甲旧设备私有草稿")
    ws.add_file("file-yi-draft", YI_SPACE, YI_OLD, "yi-draft.txt",
                "secret: 乙旧设备私有草稿")
    ws.add_file("file-bing-draft", BING_SPACE, BING_OLD, "bing-draft.txt",
                "secret: 丙旧设备私有草稿")


# ---------- 主剧情：两份预约争一间干净备用空间 ----------

def run_contention_day(ws: WorkspaceDesk) -> dict[str, Any]:
    out: dict[str, Any] = {}

    # 本档两份实际预约。甲接受改约；乙这是最后一个在场档，不能改约。
    ws.add_reservation("res-jia-1", JIA_LEASE, JIA_NEW, SLOT1, "spare",
                       can_reschedule=True, material_complete=True)
    ws.add_reservation("res-yi-1", YI_LEASE, YI_NEW, SLOT1, "spare",
                       can_reschedule=False, material_complete=True)

    # 恢复柜可查：签收事实、生效修订、领单/暂停时点。
    jia_fact = ws.recovery_fact(JIA_NEW)
    yi_fact = ws.recovery_fact(YI_NEW)
    assert jia_fact.accepted and jia_fact.effective_revision_no is not None
    assert yi_fact.accepted and yi_fact.effective_revision_no is not None
    out["jia_claim_slot"] = jia_fact.claim_only_slot
    out["yi_claim_slot"] = yi_fact.claim_only_slot

    decision = ws.decide_clean_spare(SLOT1)
    out["decision"] = decision
    assert decision["winner_reservation"] == "res-yi-1"
    assert decision["spare_space"] == SPARE

    # 乙立即凭依据启用干净备用空间；旧设备使用权同档关闭。
    yi_ho = decision["winner_handover"]
    ws.activate_handover(yi_ho, SLOT1)
    out["yi_handover"] = ws.lease_view(YI_LEASE)
    assert ws.can_open(YI_NEW, SPARE)
    assert not ws.can_open(YI_OLD, YI_SPACE)
    assert ws.space_row(YI_SPACE)["state"] == "pending_clean"

    # 甲改约到下一档，并选择复用同独立资源的服务（省备用空间，但要等）。
    out["jia_rescheduled"] = ws.lease_view(JIA_LEASE)
    jia_ho = ws.issue_handover(JIA_LEASE, JIA_NEW, "reuse", SLOT1)
    # 旧设备未归还，本档既不能假报清洁，也不能启用复用交割。
    expect_error("DEVICE_NOT_RETURNED",
                 lambda: ws.mark_pending_clean(JIA_SPACE, SLOT1))
    expect_error("DEVICE_NOT_RETURNED",
                 lambda: ws.activate_handover(jia_ho["id"], SLOT1))
    out["pending_after_slot1"] = ws.pending_handover_orders()
    assert jia_ho["id"] in out["pending_after_slot1"]
    assert yi_ho not in out["pending_after_slot1"]

    # 容量账：乙的新空间在用、甲/乙旧空间都还占着（乙待清洁、甲在用）。
    out["occupied_slot1"] = ws.occupied_count()
    assert ws.space_row(SPARE)["state"] == "in_use"

    # 第 2 档：甲旧设备实际归还 -> 确定清洁 -> 复用启用。
    ws.return_device(JIA_OLD, SLOT2)
    # 归还本身不会让空间变干净；仍登记不了清洁，因为状态还是 in_use。
    expect_error("NOT_PENDING_CLEAN",
                 lambda: ws.clean_space(JIA_SPACE, SLOT2))
    ws.mark_pending_clean(JIA_SPACE, SLOT2)
    ws.clean_space(JIA_SPACE, SLOT2)
    assert ws.space_row(JIA_SPACE)["state"] == "clean"
    ws.activate_handover(jia_ho["id"], SLOT2)

    out["jia_view"] = ws.lease_view(JIA_LEASE)
    out["yi_view"] = ws.lease_view(YI_LEASE)
    assert ws.can_open(JIA_NEW, JIA_SPACE)
    assert not ws.can_open(JIA_OLD, JIA_SPACE)
    # 同一独立资源被复用，没有多开备用空间。
    assert ws.space_row(JIA_SPACE)["bound_device_id"] == JIA_NEW
    out["occupied_slot2"] = ws.occupied_count()
    out["clean_spares_left"] = ws.clean_spare_ids()

    # 草稿复制在任何路线都被禁止。
    out["jia_draft_blocked"] = expect_error(
        "CONTENT_MIGRATION_FORBIDDEN",
        lambda: ws.carry_drafts(jia_ho["id"]))
    out["yi_draft_blocked"] = expect_error(
        "CONTENT_MIGRATION_FORBIDDEN",
        lambda: ws.carry_drafts(yi_ho))
    return out


# ---------- 正常交割：有确定清洁记录、工位空闲 ----------

def run_normal_handover(ws: WorkspaceDesk) -> dict[str, Any]:
    ws.return_device(BING_OLD, SLOT1)
    ws.mark_pending_clean(BING_SPACE, SLOT1)
    ws.clean_space(BING_SPACE, SLOT1)
    ws.add_reservation("res-bing-1", BING_LEASE, BING_NEW, SLOT1, "reuse",
                       can_reschedule=True, material_complete=True)
    ho = ws.issue_handover(BING_LEASE, BING_NEW, "reuse", SLOT1)
    ws.activate_handover(ho["id"], SLOT1)
    view = ws.lease_view(BING_LEASE)
    assert ws.can_open(BING_NEW, BING_SPACE)
    assert not ws.can_open(BING_OLD, BING_SPACE)
    basis = jloads(ho["basis_json"])
    assert basis["content_carried"] is False
    return {"handover": view, "basis": basis}


# ---------- 守卫剧情 ----------

def run_unsigned_guard(ws: WorkspaceDesk) -> dict[str, Any]:
    out: dict[str, Any] = {}
    # 丁只领单未签收：登记台不能颁交割依据。
    out["unsigned_blocked"] = expect_error(
        "ORDER_NOT_SIGNED",
        lambda: ws.issue_handover("lease-ding", DING_NEW, "spare", SLOT1,
                                  target_space_id=DING_SPARE))
    # 恢复签收后，若工位室只把可用空间从干净改成待清洁，同一份交割也不能假开通：
    # 登记台只接受干净备用空间，依据在颁证环节即被拒。
    rd = Desk(ws.recovery_path)
    rd.sign_order_receipt("ord-stu-ding", DING_NEW, at=T2)
    rd.change_setting(DING, DING_NEW, "5",
                      order_id="ord-stu-ding", at=T2)
    rd.close()
    ws.set_pending_clean_admin(DING_SPARE, SLOT2)
    out["pending_clean_blocked"] = expect_error(
        "SPARE_NOT_CLEAN",
        lambda: ws.issue_handover("lease-ding", DING_NEW, "spare", SLOT2,
                                  target_space_id=DING_SPARE))
    return out


def run_paused_guard(ws: WorkspaceDesk) -> str:
    return expect_error(
        "LEASE_PAUSED",
        lambda: ws.issue_handover(WU_LEASE, WU_NEW, "reuse", SLOT2))


def run_idempotency_guard(ws: WorkspaceDesk) -> dict[str, Any]:
    """新租约 + 两个不同设备编号复核；重试同一交割不得多占空间。"""
    ws.add_student("stu-geng", "庚")
    ws.grant_shift_permit("stu-geng", SLOT1)
    rd = Desk(ws.recovery_path)
    _seed_signed_takeover(rd, "stu-geng", "dev-geng-old", "dev-geng-new", "庚")
    rd.close()
    ws.record_loan("dev-geng-old", "stu-geng", "old", SLOT1)
    ws.record_loan("dev-geng-new", "stu-geng", "new", SLOT1)
    ws.add_space("space-geng-old", "assigned", "in_use", SLOT1)
    ws.add_lease("lease-geng", "stu-geng", "dev-geng-old", "space-geng-old",
                 revision_no=1)
    ws.add_space("space-geng-spare", "spare", "clean", SLOT1)

    ho1 = ws.issue_handover("lease-geng", "dev-geng-new", "spare", SLOT1,
                            target_space_id="space-geng-spare")
    ho2 = ws.issue_handover("lease-geng", "dev-geng-new", "spare", SLOT1,
                            target_space_id="space-geng-spare")
    assert ho1["id"] == ho2["id"]
    ws.activate_handover(ho1["id"], SLOT1)
    spaces_before = ws.occupied_count()
    ws.activate_handover(ho1["id"], SLOT1)  # 重试必须幂等
    assert ws.occupied_count() == spaces_before

    # 用另一台设备编号复核同一租约：拒绝，且不占新空间。
    err = expect_error(
        "HANDOVER_DEVICE_MISMATCH",
        lambda: ws.issue_handover("lease-geng", "dev-geng-other", "spare", SLOT1,
                                  target_space_id="space-geng-spare"))
    return {"handover_id": ho1["id"], "mismatch_error": err,
            "occupied": ws.occupied_count()}


def run_demo(ws_db_path: str | Path, recovery_db_path: str | Path) -> int:
    print("== 练习空间租约迁移：桌面演练 ==")
    rd = Desk(recovery_db_path).reset()
    try:
        with WorkspaceDesk(ws_db_path, recovery_db_path).reset() as ws:
            build_world(ws, rd)
            print("[1/4] 恢复柜履历与工位室容量账已建立；干净备用空间仅 "
                  f"{ws.clean_spare_ids()}")

            day = run_contention_day(ws)
            print("[2/4] 甲乙争一间备用空间：")
            print(f"      裁决赢家={day['decision']['winner_reservation']} "
                  f"备用={day['decision']['spare_space']}；输家改约下一档")
            print(f"      乙：第 {day['yi_view']['exit_slot']} 档退出旧会话，"
                  f"第 {day['yi_view']['activated_slot']} 档启用 {SPARE}")
            print(f"      甲：第 {day['jia_view']['exit_slot']} 档退出，"
                  f"第 {day['jia_view']['activated_slot']} 档复用同一干净空间")
            print(f"      待办交割单：{day['pending_after_slot1']}")
            print("      草稿复制两次均被 CONTENT_MIGRATION_FORBIDDEN 拒绝")

            normal = run_normal_handover(ws)
            print("[3/4] 丙正常交割：确定清洁记录后复用旧空间，"
                  f"启用档={normal['handover']['activated_slot']}，依据不含旧内容")

            unsigned = run_unsigned_guard(ws)
            paused_err = run_paused_guard(ws)
            idem = run_idempotency_guard(ws)
            print("[4/4] 守卫：")
            print("      丁只领单未签收 -> "
                  + unsigned["unsigned_blocked"].split(":")[0])
            print("      恢复签收但空间仅改待清洁 -> "
                  + unsigned["pending_clean_blocked"].split(":")[0])
            print("      戊暂停单 -> " + paused_err.split(":")[0])
            print(f"      庚同单重试幂等、换设备编号复核被拒（占用={idem['occupied']}）")

            problems = ws.verify()
            if problems:
                print("校验失败：")
                for p in problems:
                    print(" -", p)
                return 1
            print("\n校验通过：容量账一致，在用空间均有开放使用权，无虚假日清洁。")
    finally:
        rd.close()
    return 0
