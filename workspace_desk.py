#!/usr/bin/env python3
"""Practice-lease transfer desk (workspace room).

Standard library only.  Two SQLite files cooperate:

* the recovery-counter database (``recovery_desk.py``) is the read-only
  恢复柜: it knows whether a new device actually signed for an order, whether
  a real (accepted) revision exists, and at which point the order was merely
  collected or got paused;
* the workspace database is the 工作空间登记台 + 工位室: device loan records,
  independently opened spaces (including clean spare spaces and real
  cleaning records), lease transfer 交割依据, capacity and shift permits.

A handover only reassigns space ownership.  Nothing ever copies old-device
files or drafts into the new space.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from recovery_desk import ROOT, DeskError, jdumps, jloads, now_iso

DEFAULT_WS_DB = ROOT / "data" / "workspace.db"
DEFAULT_RECOVERY_DB = ROOT / "data" / "desk.db"


class WorkspaceError(DeskError):
    """A workspace-room rule violation, message safe to show at the desk."""


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 当班学员使用许可
CREATE TABLE IF NOT EXISTS students (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    permit_valid INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS shift_permits (
    student_id TEXT NOT NULL REFERENCES students(id),
    slot INTEGER NOT NULL,
    PRIMARY KEY (student_id, slot)
);

-- 设备实际领还记录（工位室不看声明，只看这本台账）
CREATE TABLE IF NOT EXISTS device_loans (
    device_id TEXT PRIMARY KEY,
    student_id TEXT NOT NULL REFERENCES students(id),
    role TEXT NOT NULL,              -- old / new
    checked_out_slot INTEGER NOT NULL,
    returned_slot INTEGER,
    returned_at TEXT
);

-- 独立空间（独立工作空间 = 独立资源）。物理隔离靠独立 space_id 表达。
CREATE TABLE IF NOT EXISTS spaces (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,             -- assigned / spare
    state TEXT NOT NULL,            -- clean/in_use/pending_clean
    bound_device_id TEXT,
    lease_id TEXT,
    opened_slot INTEGER,
    cleaned_slot INTEGER
);

-- 真正清洁完成的确定记录；没有记录就不许声称已清洁
CREATE TABLE IF NOT EXISTS cleaning_records (
    space_id TEXT NOT NULL REFERENCES spaces(id),
    slot INTEGER NOT NULL,
    at TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (space_id, slot)
);

CREATE TABLE IF NOT EXISTS leases (
    id TEXT PRIMARY KEY,
    student_id TEXT NOT NULL REFERENCES students(id),
    old_device_id TEXT NOT NULL,
    old_space_id TEXT NOT NULL REFERENCES spaces(id),
    revision_no INTEGER,            -- 生效修订序号；无真实修订则为 NULL
    state TEXT NOT NULL DEFAULT 'active'  -- active/closed
);

CREATE TABLE IF NOT EXISTS reservations (
    id TEXT PRIMARY KEY,
    lease_id TEXT NOT NULL REFERENCES leases(id),
    student_id TEXT NOT NULL REFERENCES students(id),
    new_device_id TEXT NOT NULL,
    slot INTEGER NOT NULL,
    route TEXT NOT NULL,            -- spare / reuse
    can_reschedule INTEGER NOT NULL,
    material_complete INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', -- pending/won/lost/rescheduled/done
    decided_slot INTEGER
);

-- 登记台冻结的交割依据：只含归属事实，绝不含旧私有内容
CREATE TABLE IF NOT EXISTS handovers (
    id TEXT PRIMARY KEY,
    lease_id TEXT NOT NULL REFERENCES leases(id),
    student_id TEXT NOT NULL REFERENCES students(id),
    old_device_id TEXT NOT NULL,
    new_device_id TEXT NOT NULL,
    route TEXT NOT NULL,            -- spare / reuse
    source_space_id TEXT NOT NULL,
    target_space_id TEXT,
    basis_hash TEXT NOT NULL,
    basis_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', -- pending/activated
    created_slot INTEGER NOT NULL,
    activated_slot INTEGER,
    exit_slot INTEGER,              -- 旧会话实际结束档
    UNIQUE (lease_id)
);

-- 设备对空间的使用权（断开即关闭，旧设备当场打不开）
CREATE TABLE IF NOT EXISTS device_access (
    device_id TEXT NOT NULL,
    space_id TEXT NOT NULL REFERENCES spaces(id),
    state TEXT NOT NULL,            -- open/closed
    opened_slot INTEGER NOT NULL,
    closed_slot INTEGER,
    handover_id TEXT,
    PRIMARY KEY (device_id, space_id)
);

-- 旧设备留在旧空间的草稿/文件仅用于证明“不会被复制”
CREATE TABLE IF NOT EXISTS space_files (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL REFERENCES spaces(id),
    device_id TEXT NOT NULL,
    name TEXT NOT NULL,
    secret_payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS room_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    slot INTEGER,
    student_id TEXT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    error_code TEXT,
    detail_json TEXT
);
"""


@dataclass(frozen=True)
class RecoveryFact:
    """恢复柜对一台新设备/一张单子的只读履历结论。"""

    order_id: str
    new_device_id: str
    state: str                       # issued / collected / active / paused
    accepted: bool
    accepted_at: str | None
    collected_at: str | None
    paused_at: str | None
    effective_revision_no: int | None

    @property
    def claim_only_slot(self) -> int | None:
        """只领单未签收发生在哪一档（按恢复库时间戳折算）。"""
        if self.collected_at is None:
            return None
        return slot_of(self.collected_at)

    @property
    def paused_slot(self) -> int | None:
        if self.paused_at is None:
            return None
        return slot_of(self.paused_at)


def slot_of(iso_ts: str) -> int:
    """Map a recovery-desk ISO timestamp onto the exercise's slot index."""
    # 2026-11-26T20:xx 是本档（1），其后的 2026-11-27 上午是下一档（2）。
    if iso_ts.startswith("2026-11-26"):
        return 1
    return 2


class WorkspaceDesk:
    def __init__(
        self,
        ws_db_path: str | Path = DEFAULT_WS_DB,
        recovery_db_path: str | Path = DEFAULT_RECOVERY_DB,
    ):
        self.path = Path(ws_db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.recovery_path = Path(recovery_db_path)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._recovery: sqlite3.Connection | None = None

    def close(self) -> None:
        self.conn.close()
        if self._recovery is not None:
            self._recovery.close()

    def __enter__(self) -> "WorkspaceDesk":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def init_schema(self) -> "WorkspaceDesk":
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1')"
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO room_config(key, value) VALUES ('max_concurrent', '2')"
        )
        self.conn.commit()
        return self

    def reset(self) -> "WorkspaceDesk":
        self.close()
        if self.path.exists():
            self.path.unlink()
        for suffix in ("-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                p.unlink()
        d = WorkspaceDesk(self.path, self.recovery_path)
        return d.init_schema()

    # ---------- 恢复柜（只读） ----------

    @property
    def recovery(self) -> sqlite3.Connection:
        if self._recovery is None:
            if not self.recovery_path.exists():
                raise WorkspaceError(
                    f"RECOVERY_CABINET_MISSING: 恢复柜数据库 {self.recovery_path} 不存在"
                )
            conn = sqlite3.connect(str(self.recovery_path))
            conn.row_factory = sqlite3.Row
            self._recovery = conn
        return self._recovery

    def recovery_fact(self, new_device_id: str) -> RecoveryFact:
        """查恢复柜：是否实际签收、是否确有生效修订、领单/暂停时点。"""
        r = self.recovery
        order = r.execute(
            "SELECT * FROM orders WHERE new_device_id=? ORDER BY issued_at DESC LIMIT 1",
            (new_device_id,),
        ).fetchone()
        if order is None:
            raise WorkspaceError(
                f"RECOVERY_ORDER_NOT_FOUND: 恢复柜查不到新设备 {new_device_id} 的接管单"
            )
        rev = r.execute(
            """SELECT sr.seq FROM setting_revisions sr
               WHERE sr.order_id=? AND sr.device_id=?
               ORDER BY sr.seq DESC LIMIT 1""",
            (order["id"], new_device_id),
        ).fetchone()
        pause = r.execute(
            """SELECT at FROM audit_events
               WHERE account_id=? AND error_code='EVIDENCE_REVOKED'
               ORDER BY seq DESC LIMIT 1""",
            (order["account_id"],),
        ).fetchone()
        # 没有 EVIDENCE_REVOKED 审计时，NOT_INDEPENDENT/EVIDENCE_EXPIRED 也会暂停。
        if pause is None:
            pause = r.execute(
                """SELECT at FROM audit_events
                   WHERE account_id=? AND action='order.validate' AND result='rejected'
                   ORDER BY seq DESC LIMIT 1""",
                (order["account_id"],),
            ).fetchone()
        return RecoveryFact(
            order_id=order["id"],
            new_device_id=new_device_id,
            state=order["state"],
            accepted=order["state"] == "active",
            accepted_at=order["accepted_at"],
            collected_at=order["collected_at"],
            paused_at=pause["at"] if pause else None,
            effective_revision_no=rev["seq"] if rev else None,
        )

    # ---------- 审计与基础登记 ----------

    def audit(
        self,
        actor: str,
        action: str,
        result: str = "ok",
        *,
        slot: int | None = None,
        student_id: str | None = None,
        error_code: str | None = None,
        detail: dict[str, Any] | None = None,
        at: str | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO audit_events(at, slot, student_id, actor, action,
                                        result, error_code, detail_json)
               VALUES (?,?,?,?,?,?,?,?)""",
            (now_iso(at), slot, student_id, actor, action, result, error_code,
             jdumps(detail or {})),
        )
        self.conn.commit()

    def _get(self, table: str, row_id: str) -> sqlite3.Row:
        key = "device_id" if table == "device_loans" else "id"
        row = self.conn.execute(
            f"SELECT * FROM {table} WHERE {key}=?", (row_id,)
        ).fetchone()
        if row is None:
            raise WorkspaceError(f"{table} 中不存在 {row_id}")
        return row

    def set_max_concurrent(self, n: int) -> None:
        self.conn.execute(
            "UPDATE room_config SET value=? WHERE key='max_concurrent'", (str(n),)
        )
        self.conn.commit()

    def set_contention_spare(self, space_id: str) -> None:
        self._get("spaces", space_id)
        self.conn.execute(
            "INSERT OR REPLACE INTO room_config(key, value) VALUES ('contention_spare', ?)",
            (space_id,),
        )
        self.conn.commit()

    def add_student(self, student_id: str, display_name: str,
                    *, permit_valid: bool = True) -> None:
        self.conn.execute(
            "INSERT INTO students(id, display_name, permit_valid) VALUES (?,?,?)",
            (student_id, display_name, 1 if permit_valid else 0),
        )
        self.conn.commit()

    def grant_shift_permit(self, student_id: str, slot: int) -> None:
        self._get("students", student_id)
        self.conn.execute(
            "INSERT OR IGNORE INTO shift_permits(student_id, slot) VALUES (?,?)",
            (student_id, slot),
        )
        self.conn.commit()

    def _assert_permit(self, student_id: str, slot: int) -> None:
        s = self._get("students", student_id)
        if not s["permit_valid"]:
            raise WorkspaceError(
                f"PERMIT_REVOKED: 学员 {student_id} 的使用许可已失效"
            )
        row = self.conn.execute(
            "SELECT 1 FROM shift_permits WHERE student_id=? AND slot=?",
            (student_id, slot),
        ).fetchone()
        if row is None:
            raise WorkspaceError(
                f"NO_SHIFT_PERMIT: 学员 {student_id} 在第 {slot} 档没有当班使用许可"
            )

    def record_loan(self, device_id: str, student_id: str, role: str,
                    checkout_slot: int) -> None:
        self._get("students", student_id)
        self.conn.execute(
            """INSERT INTO device_loans(device_id, student_id, role, checked_out_slot)
               VALUES (?,?,?,?)""",
            (device_id, student_id, role, checkout_slot),
        )
        self.conn.commit()

    def is_returned(self, device_id: str) -> bool:
        row = self.conn.execute(
            "SELECT returned_slot FROM device_loans WHERE device_id=?",
            (device_id,),
        ).fetchone()
        return row is not None and row["returned_slot"] is not None

    def return_device(self, device_id: str, slot: int, *, at: str | None = None) -> None:
        """设备实际归还。工位室据此才允许进入待清洁/清洁流程。"""
        loan = self._get("device_loans", device_id)
        if loan["returned_slot"] is not None:
            return
        self.conn.execute(
            "UPDATE device_loans SET returned_slot=?, returned_at=? WHERE device_id=?",
            (slot, now_iso(at), device_id),
        )
        self.conn.commit()
        self.audit("workstation", "device.return", slot=slot,
                   student_id=loan["student_id"],
                   detail={"device_id": device_id}, at=at)

    def add_space(self, space_id: str, kind: str, state: str, slot: int) -> None:
        if state not in ("clean", "in_use", "pending_clean"):
            raise WorkspaceError(f"BAD_SPACE_STATE: {state}")
        if kind not in ("assigned", "spare"):
            raise WorkspaceError(f"BAD_SPACE_KIND: {kind}")
        self.conn.execute(
            """INSERT INTO spaces(id, kind, state, opened_slot) VALUES (?,?,?,?)""",
            (space_id, kind, state, slot if state == "in_use" else None),
        )
        self.conn.commit()

    def bind_space(self, space_id: str, device_id: str, lease_id: str | None,
                   slot: int) -> None:
        self._get("spaces", space_id)
        self.conn.execute(
            "UPDATE spaces SET bound_device_id=?, lease_id=?, state='in_use', opened_slot=? "
            "WHERE id=?",
            (device_id, lease_id, slot, space_id),
        )
        self.conn.execute(
            """INSERT INTO device_access(device_id, space_id, state, opened_slot)
               VALUES (?,?,'open',?)
               ON CONFLICT(device_id, space_id) DO UPDATE SET
                 state='open', closed_slot=NULL""",
            (device_id, space_id, slot),
        )
        self.conn.commit()

    def add_file(self, file_id: str, space_id: str, device_id: str,
                 name: str, secret_payload: str) -> None:
        self._get("spaces", space_id)
        self.conn.execute(
            """INSERT INTO space_files(id, space_id, device_id, name, secret_payload)
               VALUES (?,?,?,?,?)""",
            (file_id, space_id, device_id, name, secret_payload),
        )
        self.conn.commit()

    def add_lease(self, lease_id: str, student_id: str, old_device_id: str,
                  old_space_id: str, *, revision_no: int | None = None) -> None:
        self._get("students", student_id)
        self._get("spaces", old_space_id)
        self.conn.execute(
            """INSERT INTO leases(id, student_id, old_device_id, old_space_id,
                                  revision_no, state)
               VALUES (?,?,?,?,?, 'active')""",
            (lease_id, student_id, old_device_id, old_space_id, revision_no),
        )
        self.conn.execute(
            "UPDATE spaces SET bound_device_id=?, lease_id=? WHERE id=?",
            (old_device_id, lease_id, old_space_id),
        )
        self.conn.execute(
            """INSERT INTO device_access(device_id, space_id, state, opened_slot)
               VALUES (?,?,'open', 1)
               ON CONFLICT(device_id, space_id) DO UPDATE SET
                 state='open', closed_slot=NULL""",
            (old_device_id, old_space_id),
        )
        self.conn.commit()

    # ---------- 工位室：容量、清洁、使用权 ----------

    def _max_concurrent(self) -> int:
        return int(self.conn.execute(
            "SELECT value FROM room_config WHERE key='max_concurrent'"
        ).fetchone()["value"])

    def occupied_count(self) -> int:
        """同时可开的独立空间数口径：在用 + 待清洁都占容量；干净备用不占。"""
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM spaces WHERE state IN ('in_use','pending_clean')"
        ).fetchone()
        return row["c"]

    def clean_spare_ids(self) -> list[str]:
        return [r["id"] for r in self.conn.execute(
            "SELECT id FROM spaces WHERE kind='spare' AND state='clean' ORDER BY id"
        )]

    def clean_space(self, space_id: str, slot: int, *, at: str | None = None) -> None:
        """写确定清洁记录。旧设备未归还或空间不在待清洁状态都不许清洁。"""
        space = self._get("spaces", space_id)
        if space["state"] != "pending_clean":
            raise WorkspaceError(
                f"NOT_PENDING_CLEAN: 空间 {space_id} 状态为 {space['state']}，不能登记清洁"
            )
        if space["bound_device_id"] and not self.is_returned(space["bound_device_id"]):
            self.audit("workstation", "space.clean", "rejected", slot=slot,
                       error_code="DEVICE_NOT_RETURNED",
                       detail={"space_id": space_id,
                               "device_id": space["bound_device_id"]}, at=at)
            raise WorkspaceError(
                "DEVICE_NOT_RETURNED: 旧设备尚未归还，不能假报空间已清洁"
            )
        ts = now_iso(at)
        self.conn.execute(
            "INSERT OR IGNORE INTO cleaning_records(space_id, slot, at, note) "
            "VALUES (?,?,?,?)",
            (space_id, slot, ts, "工位室清洁完成"),
        )
        self.conn.execute(
            "UPDATE spaces SET state='clean', cleaned_slot=?, bound_device_id=NULL, "
            "lease_id=NULL WHERE id=?",
            (slot, space_id),
        )
        self.conn.commit()
        self.audit("workstation", "space.clean", slot=slot, detail={"space_id": space_id},
                   at=ts)

    def mark_pending_clean(self, space_id: str, slot: int,
                           *, at: str | None = None) -> None:
        """设备归还后的物理入柜步骤：在用空间转待清洁（仍未清洁）。"""
        space = self._get("spaces", space_id)
        if space["state"] != "in_use":
            raise WorkspaceError(
                f"SPACE_NOT_IN_USE: 空间 {space_id} 当前为 {space['state']}"
            )
        if space["bound_device_id"] and not self.is_returned(space["bound_device_id"]):
            raise WorkspaceError(
                "DEVICE_NOT_RETURNED: 旧设备尚未归还，空间不能转入待清洁"
            )
        self.conn.execute(
            "UPDATE spaces SET state='pending_clean' WHERE id=?", (space_id,)
        )
        self.conn.commit()
        self.audit("workstation", "space.collected_dirty", slot=slot,
                   detail={"space_id": space_id}, at=at)

    def set_pending_clean_admin(self, space_id: str, slot: int) -> None:
        """行政口径只改工位室状态（干净 -> 待清洁），不产生清洁记录、不开通任何东西。"""
        space = self._get("spaces", space_id)
        if space["state"] != "clean":
            raise WorkspaceError(
                f"SPACE_NOT_CLEAN: 空间 {space_id} 当前为 {space['state']}"
            )
        self.conn.execute(
            "UPDATE spaces SET state='pending_clean' WHERE id=?", (space_id,)
        )
        self.conn.commit()
        self.audit("workstation", "space.mark_pending_clean", slot=slot,
                   detail={"space_id": space_id})

    def close_access(self, device_id: str, slot: int, *,
                     handover_id: str | None = None) -> None:
        """凭依据实际关闭旧设备使用权；幂等。"""
        rows = self.conn.execute(
            "SELECT * FROM device_access WHERE device_id=? AND state='open'",
            (device_id,),
        ).fetchall()
        for r in rows:
            self.conn.execute(
                "UPDATE device_access SET state='closed', closed_slot=?, handover_id=? "
                "WHERE device_id=? AND space_id=?",
                (slot, handover_id, device_id, r["space_id"]),
            )
        self.conn.commit()
        if rows:
            self.audit("workstation", "access.close", slot=slot,
                       detail={"device_id": device_id, "spaces": [r["space_id"] for r in rows],
                               "handover_id": handover_id})

    def can_open(self, device_id: str, space_id: str) -> bool:
        """从独立设备查询：实际能否打开该空间。"""
        acc = self.conn.execute(
            "SELECT state FROM device_access WHERE device_id=? AND space_id=?",
            (device_id, space_id),
        ).fetchone()
        if acc is None or acc["state"] != "open":
            return False
        space = self._get("spaces", space_id)
        return space["state"] == "in_use" and space["bound_device_id"] == device_id

    # ---------- 登记台：预约与交割依据 ----------

    def add_reservation(self, reservation_id: str, lease_id: str,
                        new_device_id: str, slot: int, route: str,
                        *, can_reschedule: bool, material_complete: bool) -> None:
        lease = self._get("leases", lease_id)
        if route not in ("spare", "reuse"):
            raise WorkspaceError(f"BAD_ROUTE: {route}")
        self.conn.execute(
            """INSERT INTO reservations(id, lease_id, student_id, new_device_id, slot,
                                        route, can_reschedule, material_complete, state)
               VALUES (?,?,?,?,?,?,?,?,'pending')""",
            (reservation_id, lease_id, lease["student_id"], new_device_id, slot,
             route, 1 if can_reschedule else 0, 1 if material_complete else 0),
        )
        self.conn.commit()

    def _assert_handover_eligibility(self, lease_id: str, new_device_id: str,
                                     slot: int) -> RecoveryFact:
        lease = self._get("leases", lease_id)
        if lease["state"] != "active":
            raise WorkspaceError(f"LEASE_CLOSED: 租约 {lease_id} 已结束")
        fact = self.recovery_fact(new_device_id)
        if fact.state == "paused":
            raise WorkspaceError(
                f"LEASE_PAUSED: 恢复柜履历显示单子在第 {fact.paused_slot} 档已暂停"
            )
        if not fact.accepted:
            raise WorkspaceError(
                "ORDER_NOT_SIGNED: 新设备只领单未签收（或单子未生效），不能颁交割依据"
            )
        if fact.effective_revision_no is None:
            raise WorkspaceError(
                "NO_EFFECTIVE_REVISION: 恢复柜没有确属生效的修订，不能办交割"
            )
        self._assert_permit(lease["student_id"], slot)
        return fact

    @staticmethod
    def _handover_id(lease_id: str) -> str:
        return "ho-" + hashlib.sha256(lease_id.encode()).hexdigest()[:12]

    def _basis(self, lease: sqlite3.Row, fact: RecoveryFact, route: str,
               source_space_id: str, target_space_id: str | None,
               slot: int) -> tuple[str, str]:
        # 只固化归属/履历事实；刻意不含任何 space_files 或草稿字段。
        payload = {
            "lease_id": lease["id"],
            "student_id": lease["student_id"],
            "old_device_id": lease["old_device_id"],
            "new_device_id": fact.new_device_id,
            "recovery_order_id": fact.order_id,
            "recovery_order_state": fact.state,
            "effective_revision_no": fact.effective_revision_no,
            "accepted_at": fact.accepted_at,
            "route": route,
            "source_space_id": source_space_id,
            "target_space_id": target_space_id,
            "issued_slot": slot,
            "content_carried": False,
        }
        body = jdumps(payload)
        return hashlib.sha256(body.encode()).hexdigest(), body

    def issue_handover(self, lease_id: str, new_device_id: str, route: str,
                       slot: int, *, target_space_id: str | None = None,
                       at: str | None = None) -> sqlite3.Row:
        """登记台依据恢复柜履历 + 实际领还记录，冻结一份不含旧私有内容的依据。"""
        lease = self._get("leases", lease_id)
        existing = self.conn.execute(
            "SELECT * FROM handovers WHERE lease_id=?", (lease_id,)
        ).fetchone()
        if existing is not None:
            if existing["new_device_id"] != new_device_id:
                raise WorkspaceError(
                    "HANDOVER_DEVICE_MISMATCH: 同一租约的交割依据已绑定另一台设备，"
                    "换新设备编号复核不得再占空间"
                )
            return existing

        fact = self._assert_handover_eligibility(lease_id, new_device_id, slot)

        if route == "spare":
            if target_space_id is None:
                raise WorkspaceError("TARGET_REQUIRED: 备用空间路线必须指定干净备用空间")
            sp = self._get("spaces", target_space_id)
            if sp["kind"] != "spare" or sp["state"] != "clean":
                raise WorkspaceError(
                    f"SPARE_NOT_CLEAN: {target_space_id} 不是当前干净的备用空间"
                )
            source_space_id = lease["old_space_id"]
        else:
            # 复用路线：同一独立资源。归还/清洁在启用时强校验，
            # 依据可以先颁出（本档颁依据、下一档归还清洁后启用）。
            source_space_id = lease["old_space_id"]
            old_space = self._get("spaces", source_space_id)
            target_space_id = source_space_id

        basis_hash, basis_json = self._basis(
            lease, fact, route, source_space_id, target_space_id, slot
        )
        hid = self._handover_id(lease_id)
        self.conn.execute(
            """INSERT INTO handovers(id, lease_id, student_id, old_device_id,
                                     new_device_id, route, source_space_id,
                                     target_space_id, basis_hash, basis_json,
                                     state, created_slot)
               VALUES (?,?,?,?,?,?,?,?,?,?, 'pending', ?)""",
            (hid, lease_id, lease["student_id"], lease["old_device_id"],
             new_device_id, route, source_space_id, target_space_id,
             basis_hash, basis_json, slot),
        )
        self.conn.commit()
        self.audit("registry", "handover.issue", slot=slot,
                   student_id=lease["student_id"],
                   detail={"handover_id": hid, "route": route,
                           "target_space_id": target_space_id}, at=at)
        return self._get("handovers", hid)

    def decide_clean_spare(self, slot: int) -> dict[str, str]:
        """本档干净备用空间只有一间时的竞赛裁决。

        材料齐且已合法签收者可争；最后一个在场档（不能改约）优先，
        其余按预约先后来。赢家立即冻结备用空间交割依据，输家按其接受度改约。
        """
        candidates = [
            r for r in self.conn.execute(
                "SELECT * FROM reservations WHERE slot=? AND state='pending' "
                "AND material_complete=1 AND route='spare' ORDER BY id",
                (slot,),
            )
        ]
        eligible: list[sqlite3.Row] = []
        for res in candidates:
            fact = self.recovery_fact(res["new_device_id"])
            if fact.accepted and fact.effective_revision_no is not None:
                eligible.append((res, fact))
        if not eligible:
            raise WorkspaceError("NO_ELIGIBLE_RESERVATION: 本档没有可裁决的合格备用预约")
        spares = self.clean_spare_ids()
        if not spares:
            raise WorkspaceError("NO_CLEAN_SPARE: 当前没有干净备用空间")
        # 不能改约者优先（最后一个在场档），其次预约 ID（先后顺序的稳定代理）。
        eligible.sort(key=lambda pair: (pair[0]["can_reschedule"], pair[0]["id"]))
        winner_res, winner_fact = eligible[0]
        # 竞赛日由登记台预先指定本档争夺的那间干净备用空间。
        configured = self.conn.execute(
            "SELECT value FROM room_config WHERE key='contention_spare'"
        ).fetchone()
        spare = configured["value"] if configured else spares[0]
        if spare not in spares:
            raise WorkspaceError(
                f"SPARE_NOT_CLEAN: 指定竞赛空间 {spare} 当前不是干净备用空间"
            )
        winner = self.issue_handover(
            winner_res["lease_id"], winner_res["new_device_id"], "spare",
            slot, target_space_id=spare,
        )
        self.conn.execute(
            "UPDATE reservations SET state='won', decided_slot=? WHERE id=?",
            (slot, winner_res["id"]),
        )
        losers: list[str] = []
        for res, _fact in eligible[1:]:
            if res["can_reschedule"]:
                self.conn.execute(
                    "UPDATE reservations SET state='rescheduled', decided_slot=? WHERE id=?",
                    (slot, res["id"]),
                )
                losers.append(res["id"])
            else:
                self.conn.execute(
                    "UPDATE reservations SET state='lost', decided_slot=? WHERE id=?",
                    (slot, res["id"]),
                )
                losers.append(res["id"])
        self.conn.commit()
        return {
            "winner_reservation": winner_res["id"],
            "winner_handover": winner["id"],
            "spare_space": spare,
            "losers": ",".join(losers),
        }

    # ---------- 工位室凭依据执行 ----------

    def activate_handover(self, handover_id: str, slot: int,
                          *, at: str | None = None) -> sqlite3.Row:
        h = self._get("handovers", handover_id)
        if h["state"] == "activated":
            return h  # 重试同一交割是幂等的，不会多占空间
        lease = self._get("leases", h["lease_id"])
        fact = self.recovery_fact(h["new_device_id"])
        if not fact.accepted or fact.effective_revision_no is None:
            raise WorkspaceError(
                "BASIS_NO_LONGER_VALID: 恢复柜履历不再支持该交割依据"
            )
        self._assert_permit(lease["student_id"], slot)

        target = h["target_space_id"]
        target_space = self._get("spaces", target)
        if h["route"] == "spare":
            if target_space["state"] != "clean" or target_space["kind"] != "spare":
                raise WorkspaceError(
                    f"SPARE_NOT_CLEAN: {target} 不是干净备用空间，不能启用"
                )
            if self.occupied_count() >= self._max_concurrent():
                raise WorkspaceError(
                    "ROOM_AT_CAPACITY: 同时可开独立空间数已满，不能再启用"
                )
        else:
            if not self.is_returned(h["old_device_id"]):
                raise WorkspaceError(
                    "DEVICE_NOT_RETURNED: 旧设备未归还，不能复用其空间"
                )
            if target_space["state"] != "clean":
                raise WorkspaceError(
                    f"OLD_SPACE_NOT_CLEAN: 复用空间缺少确定清洁记录（{target_space['state']}）"
                )

        # 先实际关闭旧设备使用权，再给新设备启用干净空间。
        self.close_access(h["old_device_id"], slot, handover_id=handover_id)
        self.conn.execute(
            "UPDATE spaces SET state='in_use', bound_device_id=?, lease_id=?, "
            "opened_slot=? WHERE id=?",
            (h["new_device_id"], h["lease_id"], slot, target),
        )
        self.conn.execute(
            """INSERT INTO device_access(device_id, space_id, state, opened_slot, handover_id)
               VALUES (?,?,'open',?,?)
               ON CONFLICT(device_id, space_id) DO UPDATE SET
                 state='open', closed_slot=NULL, handover_id=excluded.handover_id""",
            (h["new_device_id"], target, slot, handover_id),
        )
        # 旧空间若仍是在用（备用路线），转为待清洁；复用路线下目标即旧空间，
        # 它已经过确定清洁并在上面重新启用，必须保持 in_use。
        if h["route"] == "spare":
            old_space = self._get("spaces", h["source_space_id"])
            if old_space["state"] == "in_use":
                self.conn.execute(
                    "UPDATE spaces SET state='pending_clean' WHERE id=?",
                    (h["source_space_id"],),
                )
        self.conn.execute(
            "UPDATE handovers SET state='activated', activated_slot=?, exit_slot=? WHERE id=?",
            (slot, slot, handover_id),
        )
        self.conn.execute(
            "UPDATE leases SET state='closed' WHERE id=?", (h["lease_id"],)
        )
        self.conn.commit()
        self.audit("workstation", "handover.activate", slot=slot,
                   student_id=h["student_id"],
                   detail={"handover_id": handover_id, "route": h["route"],
                           "target_space_id": target,
                           "content_copied": False}, at=at)
        return self._get("handovers", handover_id)

    def carry_drafts(self, handover_id: str) -> None:
        """交割不迁移原设备文件：任何复制尝试都被拒绝。"""
        h = self._get("handovers", handover_id)
        files = self.conn.execute(
            "SELECT id FROM space_files WHERE space_id=?", (h["source_space_id"],)
        ).fetchall()
        self.audit("workstation", "draft.copy", "rejected",
                   error_code="CONTENT_MIGRATION_FORBIDDEN",
                   detail={"handover_id": handover_id,
                           "blocked_files": [f["id"] for f in files]})
        raise WorkspaceError(
            "CONTENT_MIGRATION_FORBIDDEN: 交割只换空间归属，"
            "不得把旧设备留下的草稿/文件复制到新空间"
        )

    # ---------- 查询 ----------

    def lease_view(self, lease_id: str) -> dict[str, Any]:
        lease = self._get("leases", lease_id)
        h = self.conn.execute(
            "SELECT * FROM handovers WHERE lease_id=?", (lease_id,)
        ).fetchone()
        pending = self.conn.execute(
            "SELECT id, state, slot, route FROM reservations WHERE lease_id=? "
            "AND state='pending' ORDER BY slot, id",
            (lease_id,),
        ).fetchall()
        out: dict[str, Any] = {
            "lease_id": lease_id,
            "state": lease["state"],
            "old_device_id": lease["old_device_id"],
            "old_space_id": lease["old_space_id"],
            "pending_orders": [r["id"] for r in pending],
        }
        if h is not None:
            out.update({
                "handover_id": h["id"],
                "handover_state": h["state"],
                "route": h["route"],
                "target_space_id": h["target_space_id"],
                "exit_slot": h["exit_slot"],
                "activated_slot": h["activated_slot"],
            })
        return out

    def pending_handover_orders(self) -> list[str]:
        """凭租约查哪张单子仍待：已颁依据但尚未启用。"""
        return [r["id"] for r in self.conn.execute(
            "SELECT id FROM handovers WHERE state='pending' ORDER BY created_slot, id"
        )]

    def space_row(self, space_id: str) -> sqlite3.Row:
        return self._get("spaces", space_id)

    def verify(self) -> list[str]:
        problems: list[str] = []
        # 待清洁空间声称干净却没有清洁记录。
        for r in self.conn.execute("SELECT * FROM spaces WHERE state='clean'"):
            rec = self.conn.execute(
                "SELECT 1 FROM cleaning_records WHERE space_id=?", (r["id"],)
            ).fetchone()
            # 预置的干净备用空间从登记起即干净，无需清洁记录；复用空间必须有。
            if rec is None and r["kind"] != "spare" and r["cleaned_slot"] is not None:
                problems.append(f"space {r['id']} clean without cleaning record")
        # 在用空间必须有一条 open 使用权。
        for r in self.conn.execute("SELECT * FROM spaces WHERE state='in_use'"):
            acc = self.conn.execute(
                "SELECT 1 FROM device_access WHERE space_id=? AND state='open'",
                (r["id"],),
            ).fetchone()
            if acc is None:
                problems.append(f"space {r['id']} in_use without open access")
        # 容量账。
        if self.occupied_count() > self._max_concurrent():
            problems.append(
                f"occupied {self.occupied_count()} exceeds max {self._max_concurrent()}"
            )
        return problems


# ---------- CLI ----------

def _build_parser() -> "argparse.ArgumentParser":
    import argparse

    p = argparse.ArgumentParser(prog="workspace",
                                description="Practice-lease transfer desk")
    sub = p.add_subparsers(dest="cmd", required=True)
    p.add_argument("--db", default=str(DEFAULT_WS_DB))
    p.add_argument("--recovery-db", default=str(DEFAULT_RECOVERY_DB))

    sp = sub.add_parser("demo", help="reset both databases and run tabletop scenarios")
    sp.set_defaults(func=_cmd_demo)

    sp = sub.add_parser("verify", help="check capacity, access and cleaning-record consistency")
    sp.set_defaults(func=_cmd_verify)

    sp = sub.add_parser("spares", help="list currently clean spare spaces")
    sp.set_defaults(func=_cmd_spares)

    sp = sub.add_parser("can-open", help="query from a device whether a space opens")
    sp.add_argument("device_id")
    sp.add_argument("space_id")
    sp.set_defaults(func=_cmd_can_open)

    sp = sub.add_parser("lease", help="lease view: pending orders, exit/activation slots")
    sp.add_argument("lease_id")
    sp.set_defaults(func=_cmd_lease)

    sp = sub.add_parser("pending", help="list handover bases issued but not activated")
    sp.set_defaults(func=_cmd_pending)
    return p


def _cmd_demo(args: Any) -> int:
    import workspace_scenarios
    return workspace_scenarios.run_demo(args.db, args.recovery_db)


def _cmd_verify(args: Any) -> int:
    with WorkspaceDesk(args.db, args.recovery_db).init_schema() as ws:
        problems = ws.verify()
        if problems:
            for p in problems:
                print("PROBLEM", p)
            return 1
        print("OK  capacity, open-access and cleaning-record checks pass")
    return 0


def _cmd_spares(args: Any) -> int:
    with WorkspaceDesk(args.db, args.recovery_db) as ws:
        print(jdumps(ws.clean_spare_ids()))
    return 0


def _cmd_can_open(args: Any) -> int:
    with WorkspaceDesk(args.db, args.recovery_db) as ws:
        print("true" if ws.can_open(args.device_id, args.space_id) else "false")
    return 0


def _cmd_lease(args: Any) -> int:
    with WorkspaceDesk(args.db, args.recovery_db) as ws:
        print(jdumps(ws.lease_view(args.lease_id)))
    return 0


def _cmd_pending(args: Any) -> int:
    with WorkspaceDesk(args.db, args.recovery_db) as ws:
        print(jdumps(ws.pending_handover_orders()))
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (WorkspaceError, DeskError) as exc:
        print(f"ERROR  {exc}", file=__import__("sys").stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"DATABASE ERROR: {exc}", file=__import__("sys").stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
