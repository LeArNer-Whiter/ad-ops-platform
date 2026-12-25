# AdOps Platform — 广告投放自动化决策与多维 BI 运营中台

[![CI](https://github.com/LeArNer-Whiter/ad-ops-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/LeArNer-Whiter/ad-ops-platform/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Architecture](https://img.shields.io/badge/Architecture-Layered%20DDD%20%2B%20SQLite%20WAL-0f766e)
![Tests](https://img.shields.io/badge/Unit%20%26%20Integration%20Tests-65%20Passing-16a34a)
![Mode](https://img.shields.io/badge/Offline%20Demo-One--Command%20Ready-4f46e5)
![License](https://img.shields.io/badge/License-MIT-64748b)

面向多人协作广告投放场景自研的一体化 **Python 后端与数据工程中台**，整合五大核心子系统：
**保底预算自动/批量调控**、**带约束在线学习决策模型**、**资金转账 FIFO 队列调度**、**跨平台（快手/微信）多维 BI 数据引擎**与 **RBAC 安全审计网关**。

> **开源脱敏与安全声明**：本仓库为脱敏重构的开源展示版。所有外部域名、账户编号、凭据与业务数据均已替换为合成/占位数据，并默认启用 `TEST_MODE=True` 全局写拦截。通过内置 `--demo` 模式可在 **零外网、零外部数据库、零第三方密钥** 条件下完整体验全部页面与核心算法。

---

## 快速体验（一键离线 Demo 模式）

仅需 Python 3.10+（核心控制台与 Demo 模式 **零第三方运行依赖**，全部基于 Python 标准库）：

```bash
# 1. 启动离线演示服务（自动在 data/demo/ 生成合成台账、BI 60天LTV数据与多角色账号）
python app/dashboard.py --demo

# 2. 浏览器访问
#    http://127.0.0.1:8770
```

| 演示账号 | 密码 | 角色 | 可体验能力 |
|---|---|---|---|
| `demo_admin` | `DemoPass123!` | 管理员 (`admin`) | 全部模块 + 成员与 RBAC 管理 + 审计字段级 Diff 对比 |
| `demo_ops` | `DemoPass123!` | 运营投手 (`operator_all`) | 保底中台、规则中心、批量调额、转账中心与双 BI 看板 |
| `demo_viewer` | `DemoPass123!` | 只读分析 (`viewer`) | 只读查看全部看板与 BI 导出（写接口与管理页严格 403 拦截） |

运行全量 65 项自动化回归测试：

```bash
python -m unittest discover -s tests -t . -v
```

---

## 系统架构总览

```mermaid
flowchart TB
    Client["浏览器 / 运营团队<br/>暗色工作台 + 浅色多维 BI 看板"]
    Proxy["反向代理层<br/>Caddy LAN HTTPS / Cloudflare Tunnel"]
    Gateway["安全 HTTP 网关<br/>BoundedThreadingHTTPServer (64并发限流)<br/>PBKDF2 · 4角色13权限RBAC · CSRF · gzip · ETag · BUILD_ID"]

    subgraph BI["跨平台多维 BI 数据引擎 (console/data_report/)"]
        Meta["MetaStore 动态主数据引擎<br/>meta_version 热同步 + SWR + 未知实体自愈"]
        Agg["对称插件聚合层 (BaseReportService)<br/>自然月切片缓存 · 快手60天断档容错LTV · 微信成熟样本加权"]
    end

    subgraph Baodi["保底自动化与在线决策域 (baodi/)"]
        Domain["纯 Python 领域层 domain/ (7模块)<br/>AST单测强约束零IO耦合 · OCC冲突真值表 · 规则与下限策略"]
        Model["在线学习模型 model/<br/>ROI>=0.80硬约束 · 20档分桶UCB + 相对化SGD线性回归"]
        AppLayer["应用编排与并发调度<br/>FifoJobDispatcher · FileLock跨进程锁 · 写前读回OCC"]
        Browser["Playwright 执行层 (可选实盘)<br/>强制代理Fail-Closed · 30天LRU缓存 · TrafficMeter流量计量"]
    end

    subgraph Transfer["资金调度与审计域 (transfer/ & console/auth/)"]
        TQueue["统一 FIFO 队列调度器<br/>自动/手动/反向/预检任务串行化与锁礼让"]
        Audit["本地审计与安全库 auth_audit.db<br/>操作前后 JSON 快照与字段级 Diff"]
    end

    DB[("SQLite WAL 存储集群<br/>baodi.db · auto_exec.db · auth_audit.db<br/>BEGIN IMMEDIATE 原子写入 + 在线热备")]

    Client --> Proxy --> Gateway
    Gateway --> BI
    Gateway --> Baodi
    Gateway --> Transfer
    BI --> Meta
    BI --> Agg
    AppLayer --> Domain
    AppLayer --> Model
    AppLayer --> Browser
    Baodi --> DB
    Transfer --> DB
    Gateway --> Audit --> DB
```

---

## 核心技术亮点

### 1. 数据工程与在线学习建模
- **跨平台对称插件化 BI 引擎**（`app/console/data_report/`）：基于 `BaseReportService` 与声明式 `registry.py` 统一承载多平台媒体报表，共享单实例 `BIClient` 并发分页与 `MetaStore` 动态主数据引擎（基于内容哈希 `meta_version` 热更新 + SWR 后台续期 + 未知实体自愈）。
- **60 天完整 LTV 断档容错与同源口径聚合**：针对上游历史未采集断档，采用窗口末位有效扫描跳过空洞避免提前截断 `t31..t60` 长尾收入；支持按自然月自动切片缓存（历史完结月 6h 复用、近 60 天长尾窗口按需强刷、6 个月跨度护栏），并保证 KPI / 双线趋势图 / 双环图 / 下钻卡片 / LTV 浮窗 100% 同源计算。
- **带约束在线学习决策闭环**（`app/baodi/model/`）：将广告预算动态调控抽象为硬约束 `ROI ≥ 0.80` 下的消耗速度最大化问题；结合 20 档 `[速度档 × 时段]` 先验收缩 + UCB 探索 + 候选内 Z-Score 相对化在线 SGD 线性回归 + 账号级 ROI 余量加成 + 按预算区间止损封顶，闭环落库 SQLite 持续学习。

### 2. Python 后端架构、并发与安全工程
- **类 DDD 分层与纯领域隔离**：核心业务拆分为 `domain/`（7 个纯 Python 模块）、`storage/` 与 `application/`，通过 AST 静态测试 (`TestDomainPurity`) 强制校验 `domain/` 零 Playwright/SQLite 耦合，规则引擎与策略预设支持中台热更新免重启。
- **跨进程并发与数据一致性**：
  - `core/file_lock.py`：基于 `O_CREAT|O_EXCL` 实现跨进程原子文件锁，支持 PID 存活校验与僵尸锁回收；
  - `core/job_dispatcher.py`：通用单线程 FIFO 异步队列调度器，支持同账户在途去重、外部排他锁礼让与重启残留任务恢复；
  - `baodi/domain/conflict_resolver.py`：批量调额引入 **OCC（乐观并发控制）写前读回**，按真值表消解人工改动与平台动态下限冲突；
  - SQLite 全线启用 `WAL` 模式、`busy_timeout=5000`、`BEGIN IMMEDIATE` 原子序号分配与在线热备份脚本（`app/tools/backup_dbs.py`）。
- **零重型框架高可靠 Web 安全网关**（`app/console/`）：
  - `BoundedThreadingHTTPServer` 信号量限流（64 并发）+ Socket 超时 + 慢请求/5xx 观测日志；
  - PBKDF2 密码哈希 + 登录防爆破限流 + 4 角色 13 权限点 RBAC + 同源 CSRF 防护 + 字段级 Diff 审计；
  - 标准库 `gzip` 自动压缩（实测接口载荷降幅 **83%–90%**）+ `ETag/304` 协商缓存 + 全站静态资产 `BUILD_ID` 内容指纹破缓存与在线发版检测。
- **浏览器自动化韧性与降流治理**（`app/baodi/browser.py`, `pages.py`）：
  - 按 `thead th` 表头动态映射列位 + 纯数字账户 ID 强校验，免疫上游页面改版列偏移；
  - 强制代理 Fail-Closed、`TrafficMeter` 流量计量、30 天 LRU 本地静态资源缓存、埋点阻断与同页会话复用。

---

## 目录结构

```text
ad-ops-platform/
├─ app/
│  ├─ dashboard.py               # 运营控制台入口（支持 --demo 离线演示）
│  ├─ demo_data.py               # 离线 Mock BI 客户端与合成数据库生成器
│  ├─ auto_baodi.py              # 保底调度与只读探查 CLI 入口
│  ├─ core/                      # 基础设施：paths / FileLock / FifoJobDispatcher
│  ├─ baodi/                     # 保底投放与在线学习域
│  │  ├─ domain/                 # 纯 Python 领域层（模型/不变量/规则/下限/OCC）
│  │  ├─ model/                  # 分桶 UCB + 在线 SGD 线性回归闭环
│  │  ├─ guard/                  # ROI 动态兜底止损与跨午夜窗口状态机
│  │  ├─ storage/                # SQLite 仓储层（规则/止损流水/队列任务）
│  │  └─ application/            # 外部账户耦合查询 + 批量调度与 OCC 执行
│  ├─ transfer/                  # 资金转账域（自动/手动/反向/预检 + FIFO 调度）
│  ├─ console/                   # Web 安全网关、RBAC/审计、BI 引擎与双主题前端
│  │  ├─ auth/                   # PBKDF2 认证、4角色13权限 RBAC、审计日志
│  │  ├─ routes/                 # 分域 REST API 路由
│  │  ├─ data_report/            # 对称插件化多维 BI 引擎（core / kuaishou / weixin）
│  │  └─ static/                 # 共享暗色 Design System + 6 个控制台工作台页
│  ├─ integrations/              # 外部账户平台只读适配器（Singleflight + SWR + 脱敏）
│  └─ tools/                     # 本地代理转发、SQLite WAL 在线热备工具
├─ tests/                        # 65 项单元与端到端集成测试（CI 自动验证）
├─ deploy/                       # Caddy 局域网 HTTPS / Cloudflare Tunnel / NSSM / 防火墙 / CI 模板
├─ docs/                         # 精炼架构文档与数据/算法设计文档
└─ .github/workflows/ci.yml      # GitHub Actions CI（Python 3.11 / 3.12 自动编译与 65 项单测）
```

---

## 延伸技术文档

- [系统分层架构与并发安全设计](docs/ARCHITECTURE.md)
- [多维 BI 数据引擎与在线学习模型设计](docs/DATA_AND_MODEL.md)
- [环境变量配置示例](.env.example)

---

## 自动化测试矩阵（65 Tests）

| 测试套件 | 覆盖范围 |
|---|---|
| `tests/test_baodi_domain.py` | `domain/` AST 纯度校验、规则优先级、不变量、止损跨午夜状态机、下限策略、OCC 真值表、单趟执行与低内存清扫 |
| `tests/test_baodi_phase0.py` | 跨进程 `FileLock`、代理 Fail-Closed、`TrafficMeter`、LRU 资源缓存、原子 `seq` 并发写、`TEST_MODE` 护栏 |
| `tests/test_baodi_phase2.py` | 动态规则 CRUD / 试算、止损单事务事件流水、新增 RBAC 权限点、HTTP 端到端校验 |
| `tests/test_baodi_phase3.py` | 外部账户耦合与脱敏、Singleflight + SWR、在途去重、OCC 批量执行、会话复用与 `model_ops` 隔离 |
| `tests/test_baodi_pages.py` | 动态表头列映射契约与纯数字账户 ID 防列偏移校验 |
| `tests/test_baodi_night.py` | 夜窗幂等去重、读表重试与有效桥接过滤 |
| `tests/test_transfer_auto.py` | 自动转账备款户优先级、禁拼凑规则与主备款户不可读即中止守卫 |
| `tests/test_bi_aggregate.py` | 快手 60 天断档容错 LTV、里程碑、双线同源一致性、微信利润与成熟样本加权、自然月切片缓存与跨度护栏 |
| `tests/test_console_security.py` | RBAC 403 拦截、未登录重定向、同源 CSRF 拦截、`gzip` + `ETag/304`、`BUILD_ID` 绑定与路径穿越防护 |
| `tests/test_http_perf.py` | 响应压缩阈值、ETag 协商、可信反代真实 IP 与静态目录越界拦截 |
| `tests/test_demo_mode.py` | 离线 `--demo` 模式全链路端到端冒烟（覆盖认证、保底、转账、快手 60 天 LTV、微信 LTV、审计、权限全部接口） |
