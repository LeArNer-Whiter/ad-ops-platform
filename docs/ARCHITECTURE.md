# 系统分层架构与并发安全设计

本文档面向工程评审，概括本系统在 **领域解耦、并发控制、Web 安全与性能、以及浏览器自动化韧性** 四个核心维度的架构决策。

---

## 1. 类 DDD 分层与纯领域隔离

早期自动化脚本将规则判定、数据库 SQL 与 Playwright DOM 操作混写在同一模块中，难以单测且改动风险高。重构后划分为清晰的三层边界：

| 层级 | 目录 | 职责与约束 |
|---|---|---|
| **领域层** | `app/baodi/domain/` | 7 个纯 Python 模块（`models`、`invariants`、`product_rules`、`guard_rules`、`floor_policy`、`conflict_resolver`）。通过 `tests/test_baodi_domain.py` 的 AST 静态扫描强约束：**禁止导入 Playwright、SQLite 及任何 IO 模块**，支持毫秒级纯内存单测。 |
| **仓储层** | `app/baodi/storage/`、`app/transfer/stores/` | 封装 SQLite WAL 事务、`BEGIN IMMEDIATE` 原子序号分配、一次性种子迁移（删除后不复活）、单事务状态迁移与审计事件表。 |
| **应用与适配层** | `app/baodi/application/`、`app/integrations/`、`app/console/` | 编排外部数据源耦合查询、异步任务队列调度、OCC 写前读回、HTTP 路由分发与前端视图渲染。 |

---

## 2. 并发控制与数据一致性三道防线

系统在单机小型服务器上同时支撑多人 Web 并发操作、后台定时任务与批量子进程执行，采用三层互斥与一致性机制：

1. **跨进程原子文件锁（`core/file_lock.py`）**：
   - 使用 `os.open(..., os.O_CREAT | os.O_EXCL | os.O_WRONLY)` 原子抢锁，写入持锁进程 PID、任务类型与时间戳；
   - 抢锁失败时自动检测持锁 PID 存活状态（兼容 Windows/POSIX），自动回收崩溃遗留的僵尸锁，防止永久死锁。
2. **通用单线程 FIFO 异步队列调度器（`core/job_dispatcher.py`）**：
   - 资金转账与手动批量调额共享统一抽象 `FifoJobDispatcher`，将并发 Web 提交串行化为有序队列；
   - 支持同账户在途去重（防止多人重复提交同一账户）、外部排他锁礼让（避让定时任务窗口）以及服务重启后的残留 `running` 任务收敛恢复。
3. **写前读回 OCC 冲突消解（`baodi/domain/conflict_resolver.py`）**：
   - 批量调整保底预算前实时读回平台当前配置，结合用户声明意图（目标值 / 增量值）与平台动态下限，按确定性真值表决定执行、按策略抬升或跳过并回写同步记录，杜绝脏写覆盖。

---

## 3. 轻量化安全 HTTP 网关与性能优化

针对 5–20 人团队单机部署场景，未引入重型外部中间件，基于 Python 标准库构建可控、低内存、高安全的服务层（`app/console/server.py` + `http.py` + `auth/`）：

- **并发与超时治理**：`BoundedThreadingHTTPServer` 使用 `BoundedSemaphore(64)` 限制最大并发工作线程，超过阈值快速返回 `503`；单连接强制 30s Socket 超时，并记录 `≥1.5s` 慢请求与 `5xx` 至独立访问日志。
- **身份认证与 RBAC**：
  - 密码采用 PBKDF2-HMAC-SHA256 加盐迭代哈希，登录接口内置按 IP/账号维度的防爆破限流；
  - 实现 4 个预设角色（`admin` / `operator_all` / `finance` / `viewer`）× 13 个细粒度权限点，支持用户级 `allow/deny` 覆写；
  - 所有写接口强制同源 `Origin/Referer` CSRF 校验，并自动记录操作前后 JSON 快照至本地审计库 `auth_audit.db`（前端支持字段级 Diff 对比与 CSV 导出）。
- **网络传输与缓存优化**：
  - 响应体 `>1KB` 且客户端声明支持时自动启用 `gzip` 压缩，实测 BI 报表 JSON 与页面载荷流量下降 **83%–90%**；
  - 静态资源与确定性 BI 报表接口支持 `ETag / If-None-Match`（`304 Not Modified`）；
  - 启动时对全部前端 HTML/CSS/JS 计算内容短哈希 `BUILD_ID`，自动注入 `?v=<BUILD_ID>` 破缓存，并通过 `/healthz` 支持在线页面发版自动感知。

---

## 4. 浏览器自动化韧性与成本治理

- **免疫上游页面改版**：`app/baodi/pages.py` 摒弃脆弱的固定列下标，运行时动态解析 `thead th` 表头映射业务字段，并叠加 `^\d{5,}$` 纯数字账户 ID 强校验，防止上游增删列导致的误读与错写。
- **流量与内存双控**：
  - 强制代理 Fail-Closed（未配置有效代理拒绝启动）、`TrafficMeter` 实时统计代理下行流量与缓存命中率；
  - 阻断图片/视频/字体与第三方埋点请求，对 JS/CSS 静态资源启用 30 天 LRU 本地磁盘缓存（原子写防损坏）；
  - 日窗流程合并为逐户单趟「读→决策→即写」复用页面上下文，无头低内存启动并在退出时精准清理自身关联进程。
