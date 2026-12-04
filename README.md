# 本地账号恢复柜台

结论先说：**会。两份看起来不同的确认，可能通过“补发时依赖的旧凭据”或“同步关系”追到同一把旧钥匙/同一个同步根。** 本柜台不按确认数量判断，而按来源血缘的闭包判断：两份确认的根集合/血缘闭包只要相交，就不算两个独立来源。

纯 Python 标准库 + SQLite。所有申请、接管单、来源关系、拒绝记录和设置修订都在本地数据库里；进程重启后仍可复查。

## 30 秒运行

```bash
./desk demo                 # 重建 data/desk.db 并跑完所有桌面演练
./desk verify               # 检查接管单证据数、销毁记录、设置修订一致性
./desk status               # 查看虚构账号、接管单、旧机草稿
./desk history --all-branches
./desk replays
python3 -m unittest discover -s tests -v
```

演示结束后：

- `data/desk.db`：主柜台，保存 5 个虚构账号和主时间线真实提交的设置。
- `data/snapshots/dana-base.db`：Dana 同一笔已办成接管的分叉快照。
- `data/replay/dana-paper-loss.db`：重放“纸册先报失”的分支。
- `data/replay/dana-witness-correction.db`：重放“见证记录先更正”的分支。

这些都是普通 SQLite 文件，重启后可用 `./desk ...` 或 `sqlite3` 复查。

## 判定规则

1. 登记设备、纸质恢复册、见证席、设备钥匙等来源。
2. 补发凭据时用 `credential_dependencies` 明确记录它依赖哪些旧凭据。
3. 来源血缘包括：
   - 显式同步/依赖边；
   - 凭据补发依赖边传递到的旧凭据来源；
   - 相同的 `root_id` 同步根。
4. 两份确认只有同时满足以下条件，程序才会开接管单：
   - 确认材料仍保留；
   - 来源状态为 `valid` 且未过 `valid_until`；
   - 两个血缘闭包不相交、根不同。
5. 接管单的 `order_evidence` **恰好两行**，只固化本次选中的两份证据、根、血缘和指纹。
6. 同一轮未选中的第三份确认会被销毁陈述和签名（`retained=0`，`statement/signature/signer/device_id=NULL`），只保留用于接收撤销通知的来源 ID。它不能回填旧单。
7. 开单后，新机还要：
   - `order-claim`：领单；
   - `order-sign`：签收接管确认；
   - 然后才能 `setting-change`。
8. 旧设备上只开始、未确认的设置变更保持 `pending`；接管不会携带或落地该草稿。

## 虚构账号与对应演练

| 账号 | 场景 | 结果 |
|---|---|---|
| `acct-alice` | 纸册 + 见证席两条独立来源 | 接管成功，`auto_lock_minutes: 30 -> 5` |
| `acct-bob` | 先让纸册/见证席独立办成；再把见证来源改成纸册的同步副本 | 第一笔成功并留下真实修订；血缘变更后 `ord-bob-1` 被重新校验为 `paused`，第二笔申请报 `NO_INDEPENDENT_PAIR`，不生成 `ord-bob-2` |
| `acct-carol` | 接管单已开、新机已领单但未签收；旧机有未确认草稿 | 旧机搭车、旧机直接提交、旧机代签收、新机未签收改设置全部被拒；新机签收后才能改设置；旧草稿仍 `pending` |
| `acct-eric` | 平板和由它同步的手机各签一次；另有补发凭据追到旧主钥匙 | 两次签名存在，但共享同步根/旧钥匙血缘，不能凑成两份独立证明 |
| `acct-dana` | 三条合格证明与两种明早前后续 | 程序选“纸册 + 设备钥匙”；从同一已完成快照重放两种撤销 |

## 来源关系图

关键关系如下；完整输出保存在 `docs/source-graph.mmd`，也可用 `./desk graph --format mermaid` 重新生成。实线表示补发凭据对旧凭据的信任依赖，虚线表示同步副本；Bob 的边是演练中“把一条来源改成另一条同步副本”后产生的。

```mermaid
flowchart LR
  classDef paper fill:#fff4ce,stroke:#8a6d00;
  classDef witness fill:#e3f2fd,stroke:#1565c0;
  classDef key fill:#e8f5e9,stroke:#2e7d32;
  classDef oldkey fill:#ffebee,stroke:#c62828;
  classDef person fill:#f3e5f5,stroke:#6a1b9a;
  classDef source fill:#f5f5f5,stroke:#666;
  subgraph acct_dana["Dana Example (acct-dana)"]
    src_dana_key["可留到次晨的 K-17 设备钥匙"]
    class src_dana_key key;
    src_dana_oldkey["K-17 补发所依赖的旧钥匙根"]
    class src_dana_oldkey oldkey;
    src_dana_paper["随人出差的 D-7 纸册"]
    class src_dana_paper paper;
    src_dana_witness["晚间换班 W-3 见证席"]
    class src_dana_witness witness;
  end
  subgraph acct_eric["Eric Example (acct-eric)"]
    src_eric_tablet["平板本地钥匙"]
    class src_eric_tablet key;
    src_eric_phone["从平板同步出的手机钥匙"]
    class src_eric_phone key;
    src_eric_laptop["补发后的笔电钥匙"]
    class src_eric_laptop key;
    src_eric_oldkey["2025 旧主钥匙"]
    class src_eric_oldkey oldkey;
  end
  src_bob_witness -.->|同步副本| src_bob_paper
  src_eric_phone -.->|同步副本| src_eric_tablet
  src_dana_key -->|补发凭据依赖旧凭据| src_dana_oldkey
  src_eric_laptop -->|补发凭据依赖旧凭据| src_eric_oldkey
```

也可随时生成最新图：

```bash
./desk graph --format mermaid
./desk graph --account acct-dana --format ascii
```

## Dana：同一笔已办成接管的两种重放

初始三条合格来源：

- `src-dana-paper`：随人出差的纸册；
- `src-dana-witness`：晚间换班见证席；
- `src-dana-key`：可留到次晨 09:00 的设备钥匙；该钥匙凭据补发时依赖 `src-dana-oldkey`。

程序的选择策略是：

1. 过滤当前有效、未过期的确认；
2. 枚举血缘/根互不相交的两份组合；
3. 按风险分和稳定 ID 排序；
4. 本轮选择 **设备钥匙 + 纸册**（数据库中顺序为 `src-dana-key,src-dana-paper`），不选见证席；
5. 当前两份已足够，因此决定 **暂不额外当面换证**。

同一笔 `ord-dana` 已在 20:20 签收，并在 20:25 把设置从 `30` 改成 `10`。随后从同一个 `dana-base.db` 分叉出两个未来：

| 重放分支 | 撤销的来源 | 是否在冻结的两份证据中 | 原接管单/新机能否办事 | 截止前处理 |
|---|---|---:|---|---|
| `paper-loss` | 纸册 | 是 | **必须暂停**；再改 `10 -> 5` 被 `EVIDENCE_REVOKED` 拒绝，订单变 `paused` | 不能用已丢弃的 `cnf-dana-witness` 补签昨天的单；07:15 程序判断本人到场可立新单，07:20 建立新的当面信任根和 `ord-dana-remedy`，07:45 成功改成 `5` |
| `witness-correction` | 当班见证来源 | 否；它正是未选用且材料已销毁的第三来源 | **仍可办事**；纸册+钥匙仍有效且独立，01:15 成功改成 `5` | 不需要当面换证 |

两个分支都尝试把旧见证确认回填到 `ord-dana`，结果都是：

```text
THIRD_PROOF_DISCARDED: 第三份证明材料已丢弃，不能补签或回填昨天已冻结的接管单
```

注意：纸册报失分支里，见证来源在该替代未来中并没有被更正、仍然有效；但因为它的证明材料在开单时已按规则销毁，仍然不能拿来补签昨天的单。合法路径只能是本人重新到场、建立新来源/新申请/新接管单。

持久化的重放结论：

```bash
./desk replays
```

数据库本身也是普通 SQLite 文件；若机器上装有 `sqlite3`，也可直接查询 `replay_runs` 表。

## 重启后复查“哪次设置真的改过”

只有成功提交才会写 `setting_revisions` 并更新当前 `settings`。被拒绝的尝试只进 `audit_events`，不会产生修订。

```bash
./desk history --all-branches
```

主库当前真实修订：

```text
#1 acct-alice 30 -> 5  order=ord-alice-1
#2 acct-bob   30 -> 5  order=ord-bob-1
#3 acct-carol 30 -> 7  order=ord-carol
#4 acct-dana  30 -> 10 order=ord-dana
```

分支库中额外的真实修订：

```text
witness-correction: ord-dana         10 -> 5 at 2026-11-27T01:15
paper-loss:         ord-dana-remedy  10 -> 5 at 2026-11-27T07:45
```

纸册报失分支中对原 `ord-dana` 的 `10 -> 5` 请求没有修订；该订单状态为 `paused`。

## 手工命令流

可以在临时库中手工提交一笔申请：

```bash
DB=/tmp/recovery-counter.db

./desk init --db "$DB"
./desk account-add acct-t Taro --db "$DB"
./desk device-add dev-old acct-t old-phone --role old --db "$DB"
./desk device-add dev-new acct-t new-phone --role new --db "$DB"

./desk source-add src-p acct-t paper_booklet "P-1 paper booklet" --db "$DB"
./desk source-add src-w acct-t witness_desk "W-1 witness" --db "$DB"
./desk credential-add c-p acct-t src-p paper-code --db "$DB"
./desk credential-add c-w acct-t src-w witness-code --db "$DB"

./desk application-submit app-t acct-t --old dev-old --new dev-new \
  --deadline 2026-11-27T08:00:00 --db "$DB"
./desk confirm c1 acct-t src-p --app app-t --credential c-p --db "$DB"
./desk confirm c2 acct-t src-w --app app-t --credential c-w --db "$DB"

./desk order-issue app-t ord-t --db "$DB"
./desk order-claim ord-t dev-new --db "$DB"

# 尚未 order-sign，下面会报 ORDER_NOT_EFFECTIVE：
./desk setting-change acct-t dev-new 9 --order ord-t --db "$DB" || true

./desk order-sign ord-t dev-new --db "$DB"
./desk setting-change acct-t dev-new 9 --order ord-t --db "$DB"
./desk history --db "$DB"
```

补发依赖和同步副本：

```bash
./desk credential-reissue c-key-2 acct-dana src-dana-key night-key \
  --parent cred-dana-oldkey --db data/desk.db

./desk source-link-sync src-bob-witness src-bob-paper \
  --note "演练：改成同步副本"
```

撤销来源与程序换证判断：

```bash
./desk source-revoke src-dana-paper "paper booklet lost" \
  --at 2026-11-26T23:05:00

./desk remedy-decide ord-dana \
  --at 2026-11-27T07:15:00
```

## 代码地图

- `recovery_desk.py`：SQLite schema、血缘/独立性判断、申请/接管单/设置状态机、CLI。
- `scenarios.py`：五个虚构账号、Dana 双未来快照重放。
- `tests/test_desk.py`：独立性、同步副本、第三证明销毁、未签收/旧草稿、双分支重放和重启持久化测试。
- `docs/source-graph.mmd`：生成的 Mermaid 来源图。

---

# 练习空间租约迁移柜台（workspace）

回答标题里的问题：**能，但迁的只是“空间归属”，不是旧手机里的文件。** 旧设备没交回时，登记台可以先凭恢复柜履历冻结交割依据，工位室却必须等设备实际归还、空间有确定清洁记录后才能真正启用；任何路线都不会把旧设备留下的草稿复制到新空间。

纯 Python 标准库 + 第二个 SQLite 文件 `data/workspace.db`。恢复柜 `data/desk.db` 对本模块是**只读**的。

## 角色与术语对照

| 叙述中的说法 | 代码中的对象 |
|---|---|
| 恢复柜 | `WorkspaceDesk.recovery_fact()`：只读接管单/修订/审计履历 |
| 实际签收 | 恢复柜 `orders.state='active'`（已 `order-sign`） |
| 只领单未签收 | `orders.state='collected'`，给出 `claim_only_slot` |
| 暂停发生在哪一档 | 恢复柜 `EVIDENCE_REVOKED` 等审计时间戳折算的 `paused_slot` |
| 生效修订 | `setting_revisions` 中真实提交的序号 |
| 工作空间登记台 | `issue_handover()` / `decide_clean_spare()`：判转给哪台设备、结束哪些旧会话、冻结交割依据 |
| 工位室 | `WorkstationRoom` 职责内的清洁记录、容量、使用权：`clean_space()`、`close_access()`、`activate_handover()`、`can_open()` |
| 独立工作空间 | `spaces` 表一行；旧空间与备用空间用不同 `space_id` 表达物理隔离 |
| 干净备用空间 | `kind='spare' AND state='clean'`，干净备用不占容量 |
| 练习租约 | `leases`；交割单 `handovers`；预约 `reservations` |
| 交割依据 | `handovers.basis_json/basis_hash`，只含归属与履历事实，`content_carried=false` |
| 旧私有内容/草稿 | `space_files.secret_payload`，复制入口 `carry_drafts()` 永远被拒 |

时间分两档：第 1 档 = 2026-11-26 晚，第 2 档 = 2026-11-27 上午（`workspace_scenarios.slot_of`）。

## 两条服务路线（每笔交割二选一）

1. **复用路线 `route='reuse'`**：旧空间检查清洁后复用同一独立资源，省备用空间，新设备要等。启用前强制：旧设备已归还、空间有真实 `cleaning_records`。
2. **备用路线 `route='spare'`**：为已合法签收的设备保住从干净备用空间开练的机会；代价是旧空间真正清洁前仍以 `in_use/pending_clean` 占一份容量。

无论哪条路线：交割只换归属，`CONTENT_MIGRATION_FORBIDDEN` 明确拒绝任何草稿/文件迁移。

## 硬性规则与错误码

- 只领单未签收：`ORDER_NOT_SIGNED`，不颁交割依据。
- 恢复柜单子暂停：`LEASE_PAUSED`（带 `paused_slot`）。
- 没有真实生效修订：`NO_EFFECTIVE_REVISION`。
- 旧设备未归还就推进清洁/复用：`DEVICE_NOT_RETURNED`；待清洁不等于干净：`SPARE_NOT_CLEAN` / `OLD_SPACE_NOT_CLEAN` / `NOT_PENDING_CLEAN`。
- 容量（在用 + 待清洁 ≤ `max_concurrent`）：满员再启用报 `ROOM_AT_CAPACITY`，且不留半截开通。
- 当班使用许可：`NO_SHIFT_PERMIT` / `PERMIT_REVOKED`。
- 同一租约换不同设备编号复核：`HANDOVER_DEVICE_MISMATCH`；重试同一交割是幂等的，不会多占空间。

## 30 秒运行

```bash
./workspace demo            # 重建两个库并跑完甲乙争间、正常交割、全部守卫
./workspace verify          # 容量账、开放使用权、清洁记录一致性
./workspace spares          # 当前干净备用空间
./workspace pending         # 已颁依据但仍待启用的交割单
./workspace can-open dev-jia-new space-jia-old   # 从独立设备查询能否打开
./workspace lease lease-jia # 待办单、退出档/启用档、目标空间
python3 -m unittest discover -s tests -v
```

## 桌面剧情摘要（`./workspace demo`）

- **甲**已合法签收，旧设备第 2 档才归还并能清洁，接受改约 → 选**复用路线**，第 1 档先颁依据、第 2 档归还清洁后复用同一空间。
- **乙**预约稍晚、材料齐、只能用备用空间且是最后一个在场档（不能改约）→ 赢得唯一干净备用空间，第 1 档即启用，旧设备使用权同档关闭、旧空间转待清洁。
- **丙**：有确定清洁记录、工位空闲的正常复用交割，真正开一份新空间。
- **丁**：新设备只领单未签收 → 拒绝颁依据；恢复签收后若工位室只把空间从干净改成待清洁，同一份交割仍不能假开通。
- **戊**：恢复柜履历显示单子第 2 档暂停 → `LEASE_PAUSED`。
- **庚**：新租约 + 两个不同设备编号复核；同单重试幂等，换编号被拒且不多占空间。

## 新增代码地图

- `workspace_desk.py`：恢复柜只读适配、登记台裁决与交割依据、工位室清洁/容量/使用权状态机、CLI。
- `workspace_scenarios.py`：甲乙争间剧情、丙正常交割、丁/戊/庚守卫与演示入口。
- `tests/test_workspace.py`：履历查询、争间裁决、假清洁/草稿复制守卫、容量、许可、幂等与重启持久化。

