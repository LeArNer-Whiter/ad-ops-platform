# -*- coding: utf-8 -*-
"""快手保底消耗核心包。

模块划分（低耦合、单一职责）：
  config      全局配置/账号规则常量/运行窗口
  logger      日志路由（日窗写库、夜窗写独立文件）
  common      通用解析与台账读取
  browser     浏览器生命周期、登录、ad 域上下文
  pages       汇总报表取数/翻页
  form        保底页表单读取与交互
  submit      保底金额写入、平台下限重试、写入未生效冷却
  rules       入场/增幅门槛、消耗分档、特殊产品规则
  decide      账号状态复核与决策（只读页面）
  execute     写入执行与台账落库
  day         日窗编排
  night       夜窗流程
  cycle       时间分流与仅兜底轮
  scheduler   Windows 计划任务
  diagnostics 页面探测工具
  wallet      余额查看（投放页共享钱包余额采集/快照）
  wallet_alert 余额预警（占位，暂未配置规则）
  model       在线学习模型（params/features/velocity/state/decide/learn/core）
  guard       ROI 兜底（config/deps/actions/scan）
"""
