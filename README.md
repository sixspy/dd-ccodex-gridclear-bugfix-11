# 电力现货出清台（22-gridclear）

- **所属领域**：其它垂类行业  
- **子方向**：电力现货市场出清与结算  
- **端口**：`12540:8000`（`docker compose up -d --build`）

## 骨架一句话

交易日申报截止后须先封存边际出清快照，才能回写正式结算电量；未封存出清快照则正式结算电量零增；阻塞管理锁定后才能入账偏差考核。

## H3 备择写路径

| 链路 | 路径甲 | 路径乙 |
| --- | --- | --- |
| 出清快照→结算 | 未封存整笔拒写正式结算 | 影子结算草案待封存后原子升正 |
| 阻塞锁→偏差考核 | 缺阻塞锁整笔拒写考核 | 影子考核草案 |
| 闸门→出清演算 | 未关闸禁跑正式出清 | 试算出清不落正式封存链 |
| 双审→升正结算 | 两票核验与升正写正式同事务，缺票事务失败 | 单票进影子待审匣，票齐后原子迁入 |

> BUGFIX-11「双审升正卡位」采用**乙写法**：单票只登记入影子待审匣，
> 结算表正式行不动；第二票跨角色到齐后，升正口在 `BEGIN IMMEDIATE`
> 同一事务内计票并迁入正式，缺票/单票一律整体拒绝。

## 双审闸门

- `POST /api/settlements/approve`：一审批人一时段限一票，角色须为出清调度或申报员；
- `POST /api/settlements/promote`：服务端自行核票（不信任客户端票数），
  须 ≥2 票且跨角色，票数计数与升正写正式同事务；
- `GET /api/settlements/ledger`、`/pending_review`、交易日历、出清看板
  均返回同一 `approval` 投影（票数/双审/角色/待审），页面不得自行改口。

## 账号

| 用户名 | 密码 | 角色 |
| --- | --- | --- |
| dispatcher | grid123 | 出清调度 |
| trader | bid123 | 申报员 |
| viewer | view123 | 只读 |

## 一键起栈

```bash
cd projects/22-gridclear
docker compose up -d --build
# 浏览器 http://127.0.0.1:12536
```

## 本地开发

```bash
cd projects/22-gridclear
pip install -r requirements.txt
python -m uvicorn app:app --app-dir backend --reload --port 8000
pytest
python scripts/count_loc.py
```

## 业务模块（后端）

`clearing_engine` · `gates_svc` · `clearing_svc` · `snapshots_svc` · `settlements_svc` · `congestion_svc` · `imbalance_svc` · `market_svc` · `audit_svc` · `locks_svc` · `stubs_scada` · `stubs_cim`

## 前端视图

出清看板 · 申报曲线 · 结算流水 · 阻塞锁 · 偏差考核 · 交易日历 · 机组 · 主体 · 空桩桥 · 操作审计