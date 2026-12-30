# -*- coding: utf-8 -*-
"""系统功能骨架 — 人工维护的功能/支持状态地图（供 /skeleton 页面渲染）。

设计：
- 纯数据模块（无 IO/无第三方依赖），随开发进度手工更新；
- 每个节点 = 一项功能/服务；status 取值见 STATUS_LABELS；
- 流水线（FLOWS）描述跨模块的主要链路（展示用文案链）；
- `view_model()` 汇总为模板可直接渲染的结构。

维护约定：改动系统能力（新增服务/上线/退役/暂缓）时同步本文件与 UPDATED_AT。
"""
from __future__ import annotations

from collections import Counter

SCHEMA_VERSION = 1
UPDATED_AT = '2026-12-30'

STATUS_LABELS = {
    'live': '已上线',
    'research': '研究可用',
    'idle': '有意停用',
    'paused': '暂缓',
    'planned': '规划中',
    'retired': '已退役',
}

LAYERS = [
    {
        'id': 'interaction',
        'title': '① 交互面 · 手机 → Mac',
        'subtitle': '全功能远控与推送（无入站端口）',
        'nodes': [
            {'id': 'uu_remote', 'name': 'UU远程', 'status': 'live',
             'desc': '手机 ↔ Mac 终端全功能远控（出站式）', 'caps': ['opencode 会话', '随时启停']},
            {'id': 'opencode', 'name': 'opencode · 0-9 agents', 'status': 'live',
             'desc': '主控制面：规划/开发/审核/验证/部署/知识库/收工', 'caps': ['手机交互', '工作流编排']},
            {'id': 'dingtalk', 'name': '钉钉通知', 'status': 'live',
             'desc': '后台任务与告警推送（ops.notify）', 'caps': ['研究完成', '健康告警']},
            {'id': 'botstation', 'name': 'botstation', 'status': 'retired',
             'desc': '原 Telegram 控制通道；2026-10-09 退役（Archive）', 'caps': ['能力迁至 opencode + ops/']},
        ],
    },
    {
        'id': 'ops',
        'title': '② 后台面 · Mac ops（手动）',
        'subtitle': '本地自启已退役；脚本按需运行 + 钉钉通知',
        'nodes': [
            {'id': 'ops_kb', 'name': 'kb-index', 'status': 'retired',
             'desc': '原每日 03:30 重建 KnowledgeBase 索引；2026-10-12 移除（用户决定：索引随入库重建，无需定时）', 'caps': ['已移除']},
            {'id': 'ops_research', 'name': 'research-weekly', 'status': 'retired',
             'desc': '原周日 04:00 参数研究周批（research runner）；2026-10-12 移除（用户决定：研究重心转 AI 版）', 'caps': ['已移除']},
            {'id': 'ops_health', 'name': 'health_watch', 'status': 'retired',
             'desc': '原每 5 分钟 Mac 进程/磁盘看护；2026-10-12 移除（用户决定）', 'caps': ['已移除']},
            {'id': 'ops_briefing', 'name': 'briefing', 'status': 'idle',
             'desc': '本地模型汇总系统状态 → 钉钉；launchd 已退役，手动 `python3 ops/briefing.py`',
             'caps': ['Bonsai 27B（闲置自动休眠）', '全本地生成', '手动运行']},
            {'id': 'ops_xdigest', 'name': 'xdigest', 'status': 'idle',
             'desc': 'X 前沿情报精选（数据/技术/可学习）→ 钉钉；launchd 已退役，手动运行',
             'caps': ['17 账号池（试用制）', 'AI 精选（API+本地降级）', '手动运行']},
            {'id': 'ops_klines_watch', 'name': 'klines-watch', 'status': 'idle',
             'desc': '观察池月更（主流币 + TradFi 永续）→ 清单/状态 + 钉钉；launchd 已退役，手动运行',
             'caps': ['幂等', '自动扩容', '手动运行']},
            {'id': 'ops_aiservice', 'name': 'aiservice (Mac)', 'status': 'idle',
             'desc': 'Mac 本机 AI 网关（DeepSeek；xdigest 等本机消费者）；launchd 已退役，按需手动启动',
             'caps': ['Key 集中', 'JSON 修复', '用量日志', '手动运行']},
            {'id': 'ops_research_batch', 'name': 'research-batch', 'status': 'retired',
             'desc': '旧研究批次队列（2026-12-23 随旧优选流水线删除）；长任务改用 research/longrun.py',
             'caps': ['已移除']},
            {'id': 'm09', 'name': 'M-09 常驻自愈', 'status': 'planned',
             'desc': '断电自启 / 崩溃自恢复的完整演练', 'caps': ['UPS（建议）']},
        ],
    },
    {
        'id': 'research',
        'title': '③ 计算面 · Mac research/',
        'subtitle': '统一参数优选 + 因子/链上研究（旧流水线已删除）',
        'nodes': [
            {'id': 'catalog', 'name': '数据清单 catalog', 'status': 'research', 'module': 'KlinesData/catalog.py',
             'desc': 'K 线文件清单 + sha256 / rows / 首末时间', 'caps': ['BTC/ETH 4h', '研究数据规范库']},
            {'id': 'param_optimizer', 'name': '统一参数优选', 'status': 'research',
             'module': 'BStrategy/optimization/param_optimizer.py',
             'desc': '唯一优选流程：单窗口 7 年门槛 + 冠军种子 + 全参数坐标上升（1×，无杠杆）',
             'caps': ['年度 gate', '邻域体检', '跨品种 gate', '默认不改 live 参数']},
            {'id': 'research_eval', 'name': '固定参数评估', 'status': 'research',
             'module': 'BStrategy/research_eval.py',
             'desc': '固定参数 × 单窗口回测（隔离 task-dir）；优选/实盘评估公共底座',
             'caps': ['隔离运行', 'JSON 契约']},
            {'id': 'longrun', 'name': '长任务守护 longrun', 'status': 'research', 'module': 'research/longrun.py',
             'desc': '长任务 detach（start/status/logs/stop）', 'caps': ['screen/setsid', '不阻塞 agent']},
            {'id': 'alpha_onchain', 'name': 'Alpha 链上数据管线', 'status': 'live',
             'module': 'AlphaEngine/tools/alpha_onchain/cli.py',
             'desc': 'BGeometrics+CoinMetrics → btc_onchain.csv.gz（每日 cron 刷新）；含链上研究/回测，不接交易',
             'caps': ['fetch/build 日频', 'PIT+1D', '数据质量 manifest', '不接 live']},
            {'id': 'factors', 'name': '因子库研究', 'status': 'research', 'module': 'research/factors/build.py',
             'desc': '171 因子 / 17 族（技术/资金费/OI/宏观/链上/情绪...）；产物 KlinesData/FACTORS/',
             'caps': ['因子构建', 'IC 诊断', '跨周期扫描']},
        ],
    },
    {
        'id': 'execution',
        'title': '④ 执行面 · 服务器（实时交易）',
        'subtitle': '下单 / 路由 / 展示 / 发帖',
        'nodes': [
            {'id': 'bstrategy', 'name': 'BStrategy', 'status': 'live', 'service': 'bstrategy',
             'desc': '4H 多策略（策略模块 · 实盘）', 'caps': ['止损闭环', '仓位对齐']},
            {'id': 'tradesync', 'name': 'TradeSync', 'status': 'live', 'service': 'tradesync',
             'desc': '下单网关 / 账号路由', 'caps': ['Binance/Bybit/OKX/Bitget']},
            {'id': 'autodca', 'name': 'AutoDCA', 'status': 'live', 'service': 'autodca',
             'desc': 'Alpha 抄底定投已暂停（2026-12-16， BTCUSDC 0.695 BTC 持仓与 83,430 全仓止盈保留）；Alpha 操作钢印 V2 已接入：U本位动态 E/N/C、BTC -50%/-60% 压力测试、Alpha 分桶预算、稳定币保证金闸门（enabled=1，当前闸门阻断新增）',
             'caps': ['Alpha规则V2钢印', 'U本位动态风控', 'Alpha 分桶预算', 'BTCUSDC 持仓保留', '83,430 全仓止盈']},
            {'id': 'web', 'name': 'Web 面板', 'status': 'live', 'service': 'web',
             'desc': '本页所在：交易/帖子/盈亏/系统骨架/博客；头部 AHR999 + F&G 恐惧贪婪指数 + 200MA 牛熊分界线；策略健康 long/short 合并对照；摸顶摸底模块展示 Alpha 抄底定投仓位（BTCUSDC，历史成本口径）；现货/摸底数据分文件（spot_trades / bottom_top_trades）；仓位健康卡片（保证金监控只读投影）',
             'caps': ['登录门禁', 'AHR999 估值', 'F&G 恐惧贪婪指数', '200MA 牛熊线', '摸顶摸底盈亏', 'Alpha 抄底定投仓位', '现货/摸底数据分文件', '仓位健康卡片']},
            {'id': 'blog', 'name': '博客（公开页）', 'status': 'live',
             'desc': 'Hexo 全量迁移（2026-10-19）：公开 /blog + 看板入口；Python 渲染（Markdown/Pygments），独立于交易链路',
             'caps': ['公开访问', '91 篇文章']},
            {'id': 'promo', 'name': 'Promo', 'status': 'live', 'service': 'promo',
             'desc': '交易帖自动发布 + 内容资产', 'caps': ['AI 主笔', '屏蔽降级']},
            {'id': 'arbitrage', 'name': 'Arbitrage', 'status': 'retired',
             'desc': 'U 本位现货对冲套利（2026-10-18 用户决定退役：进程停止；编排/监控/备份接线已移除）',
             'caps': ['已退役']},
        ],
    },
    {
        'id': 'cognition',
        'title': '⑤ 认知面 · AI / 知识',
        'subtitle': '周期判断与知识沉淀',
        'nodes': [
            {'id': 'alphaengine', 'name': 'AlphaEngine', 'status': 'live', 'service': 'alphaengine',
             'desc': '主脉：0–1 市场估值（AI 唯一输出，4 年周期，data_only 免费结构化数据）+ cycle_extreme（仅熊底/牛顶）+ 每日交易认知推文（仅钉钉）；无仓位/无发单',
             'caps': ['0–1 估值（4 年周期）', '四档口径（极度/轻度 低估·高估）', 'feedback/预测审计',
                      '链上核心 3 项 + DataPack 6 项', 'cycle_extreme（bottom/top，自我纠正）',
                      '公开帖延迟窗口 21:30–23:00', '每日交易认知推文（09:00 仅钉钉）']},
            {'id': 'aiservice', 'name': 'AIService', 'status': 'live', 'service': 'aiservice',
             'desc': '统一 AI 网关（模型/Key/用量集中）', 'caps': ['Key 轮换', '用量日志']},
            {'id': 'kb', 'name': 'KnowledgeBase + kbbot', 'status': 'live', 'service': 'kbbot',
             'desc': '知识库：评估入库 / 条目 / 项目卡', 'caps': ['kb_publish', '索引']},
            {'id': 'ai_shadow', 'name': 'AI 影子评估', 'status': 'live',
             'desc': 'BStrategy 订单事件独立评估（不参与决策）', 'caps': ['命中率基线待出']},
            {'id': 'rag', 'name': 'RAG 注入（C-05）', 'status': 'planned',
             'desc': 'KB 检索注入 AI 提示词', 'caps': []},
        ],
    },
    {
        'id': 'data',
        'title': '⑥ 数据面',
        'subtitle': '行情与回测数据',
        'nodes': [
            {'id': 'datafeed', 'name': 'DataFeed', 'status': 'live', 'service': 'datafeed',
             'desc': 'K 线归档 / /klines / /price', 'caps': ['1d 归档', '内存缓存']},
            {'id': 'klinesdata', 'name': 'KlinesData', 'status': 'research',
             'desc': '全历史数据准备（fapi + Vision 交叉核对）', 'caps': ['BTC 四周期全历史', 'ETH 待补齐']},
        ],
    },
    {
        'id': 'safety',
        'title': '⑦ 安全与监控',
        'subtitle': '告警 / 对账 / 安全债',
        'nodes': [
            {'id': 'margin_monitor', 'name': '保证金监控 v2', 'status': 'live',
             'systemd': 'margin-monitor',
             'desc': 'UM 账户杠杆/保证金率/分层维持保证金/分层爆仓价/压力表/VaR/策略归因/F&G 情绪参考监控（只读，systemd 守护，钉钉分级告警；Web 首页全宽风险总览 + 明细抽屉；按账户实际数量/策略 Alpha规则V2/现货/稳定币正负余额展示，含资产/仓位结构图、浮亏折算 BTC/权益占比/回本比例，不自动调仓）',
             'caps': ['首页风险总览', '权益回撤/日盈亏', '实际仓位数量/净 BTC 持仓', '浮亏折算（BTC/权益占比/回本）', '资产/仓位结构图（含稳定币正负）', '合约/总敞口杠杆', '权益 beta（含 BTC 抵押双杀）',
                      '分层维持保证金', '二分爆仓价', '40k/35k/30k 压力表', '当前策略归因（Alpha规则V2/现货）',
                      '历史 VaR/CVaR', '策略归因/预算', 'F&G 情绪参考', '心跳/历史/日报']},
            {'id': 'login_guard', 'name': '登录门禁', 'status': 'live',
             'desc': 'Web 默认必须登录（本页亦受保护）', 'caps': []},
            {'id': 'secrets', 'name': '密钥轮换 / 收口', 'status': 'paused',
             'desc': 'A-02 / A-03 / B2（2026-10-07 暂缓）', 'caps': ['待重启']},
        ],
    },
]

FLOWS = [
    {'id': 'order', 'name': '下单链路', 'status': 'live',
     'path': ['BStrategy / AutoDCA', 'TradeSync', '交易所 API'], 'note': '执行语义路由'},
    {'id': 'event', 'name': '事件链路', 'status': 'live',
     'path': ['BStrategy / AlphaEngine', 'Promo', 'Web / Binance Square'], 'note': 'HTTP + JSONL 兜底'},
    {'id': 'ai', 'name': 'AI 链路', 'status': 'live',
     'path': ['AlphaEngine / BStrategy / Promo', 'AIService', 'DeepSeek'], 'note': 'Key/用量集中'},
    {'id': 'market', 'name': '数据链路', 'status': 'live',
     'path': ['DataFeed', 'AlphaEngine'], 'note': '1d K 线上下文'},
    {'id': 'monitor', 'name': '监控链路', 'status': 'live',
     'path': ['保证金监控 v2（systemd）', '钉钉分级告警'], 'note': '只读；不自动调仓'},
    {'id': 'research', 'name': '研究链路', 'status': 'research',
     'path': ['统一参数优选（param_optimizer）', '邻域/跨品种体检', '人工确认', '显式 save-params'], 'note': '默认不改 live 参数；绝不自动上线'},
    {'id': 'backoffice', 'name': '后台链路', 'status': 'live',
     'path': ['手动运行', 'ops 任务', '钉钉'], 'note': '本地自启已退役；按需触发/告警'},
    {'id': 'interaction', 'name': '交互链路', 'status': 'live',
     'path': ['手机 UU远程', 'opencode', 'Mac / 服务器'], 'note': '出站式，无入站端口'},
]


EXTERNAL_NODES = [
    {'id': 'ext_phone', 'label': '📱 手机'},
    {'id': 'ext_exchange', 'label': '🏦 交易所 API'},
    {'id': 'ext_deepseek', 'label': '☁️ DeepSeek'},
    {'id': 'ext_square', 'label': '🌐 Binance Square'},
    {'id': 'ext_review', 'label': '👤 人工评审（红线）'},
]

EDGES = [
    {'from': 'ext_phone', 'to': 'uu_remote'},
    {'from': 'uu_remote', 'to': 'opencode'},
    {'from': 'opencode', 'to': 'param_optimizer', 'label': '优选', 'style': 'dashed'},
    {'from': 'param_optimizer', 'to': 'ext_review', 'label': '结果人工确认', 'style': 'dashed'},
    {'from': 'longrun', 'to': 'param_optimizer', 'label': '长任务', 'style': 'dashed'},
    {'from': 'bstrategy', 'to': 'tradesync'},
    {'from': 'autodca', 'to': 'tradesync', 'label': 'Alpha 抄底定投'},
    {'from': 'tradesync', 'to': 'ext_exchange'},
    {'from': 'bstrategy', 'to': 'promo', 'label': '交易事件'},
    {'from': 'alphaengine', 'to': 'promo', 'label': '分析帖'},
    {'from': 'promo', 'to': 'ext_square'},
    {'from': 'promo', 'to': 'web', 'label': '内部面板'},
    {'from': 'alphaengine', 'to': 'aiservice'},
    {'from': 'bstrategy', 'to': 'aiservice'},
    {'from': 'promo', 'to': 'aiservice'},
    {'from': 'aiservice', 'to': 'ext_deepseek'},
    {'from': 'datafeed', 'to': 'alphaengine', 'label': '1d 上下文'},
    {'from': 'datafeed', 'to': 'web', 'label': 'AHR999 日线', 'style': 'dashed'},
    {'from': 'ops_kb', 'to': 'kb'},
    {'from': 'ops_health', 'to': 'dingtalk'},
    {'from': 'ops_xdigest', 'to': 'ops_aiservice', 'label': 'AI 精选', 'style': 'dashed'},
    {'from': 'ops_aiservice', 'to': 'ext_deepseek'},
]


def build_mermaid() -> str:
    """由 LAYERS/EXTERNAL_NODES/EDGES 生成 Mermaid 流程图源码。"""
    lines = [
        '%%{init: {"flowchart": {"curve": "basis", "nodeSpacing": 30, "rankSpacing": 55, "useMaxWidth": false}}}%%',
        'flowchart TB',
        '    subgraph EXT["外部系统"]',
    ]
    for node in EXTERNAL_NODES:
        lines.append(f'        {node["id"]}(["{node["label"]}"])')
    lines.append('    end')
    for layer in LAYERS:
        lines.append(f'    subgraph {layer["id"]}["{layer["title"]}"]')
        for node in layer.get('nodes') or []:
            lines.append(f'        {node["id"]}["{node["name"]}"]')
        lines.append('    end')
    for edge in EDGES:
        arrow = '-.->' if edge.get('style') == 'dashed' else '-->'
        label = edge.get('label')
        if label:
            lines.append(f'    {edge["from"]} {arrow}|"{label}"| {edge["to"]}')
        else:
            lines.append(f'    {edge["from"]} {arrow} {edge["to"]}')
    lines.extend([
        '    classDef live fill:#dcfce7,stroke:#16a34a,color:#14532d;',
        '    classDef research fill:#dbeafe,stroke:#2563eb,color:#1e3a8a;',
        '    classDef idle fill:#e5e7eb,stroke:#6b7280,color:#374151;',
        '    classDef paused fill:#fef3c7,stroke:#d97706,color:#92400e;',
        '    classDef planned fill:#f3e8ff,stroke:#9333ea,color:#6b21a8,stroke-dasharray:5 5;',
        '    classDef retired fill:#e2e8f0,stroke:#475569,color:#334155,opacity:0.6;',
        '    classDef ext fill:#f1f5f9,stroke:#94a3b8,color:#475569;',
    ])
    grouped: dict[str, list[str]] = {}
    for node in EXTERNAL_NODES:
        grouped.setdefault('ext', []).append(node['id'])
    for layer in LAYERS:
        for node in layer.get('nodes') or []:
            grouped.setdefault(node.get('status'), []).append(node['id'])
    for status, ids in grouped.items():
        if status in STATUS_LABELS:
            lines.append(f'    class {",".join(ids)} {status};')
    ext_ids = ','.join(node['id'] for node in EXTERNAL_NODES)
    lines.append(f'    class {ext_ids} ext;')
    return '\n'.join(lines)


def validate() -> list[str]:
    """数据完整性校验；返回问题列表（空 = OK）。供测试与页面自检使用。"""
    problems: list[str] = []
    seen: set[str] = set()
    for layer in LAYERS:
        for node in layer.get('nodes') or []:
            node_id = str(node.get('id') or '')
            if not node_id:
                problems.append(f"layer {layer.get('id')}: 节点缺少 id")
                continue
            if node_id in seen:
                problems.append(f'节点 id 重复: {node_id}')
            seen.add(node_id)
            if node.get('status') not in STATUS_LABELS:
                problems.append(f'节点 {node_id} 状态非法: {node.get("status")!r}')
    for flow in FLOWS:
        if flow.get('status') not in STATUS_LABELS:
            problems.append(f"流水线 {flow.get('id')} 状态非法: {flow.get('status')!r}")
        if not flow.get('path'):
            problems.append(f"流水线 {flow.get('id')} 缺少 path")
    known = seen | {node['id'] for node in EXTERNAL_NODES}
    for edge in EDGES:
        for side in ('from', 'to'):
            if edge.get(side) not in known:
                problems.append(
                    f"链路边 {edge.get('from')}->{edge.get('to')} 引用了未知节点: {edge.get(side)!r}")
    return problems


def view_model() -> dict:
    """模板渲染视图模型：层/管线/状态统计/标签。"""
    counter: Counter = Counter()
    for layer in LAYERS:
        for node in layer.get('nodes') or []:
            counter[node.get('status')] += 1
    return {
        'schema_version': SCHEMA_VERSION,
        'updated_at': UPDATED_AT,
        'status_labels': STATUS_LABELS,
        'layers': LAYERS,
        'flows': FLOWS,
        'mermaid': build_mermaid(),
        'counts': [
            {'key': key, 'label': STATUS_LABELS[key], 'count': counter.get(key, 0)}
            for key in STATUS_LABELS
            if counter.get(key, 0)
        ],
        'total_nodes': sum(counter.values()),
    }
