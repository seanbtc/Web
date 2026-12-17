import importlib
import hmac
import os

SOCKETIO_ASYNC_MODE = 'threading'
eventlet = None
# eventlet 的绿色 DNS 在部分服务器环境会导致出站 HTTPS 解析超时（价格无法更新），
# 可设置 WEB_DISABLE_EVENTLET=1 强制使用 threading 模式。
_disable_eventlet = str(os.getenv('WEB_DISABLE_EVENTLET', '') or '').strip().lower() in ('1', 'true', 'yes', 'on')
if not _disable_eventlet:
    try:
        eventlet = importlib.import_module('eventlet')
        eventlet.monkey_patch()
        SOCKETIO_ASYNC_MODE = 'eventlet'
    except ImportError:
        pass

from flask import Flask, render_template, jsonify, request, send_from_directory, send_file, Blueprint, redirect, session, url_for, abort
import json
import hashlib
import secrets
import re
import mimetypes
import gzip
import csv
import subprocess
import requests
import logging
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from functools import wraps
import threading
import time
from flask_socketio import SocketIO

_WORKSPACE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, _WORKSPACE_ROOT)

from commons.ahr999 import fetch_ahr999, fetch_daily_klines

# 确保数据目录存在
data_dir = os.path.join(os.path.dirname(__file__), 'data')
if not os.path.exists(data_dir):
    os.makedirs(data_dir)

# 博客（Hexo 迁移，2026-10-19）：内容位于 blog/ 目录（posts/*.md 与 assets/<slug>/*），
# 公开访问（登录门禁对 /blog 前缀豁免，见 enforce_login_guard）；渲染依赖 Markdown + Pygments。
blog_dir = os.path.join(os.path.dirname(__file__), 'blog')

try:
    import markdown as _markdown_module
except ImportError:  # 缺依赖不拖垮其余功能：仅博客详情页报错（部署须安装 requirements.txt）
    _markdown_module = None

BLOG_PAGE_SIZE = 20
_blog_index_cache = {'key': None, 'posts': []}

# AlphaEngine 只读状态文件：默认与 Web 位于同一项目根目录，也可由服务器环境变量覆盖。
_alpha_engine_state_file = os.getenv('ALPHA_ENGINE_STATE_FILE', '').strip()
if _alpha_engine_state_file:
    alpha_engine_state_file = (
        _alpha_engine_state_file
        if os.path.isabs(_alpha_engine_state_file)
        else os.path.abspath(os.path.join(os.path.dirname(__file__), _alpha_engine_state_file))
    )
else:
    alpha_engine_state_file = os.path.abspath(os.path.join(
        os.path.dirname(__file__), '..', 'AlphaEngine', 'data', 'state.json'
    ))

# AHR999 独立估值指数：仅展示，不参与 AlphaEngine / 交易决策。
# 日线只需每天更新一次；计算与取数实现统一在 commons/ahr999.py（AutoDCA 共用）。
AHR999_REFRESH_SECONDS = 24 * 60 * 60
AHR999_RETRY_SECONDS = 900
AHR999_DAILY_REFRESH_UTC_MINUTE = 5
_ahr999_last_good = None


ALPHA_ENGINE_VALUATION_LABELS = (
    '极端投降', '深度低估', '低估', '偏低估', '中性偏下',
    '中性偏上', '偏贵', '高估', '极度高估', '泡沫/狂热')

ALPHA_ENGINE_VALUATION_UNAVAILABLE = '未评估'

# 加密恐惧与贪婪指数：Alternative.me 综合指数（0=极度恐惧，100=极度贪婪）。
# 成分与权重：波动率 25%、市场动量/成交量 25%、社媒 15%、调查 15%、
# BTC  dominance 10%、Google Trends 10%。官方按日发布，无法仅用 OHLCV 精确复算。
FEAR_GREED_API_URL = os.getenv(
    'FEAR_GREED_API_URL', 'https://api.alternative.me/fng/?limit=1&format=json')
FEAR_GREED_REFRESH_SECONDS = int(os.getenv('FEAR_GREED_REFRESH_SECONDS') or 3600)
FEAR_GREED_RETRY_SECONDS = 300
FEAR_GREED_CACHE_FILE = os.getenv('FEAR_GREED_CACHE_FILE') or os.path.abspath(os.path.join(
    os.path.dirname(__file__), '..', 'KlinesData', 'FACTORS', 'raw', 'fear_greed.csv.gz'))
FEAR_GREED_MARGIN_STATE_FILE = os.getenv('MARGIN_STATE_FILE') or os.path.abspath(os.path.join(
    os.path.dirname(__file__), '..', 'logs', 'margin_monitor.json'))
_FEAR_GREED_CACHE = {'ts': 0.0, 'data': None}
_FEAR_GREED_LOCK = threading.Lock()
FEAR_GREED_LABELS = {
    'extreme fear': '极度恐惧',
    'fear': '恐惧',
    'neutral': '中性',
    'greed': '贪婪',
    'extreme greed': '极度贪婪',
}


def fear_greed_label(value, classification=None):
    """中文标签；优先官方 classification，缺失时按 0–100 分段回退。"""
    raw = str(classification or '').strip().lower()
    if raw in FEAR_GREED_LABELS:
        return FEAR_GREED_LABELS[raw]
    try:
        value = float(value)
    except (TypeError, ValueError):
        return '—'
    if value <= 24:
        return '极度恐惧'
    if value <= 44:
        return '恐惧'
    if value <= 55:
        return '中性'
    if value <= 75:
        return '贪婪'
    return '极度贪婪'


def fear_greed_css_class(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 'fng-flat'
    if value <= 24:
        return 'fng-extreme-fear'
    if value <= 44:
        return 'fng-fear'
    if value <= 55:
        return 'fng-neutral'
    if value <= 75:
        return 'fng-greed'
    return 'fng-extreme-greed'


def _fear_greed_from_margin_state():
    try:
        with open(FEAR_GREED_MARGIN_STATE_FILE, 'r', encoding='utf-8') as handle:
            state = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    report = state.get('last_report') if isinstance(state, dict) else None
    sentiment = (report or {}).get('sentiment') if isinstance(report, dict) else None
    if not isinstance(sentiment, dict):
        return None
    value = sentiment.get('value')
    try:
        value = int(float(value))
    except (TypeError, ValueError):
        return None
    if not (0 <= value <= 100):
        return None
    return {
        'value': value,
        'label': fear_greed_label(value, sentiment.get('classification')),
        'classification': sentiment.get('classification') or '',
        'as_of': sentiment.get('as_of') or '',
        'source': sentiment.get('source') or 'margin_monitor',
        'stale': True,
    }


def _fear_greed_from_cache_file():
    try:
        with gzip.open(FEAR_GREED_CACHE_FILE, 'rt', encoding='utf-8') as handle:
            rows = list(csv.DictReader(handle))
    except (OSError, ValueError, TypeError):
        return None
    if not rows:
        return None
    last = rows[-1]
    raw_value = (last.get('fng') or last.get('value') or last.get('fear_greed')
                 or last.get('index'))
    try:
        value = int(float(raw_value))
    except (TypeError, ValueError):
        return None
    if not (0 <= value <= 100):
        return None
    as_of = str(last.get('timestamp') or last.get('date') or '')
    return {
        'value': value,
        'label': fear_greed_label(value),
        'classification': '',
        'as_of': as_of[:10],
        'source': 'local_cache',
        'stale': True,
    }


def load_fear_greed(force=False, fetcher=None):
    """读取加密恐惧与贪婪指数（只读）。

    - 优先 Alternative.me 官方日更 API；
    - 失败时回退到 margin_monitor 状态或本地 fear_greed.csv.gz；
    - 1 小时缓存，回退值 5 分钟后重试；
    - 不在页面请求路径上抛异常。
    """
    now = time.time()
    cached = _FEAR_GREED_CACHE.get('data')
    cache_age = now - _FEAR_GREED_CACHE.get('ts', 0)
    cache_ttl = (FEAR_GREED_REFRESH_SECONDS if cached
                 else FEAR_GREED_RETRY_SECONDS)
    if not force and cache_age < cache_ttl:
        return cached
    with _FEAR_GREED_LOCK:
        now = time.time()
        cached = _FEAR_GREED_CACHE.get('data')
        age = now - _FEAR_GREED_CACHE.get('ts', 0)
        ttl = FEAR_GREED_RETRY_SECONDS if not cached else (
            FEAR_GREED_RETRY_SECONDS if cached.get('stale') else FEAR_GREED_REFRESH_SECONDS)
        if not force and age < ttl:
            return cached

        data = None
        try:
            response = (fetcher or requests.get)(FEAR_GREED_API_URL, timeout=4)
            response.raise_for_status()
            payload = response.json()
            item = (payload.get('data') or [{}])[0] if isinstance(payload, dict) else {}
            value = int(float(item.get('value')))
            if not (0 <= value <= 100):
                raise ValueError('F&G 数值越界')
            timestamp = item.get('timestamp')
            as_of = ''
            try:
                as_of = datetime.fromtimestamp(int(float(timestamp)), timezone.utc).strftime('%Y-%m-%d')
            except (TypeError, ValueError, OSError):
                as_of = ''
            data = {
                'value': value,
                'label': fear_greed_label(value, item.get('value_classification')),
                'classification': str(item.get('value_classification') or ''),
                'as_of': as_of,
                'source': 'alternative.me',
                'stale': False,
            }
        except Exception as exc:  # noqa: BLE001 - 展示数据失败不得影响看板
            print(f"[Web] F&G 获取失败: {type(exc).__name__}: {exc}")
            data = _fear_greed_from_margin_state() or _fear_greed_from_cache_file()

        if data is not None:
            data['css_class'] = fear_greed_css_class(data.get('value'))
        _FEAR_GREED_CACHE['data'] = data
        _FEAR_GREED_CACHE['ts'] = time.time()
        return data


def load_alpha_engine_valuation():
    """只读 AlphaEngine 的 0–1 市场估值 (state.valuation), 不修改其状态文件。

    返回 {value, label, confidence, updated_at} 或 None (未评估/非法/不可读)。
    估值非法 (非数值/越界) 时返回 None —— 前端显示"未评估"而不是 0。
    """
    try:
        with open(alpha_engine_state_file, 'r', encoding='utf-8') as state_file:
            state_data = json.load(state_file)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(state_data, dict):
        return None
    valuation = state_data.get('valuation')
    if not isinstance(valuation, dict):
        return None
    current = valuation.get('current')
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        return None
    value = float(current)
    if not (0.0 <= value <= 1.0):
        return None
    label = str(valuation.get('label') or '').strip()
    if label not in ALPHA_ENGINE_VALUATION_LABELS:
        label = valuation_band_label(value)
    return {
        'value': round(value, 4),
        'label': label,
        'confidence': str(valuation.get('confidence') or '').strip(),
        'updated_at': str(valuation.get('updated_at') or '').strip(),
    }


def valuation_band_label(value):
    """0–1 估值 → 10 档状态 (与 AlphaEngine 口径一致, 左闭右开)。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ALPHA_ENGINE_VALUATION_UNAVAILABLE
    for index, label in enumerate(ALPHA_ENGINE_VALUATION_LABELS):
        upper = (index + 1) / 10
        if number < upper or index == len(ALPHA_ENGINE_VALUATION_LABELS) - 1:
            return label
    return ALPHA_ENGINE_VALUATION_LABELS[-1]


def load_alpha_engine_ma():
    """只读 AlphaEngine 状态文件中的 K 线趋势摘要 (state["ma"])。

    容错: 文件缺失 / 无 ma / 字段类型异常 → None, 不抛错。
    """
    try:
        with open(alpha_engine_state_file, 'r', encoding='utf-8') as state_file:
            state_data = json.load(state_file)
        ma_data = state_data.get('ma') if isinstance(state_data, dict) else None
        if not isinstance(ma_data, dict):
            return None
        available = ma_data.get('available')
        zone = ma_data.get('zone')
        as_of = ma_data.get('as_of')
        if available is not None and not isinstance(available, bool):
            return None
        if zone is not None and not isinstance(zone, str):
            return None
        if as_of is not None and not isinstance(as_of, str):
            return None
        return {
            'available': bool(available),
            'zone': zone or None,
            'as_of': as_of or None,
        }
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def alpha_engine_ma_signature(ma):
    """K 线趋势变化指纹 (available/zone/as_of 任一变化即算变化); 非 dict → None。"""
    if not isinstance(ma, dict):
        return None
    return (bool(ma.get('available')), ma.get('zone'), ma.get('as_of'))


def alpha_engine_valuation_signature(valuation):
    """估值变化指纹 (值/档位/置信/更新时间任一变化即算变化); 非 dict → None。"""
    if not isinstance(valuation, dict):
        return None
    return (round(float(valuation.get('value')), 4), valuation.get('label'),
            valuation.get('confidence'), valuation.get('updated_at'))


def alpha_engine_update_changed(market_data, new_valuation, new_ma):
    """估值 / K 线趋势 任一变化 → 需要推送前端。"""
    if not isinstance(market_data, dict):
        return True
    if (alpha_engine_valuation_signature(market_data.get('alpha_engine_valuation'))
            != alpha_engine_valuation_signature(new_valuation)):
        return True
    return (alpha_engine_ma_signature(market_data.get('alpha_engine_ma'))
            != alpha_engine_ma_signature(new_ma))


def _fetch_ahr999_bars():
    """取 BTCUSDT 日线：Binance 现货优先 → DataFeed → Binance 合约回退。

    实现已统一到 ``commons.ahr999.fetch_daily_klines``（AutoDCA 共用）。
    返回 (bars, source, source_stale)；失败返回 ([], '', False)。
    """
    return fetch_daily_klines()


def _seconds_until_next_ahr999_refresh(now: datetime | None = None) -> float:
    """返回距离下一个 UTC 00:05 的秒数（日线收盘后留 5 分钟缓冲）。"""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    next_run = current.replace(
        hour=0, minute=AHR999_DAILY_REFRESH_UTC_MINUTE, second=0, microsecond=0,
    )
    if next_run <= current:
        next_run += timedelta(days=1)
    return max(1.0, (next_run - current).total_seconds())


def refresh_ahr999():
    """刷新 AHR999；失败时保留上次成功值并标记 stale。"""
    global _ahr999_last_good
    now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + 'Z'
    try:
        result = fetch_ahr999()
    except Exception as exc:  # 公共实现已捕获网络异常，这里兜底避免拖垮看板线程
        result = {'available': False, 'error': f'{type(exc).__name__}: {exc}'}
    result['updated_at'] = now_iso
    if result.get('available'):
        _ahr999_last_good = result
        return result
    print(f"[Web] AHR999 不可用: {result.get('error')}")

    if _ahr999_last_good:
        fallback = dict(_ahr999_last_good)
        fallback['stale'] = True
        fallback['error'] = '刷新失败，显示上次成功值'
        fallback['updated_at'] = now_iso
        return fallback
    return {
        'available': False,
        'error': 'AHR999 数据不可用',
        'source': result.get('source') or '',
        'updated_at': now_iso,
    }


# Promo 发帖数据只通过 HTTP 推送进入 Web (POST /api/update_post_feed),
# Web 不再直读 Promo 项目文件。

# 帖子类型中文标签
POST_TYPE_LABELS = {
    'launch': '启动',
    'regime_switch': '牛熊切换',
    'open_position': '开仓',
    'close_position': '平仓',
    'cycle_summary': '周期总结',
    'milestone': '里程碑',
    'weekly_report': '周报',
    'ai_regime_update': 'AI市场判断',
    'alphaengine': 'Alpha分析',
    'hot_content': '热点内容',
}
POST_FEED_PAGE_SIZE = 20

# 过滤掉的发帖类型 (如热点内容, 不展示不加载)
POST_TYPE_EXCLUDED = {'hot_content', 'hot'}


def _parse_post_timestamp(value):
    """解析发帖时间戳为可比较的 UTC datetime。

    兼容多种格式: Z / +08:00 / +00:00 / 无时区 / 带毫秒。
    解析失败返回 None (调用方回退字符串排序)。
    """
    raw_value = str(value or '').strip()
    if not raw_value:
        return None

    # 规范化: Z 结尾 → +00:00 (fromisoformat 在旧版本不支持 Z)
    text = raw_value
    if text.endswith('Z') or text.endswith('z'):
        text = text[:-1] + '+00:00'

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        # 尝试常见格式
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None

    # 无时区 → 视为 UTC
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return parsed


def _post_sort_key(post):
    """发帖记录排序 key: 真实时间优先, 无法解析时回退字符串。"""
    dt = _parse_post_timestamp(post.get('timestamp'))
    if dt is not None:
        return (0, dt.timestamp())
    return (1, str(post.get('timestamp') or ''))


def _normalize_post_record(record, source):
    """把 Promo 归档记录 / AlphaEngine 桥记录规范化为前端展示结构。

    热点内容 (hot_content) 等被排除的类型直接返回 None, 不加载不展示。
    """
    if not isinstance(record, dict):
        return None
    post_type = str(record.get('post_type') or record.get('type') or 'alphaengine').strip()
    if post_type.lower() in POST_TYPE_EXCLUDED:
        return None
    timestamp = str(record.get('timestamp') or record.get('ts') or '').strip()
    content = str(record.get('content') or '').strip()
    if not content:
        return None
    label = str(record.get('label') or '').strip()
    platform = str(record.get('platform') or 'alpha_engine').strip()
    extra = record.get('extra') if isinstance(record.get('extra'), dict) else {}
    return {
        'timestamp': timestamp,
        'date': str(record.get('date') or '')[:10],
        'post_type': post_type,
        'type_label': POST_TYPE_LABELS.get(post_type, post_type),
        'label': label,
        'content': content,
        'platform': platform,
        'success': bool(record.get('success', True)),
        'post_id': str(record.get('post_id') or '').strip(),
        'post_url': str(record.get('post_url') or '').strip(),
        'alpha': extra.get('alpha'),
        'regime': extra.get('new_regime') or extra.get('cycle') or '',
        'source': source,
    }


def load_promo_posts(limit=200):
    """加载发帖数据 (只读本地 data/post_feed.json, 由 Promo/AlphaEngine 通过 HTTP 推送维护)。

    文件不存在或为空时返回空列表; Web 不再回退读取 Promo 项目文件。
    """
    local_file = os.path.join(data_dir, 'post_feed.json')
    if os.path.exists(local_file):
        try:
            with open(local_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, list):
                posts = []
                for record in data:
                    item = _normalize_post_record(record, record.get('source', 'promo') if isinstance(record, dict) else 'promo')
                    if item:
                        posts.append(item)
                posts.sort(key=_post_sort_key)
                if limit is not None and len(posts) > limit:
                    posts = posts[-limit:]
                return posts
        except (OSError, json.JSONDecodeError) as exc:
            print(f'[发帖] 读取本地发帖数据失败: {exc}')
    return []


def save_post_feed(posts):
    """保存发帖数据到本地 data/post_feed.json (用户可手动编辑管理)。"""
    file_path = os.path.join(data_dir, 'post_feed.json')
    _save_json_if_changed(file_path, posts, '发帖动态')


def _post_feed_payload(posts, limit=POST_FEED_PAGE_SIZE):
    posts = posts if isinstance(posts, list) else []
    page = posts[-limit:] if limit > 0 else []
    return {
        'post_feed': page,
        'post_feed_total': len(posts),
        'post_feed_has_more': len(posts) > len(page),
    }

def _env_int(name, default):
    """Read a positive integer environment variable with fallback."""
    raw = os.getenv(name, '')
    try:
        value = int(raw)
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    return default


app = Flask(__name__)
# 会话签名密钥: 优先 WEB_SESSION_SECRET; 未配置则每次启动随机生成(重启后会话失效)。
_SESSION_SECRET_FROM_ENV = bool(str(os.getenv('WEB_SESSION_SECRET', '') or '').strip())
app.config['SECRET_KEY'] = (
    str(os.getenv('WEB_SESSION_SECRET', '') or '').strip() or secrets.token_hex(32)
)
# 会话有效期(小时), 默认 168 = 7 天
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=_env_int('WEB_SESSION_HOURS', 168))
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# 添加 CORS 支持
@app.after_request
def after_request(response):
    response.headers.add('Access-Control-Allow-Origin', '*')
    response.headers.add('Access-Control-Allow-Headers', 'Content-Type,Authorization')
    response.headers.add('Access-Control-Allow-Methods', 'GET,PUT,POST,DELETE,OPTIONS')
    return response
socketio = SocketIO(app, cors_allowed_origins='*', async_mode=SOCKETIO_ASYNC_MODE)


# ---------------------------------------------------------------------------
# whatif 推演面板（挂载到 /whatif/）
# 复用 whatif/dashboard/parser.py（只读 Markdown → JSON），支持热更新：
# 修改 whatif 项目里的 Markdown 后，无需重启此服务即可生效。
# 环境变量 WHATIF_DASHBOARD 指定 whatif/dashboard 目录；未设置时按常见部署
# 位置自动探测（Web 同级/上级的 whatif/dashboard、/opt、/srv 等）。
# ---------------------------------------------------------------------------
def _find_whatif_dashboard():
    env = os.path.expanduser(str(os.getenv('WHATIF_DASHBOARD', '') or '').strip())
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, 'whatif', 'dashboard'),
        os.path.join(os.path.dirname(here), 'whatif', 'dashboard'),
        os.path.join(os.path.dirname(os.path.dirname(here)), 'whatif', 'dashboard'),
        '/opt/whatif/dashboard',
        '/srv/whatif/dashboard',
        '/Users/xy/Developer/whatif/dashboard',
    ]
    for path in candidates:
        if os.path.isfile(os.path.join(path, 'parser.py')) and os.path.isdir(os.path.join(path, 'static')):
            return path
    return candidates[-1]


_WHATIF_DASHBOARD = _find_whatif_dashboard()
_WHATIF_STATIC = os.path.join(_WHATIF_DASHBOARD, 'static')

try:  # 可选依赖：缺 whatif 目录时不拖垮主应用
    import importlib.util

    _spec = importlib.util.spec_from_file_location(
        'whatif_dashboard_parser',
        os.path.join(_WHATIF_DASHBOARD, 'parser.py'),
    )
    whatif_parser = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(whatif_parser)

    from werkzeug.utils import secure_filename

    whatif_bp = Blueprint('whatif', __name__, url_prefix='/whatif')

    @whatif_bp.route('/')
    def whatif_index():
        with open(os.path.join(_WHATIF_STATIC, 'index.html'), encoding='utf-8') as fh:
            return fh.read()

    @whatif_bp.route('/static/<path:filename>')
    def whatif_static(filename):
        return send_from_directory(_WHATIF_STATIC, secure_filename(filename))

    @whatif_bp.route('/api/workspace')
    def whatif_workspace():
        return jsonify(whatif_parser.list_projects())

    @whatif_bp.route('/api/project/<slug>')
    def whatif_project(slug):
        try:
            return jsonify(whatif_parser.parse_project(slug))
        except FileNotFoundError:
            return jsonify({'error': 'project not found'}), 404
        except ValueError:
            return jsonify({'error': 'invalid project'}), 400

    @whatif_bp.route('/api/project/<slug>/file')
    def whatif_file(slug):
        rel = request.args.get('path', '')
        try:
            content = whatif_parser.read_project_file(slug, rel)
        except ValueError:
            return jsonify({'error': 'invalid file'}), 400
        except FileNotFoundError:
            return jsonify({'error': 'file not found'}), 404
        return jsonify({'path': rel, 'content': content})

    @whatif_bp.route('/api/project/<slug>/asset')
    def whatif_asset(slug):
        rel = request.args.get('path', '')
        try:
            target = whatif_parser.resolve_project_asset(slug, rel)
        except ValueError:
            return jsonify({'error': 'invalid asset'}), 400
        except FileNotFoundError:
            return jsonify({'error': 'asset not found'}), 404
        ctype = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
        return send_file(str(target), mimetype=ctype)

    app.register_blueprint(whatif_bp)
    print('[Web] whatif 推演面板已挂载到 /whatif/ (WHATIF_DASHBOARD=%s)' % _WHATIF_DASHBOARD)
except Exception as exc:  # noqa: BLE001
    print('[Web] whatif 推演面板挂载失败（不影响主站）: %s' % exc)
    print('[Web] 请设置环境变量 WHATIF_DASHBOARD 指向 whatif/dashboard 目录')


# ---------------------------------------------------------------------------
# POST 接口鉴权: 设置环境变量 WEB_API_TOKEN 后强制校验写接口;
# 未设置时保持旧行为(无鉴权)。只读 GET 接口不受影响。
# 支持三种携带方式: Authorization: Bearer <token> / X-Webhook-Token / ?token=
# ---------------------------------------------------------------------------
def _extract_api_token():
    auth = str(request.headers.get('Authorization') or '').strip()
    if auth.lower().startswith('bearer '):
        return auth[7:].strip()
    header_token = str(request.headers.get('X-Webhook-Token') or '').strip()
    if header_token:
        return header_token
    return str(request.args.get('token') or '').strip()


def require_api_token(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        expected = str(os.getenv('WEB_API_TOKEN', '') or '').strip()
        if expected and not hmac.compare_digest(_extract_api_token(), expected):
            return jsonify({'status': 'error', 'message': 'unauthorized'}), 401
        return view(*args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# whatif 热更新：
#   POST /api/update_whatif        本地/agent 调用（Bearer WEB_API_TOKEN）
#   POST /api/update_whatif_github GitHub webhook（X-Hub-Signature-256）
# 服务器上执行 git pull --ff-only；/whatif/ 刷新即可看到新内容。
# ---------------------------------------------------------------------------
def _whatif_pull():
    workspace = os.path.dirname(os.path.abspath(_WHATIF_DASHBOARD))
    if not os.path.isdir(os.path.join(workspace, '.git')):
        return jsonify({'status': 'error', 'message': 'whatif workspace is not a git repo'}), 400
    try:
        before = subprocess.check_output(
            ['git', '-C', workspace, 'rev-parse', 'HEAD'],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return jsonify({'status': 'error', 'message': 'git not available'}), 500
    try:
        result = subprocess.run(
            ['git', '-C', workspace, 'pull', '--ff-only'],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        return jsonify({'status': 'error', 'message': 'git pull timed out'}), 504
    if result.returncode != 0:
        return jsonify({
            'status': 'error',
            'message': 'git pull failed',
            'stderr': (result.stderr or '').strip()[:500],
        }), 500
    after = subprocess.check_output(
        ['git', '-C', workspace, 'rev-parse', 'HEAD'],
        text=True, stderr=subprocess.DEVNULL,
    ).strip()
    # Web 以 root 运行时，git pull 产生的新文件会归 root；chown 回工作区属主，
    # 避免 ubuntu 后续无法编辑/拉取。
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        try:
            st = os.stat(workspace)
            subprocess.run(
                ['chown', '-R', f'{st.st_uid}:{st.st_gid}', workspace],
                check=False, capture_output=True,
            )
        except OSError:
            pass
    return jsonify({
        'status': 'ok',
        'before': before,
        'after': after,
        'changed': before != after,
    })


@app.route('/api/update_whatif', methods=['POST'])
@require_api_token
def update_whatif():
    if not str(os.getenv('WEB_API_TOKEN', '') or '').strip():
        return jsonify({'status': 'error', 'message': 'WEB_API_TOKEN not configured'}), 403
    return _whatif_pull()


@app.route('/api/update_whatif_github', methods=['POST'])
def update_whatif_github():
    secret = str(os.getenv('WHATIF_WEBHOOK_SECRET', '') or '').strip()
    if not secret:
        return jsonify({'status': 'error', 'message': 'WHATIF_WEBHOOK_SECRET not configured'}), 403
    signature = request.headers.get('X-Hub-Signature-256', '')
    body = request.get_data()
    expected = 'sha256=' + hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return jsonify({'status': 'error', 'message': 'invalid signature'}), 401
    event = request.headers.get('X-GitHub-Event', '')
    if event == 'ping':
        return jsonify({'status': 'ok', 'message': 'pong'})
    if event != 'push':
        return jsonify({'status': 'ignored', 'event': event}), 202
    payload = request.get_json(silent=True) or {}
    if payload.get('ref') != 'refs/heads/main':
        return jsonify({'status': 'ignored', 'ref': payload.get('ref')}), 202
    return _whatif_pull()


# ---------------------------------------------------------------------------
# 登录门禁: 配置 WEB_LOGIN_PASSWORD 或 WEB_LOGIN_PASSWORD_SHA256 后启用;
# 未配置密码时保持旧行为(开放访问), 部署时必须配置。
# 凭据与开关在每次请求时读取环境变量, 便于测试与无需改代码的热调整。
# ---------------------------------------------------------------------------
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 60
_login_failures = {}
_login_failures_lock = threading.Lock()


def _valid_sha256(value):
    return len(value) == 64 and all(ch in '0123456789abcdef' for ch in value)


def _get_login_credentials():
    """返回 (username, plain_password, sha256_hex)。SHA256 优先且需为合法十六进制。"""
    username = str(os.getenv('WEB_LOGIN_USERNAME', '') or '').strip() or 'admin'
    plain_password = str(os.getenv('WEB_LOGIN_PASSWORD', '') or '')
    sha256_hex = str(os.getenv('WEB_LOGIN_PASSWORD_SHA256', '') or '').strip().lower()
    if sha256_hex and not _valid_sha256(sha256_hex):
        sha256_hex = ''
    return username, plain_password, sha256_hex


def _invalid_sha256_configured():
    """WEB_LOGIN_PASSWORD_SHA256 已配置但不是 64 位十六进制。"""
    raw = str(os.getenv('WEB_LOGIN_PASSWORD_SHA256', '') or '').strip().lower()
    return bool(raw) and not _valid_sha256(raw)


def _login_enabled():
    _, plain_password, sha256_hex = _get_login_credentials()
    return bool(plain_password or sha256_hex)


def _check_login_credentials(username, password):
    expected_username, plain_password, sha256_hex = _get_login_credentials()
    username_ok = hmac.compare_digest(
        str(username or '').encode('utf-8'), expected_username.encode('utf-8')
    )
    if sha256_hex:
        password_digest = hashlib.sha256(str(password or '').encode('utf-8')).hexdigest()
        password_ok = hmac.compare_digest(password_digest, sha256_hex)
    else:
        password_ok = hmac.compare_digest(
            str(password or '').encode('utf-8'), plain_password.encode('utf-8')
        )
    return username_ok and password_ok


def _safe_next_path(target):
    """只允许站内相对路径作为登录后回跳地址, 防止开放重定向。"""
    path = str(target or '').strip()
    # 控制字符(含 \t \r \n \x00 与 DEL)可被响应头/浏览器规范化成外站目标, 一律拒绝
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path):
        return ''
    if not path.startswith('/') or path.startswith('//') or path.startswith('/\\'):
        return ''
    if '\\' in path:
        return ''
    return path


def _client_ip():
    return str(request.remote_addr or 'unknown')


def _login_lock_remaining(ip):
    with _login_failures_lock:
        entry = _login_failures.get(ip)
        if not entry:
            return 0.0
        remaining = float(entry.get('locked_until', 0.0)) - time.time()
        if remaining > 0:
            return remaining
        if int(entry.get('count', 0)) >= LOGIN_MAX_FAILURES:
            _login_failures.pop(ip, None)
        return 0.0


def _record_login_failure(ip):
    with _login_failures_lock:
        now = time.time()
        for stale_ip in [
            key for key, value in _login_failures.items()
            if key != ip and float(value.get('seen', now)) < now - 3600
        ]:
            _login_failures.pop(stale_ip, None)
        entry = _login_failures.setdefault(ip, {'count': 0, 'locked_until': 0.0})
        entry['count'] = int(entry.get('count', 0)) + 1
        entry['seen'] = now
        if entry['count'] >= LOGIN_MAX_FAILURES:
            entry['locked_until'] = now + LOGIN_LOCK_SECONDS
            return True
        return False


def _clear_login_failures(ip):
    with _login_failures_lock:
        _login_failures.pop(ip, None)


@app.before_request
def enforce_login_guard():
    """登录门禁守卫: 放行白名单/写接口/已登录, 其余读接口 401、页面 302 到 /login。"""
    if request.method == 'OPTIONS':
        return None

    path = request.path or '/'
    if path in ('/login', '/logout', '/health') or path.startswith('/static/'):
        return None
    # 公开博客：仅豁免 /blog 前缀（精确边界，/blogfoo 等不受影响）
    if path == '/blog' or path.startswith('/blog/'):
        return None
    # 写接口保持各自 @require_api_token 原有鉴权, 不受登录门禁影响
    if path.startswith('/api/update_') or path == '/api/add_top_bottom_trade':
        return None
    if not _login_enabled():
        return None
    if session.get('auth') is True:
        return None

    if path.startswith('/api/'):
        return jsonify({'status': 'error', 'message': 'login required'}), 401
    # whatif 面板的 API 也返回 JSON 401，避免前端 fetch 收到登录页 HTML
    if path.startswith('/whatif/api/'):
        return jsonify({'status': 'error', 'message': 'login required'}), 401
    if path == '/':
        return redirect(url_for('login'))
    next_path = path
    if request.query_string:
        next_path = f"{path}?{request.query_string.decode('utf-8', 'ignore')}"
    return redirect(url_for('login', next=next_path))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if not _login_enabled():
        return redirect('/')

    next_path = _safe_next_path(request.values.get('next'))
    if request.method == 'GET':
        if session.get('auth') is True:
            return redirect(next_path or '/')
        return render_template('login.html', error='', username='', next=next_path)

    username = str(request.form.get('username') or '')
    password = str(request.form.get('password') or '')
    ip = _client_ip()

    lock_seconds = _login_lock_remaining(ip)
    if lock_seconds > 0:
        return render_template(
            'login.html',
            error=f'尝试次数过多，请 {int(lock_seconds) + 1} 秒后再试',
            username=username,
            next=next_path,
        ), 429

    if _check_login_credentials(username, password):
        _clear_login_failures(ip)
        # 清空登录前会话, 防止 session fixation
        session.clear()
        session.permanent = True
        session['auth'] = True
        session['user'] = username
        return redirect(next_path or '/')

    _record_login_failure(ip)
    return render_template(
        'login.html', error='用户名或密码错误', username=username, next=next_path
    ), 401


@app.route('/logout', methods=['GET', 'POST'])
def logout():
    session.clear()
    return redirect('/login')


MAX_TRIANGLE_RECORDS = _env_int('WEB_MAX_TRIANGLE_RECORDS', 3000)
MAX_TRIANGLE_ROUNDS = _env_int('WEB_MAX_TRIANGLE_ROUNDS', 1000)
MAX_ARBITRAGE_RECORDS = _env_int('WEB_MAX_ARBITRAGE_RECORDS', 5000)
MAX_LEAD_RECORDS = _env_int('WEB_MAX_LEAD_RECORDS', 5000)
MAX_PROFIT_CURVE_POINTS = _env_int('WEB_MAX_PROFIT_CURVE_POINTS', 4000)
TRIANGLE_OPEN_TYPES = {'开仓', '加仓'}


def _trim_list_inplace(items, limit, keep='head'):
    """Trim list in place to prevent unbounded growth."""
    if not isinstance(items, list) or limit <= 0:
        return
    if len(items) <= limit:
        return
    if keep == 'tail':
        del items[:len(items) - limit]
    else:
        del items[limit:]


def _trim_profit_curve_points(total_profit_data):
    if not isinstance(total_profit_data, dict):
        return
    curve_data = total_profit_data.get('profit_curve_data')
    if not isinstance(curve_data, dict):
        return
    points = curve_data.get('data_points')
    _trim_list_inplace(points, MAX_PROFIT_CURVE_POINTS, keep='tail')


def _to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_profit_curve_date(value):
    parts = str(value or '').split('-')
    if len(parts) < 2:
        return None

    try:
        year = int(parts[0])
        month = int(parts[1])
        day = int(parts[2]) if len(parts) > 2 else 1
    except (TypeError, ValueError):
        return None

    if month < 1 or month > 12:
        return None
    if day < 1 or day > 31:
        day = 1
    return year, month, day


def _profit_curve_window_start(value):
    """返回曲线点结算值覆盖范围的窗口起点（record_key < 起点的记录视为已计入该点）。

    - 年月粒度（如 `2026-08`，月末结算值）：起点 = 次月 1 日；
    - 日粒度（如 `2026-08-23`，当日结算值）：起点 = 次日；
    - 无法判定的格式返回 None（调用方告警并跳过自动同步）。
    """
    parts = str(value or '').strip().split('-')
    if len(parts) == 2:
        date_key = _parse_profit_curve_date(value)
        if date_key is None:
            return None
        year, month = date_key[0], date_key[1]
        if month == 12:
            return year + 1, 1, 1
        return year, month + 1, 1
    if len(parts) == 3:
        date_key = _parse_profit_curve_date(value)
        if date_key is None:
            return None
        try:
            next_day = datetime(date_key[0], date_key[1], date_key[2]) + timedelta(days=1)
        except (TypeError, ValueError, OverflowError):
            return None
        return next_day.year, next_day.month, next_day.day
    return None


def _build_total_profit_summary(total_profit_data):
    summary = {
        'total_net_profit': 0.0,
        'total_margin': 0.0,
        'total_return_rate': 0.0,
        'yearly_return_rate': 0.0,
        'yearly_return_profit': 0.0,
        'total_principal': 0.0
    }

    if not isinstance(total_profit_data, dict):
        return summary

    curve_data = total_profit_data.get('profit_curve_data')
    if not isinstance(curve_data, dict):
        return summary

    raw_points = curve_data.get('data_points')
    if not isinstance(raw_points, list):
        return summary

    normalized_points = []
    for index, point in enumerate(raw_points):
        if not isinstance(point, dict):
            continue

        date_parts = _parse_profit_curve_date(point.get('date'))
        normalized_points.append({
            'year': date_parts[0] if date_parts else None,
            'sort_key': date_parts if date_parts else (9999, 12, 31),
            'index': index,
            'principal': _to_float(point.get('principal'), 0.0),
            'total_funds': _to_float(point.get('total_funds'), 0.0)
        })

    if not normalized_points:
        return summary

    normalized_points.sort(key=lambda point: (point['sort_key'], point['index']))

    last_point = normalized_points[-1]
    total_principal = last_point['principal']
    total_margin = last_point['total_funds']
    total_net_profit = total_margin - total_principal
    total_return_rate = (total_net_profit / total_principal * 100) if total_principal > 0 else 0.0

    current_year = datetime.now().year
    current_year_points = []
    baseline_point = None

    for point in normalized_points:
        point_year = point['year']
        if point_year == current_year:
            current_year_points.append(point)
        elif point_year is not None and point_year < current_year:
            baseline_point = point

    yearly_return_profit = 0.0
    yearly_return_rate = 0.0
    if current_year_points:
        yearly_start_point = baseline_point or current_year_points[0]
        yearly_end_point = current_year_points[-1]

        yearly_start_profit = yearly_start_point['total_funds'] - yearly_start_point['principal']
        yearly_end_profit = yearly_end_point['total_funds'] - yearly_end_point['principal']
        yearly_return_profit = yearly_end_profit - yearly_start_profit

        yearly_base_funds = yearly_start_point['total_funds']
        yearly_return_rate = (yearly_return_profit / yearly_base_funds * 100) if yearly_base_funds > 0 else 0.0

    summary.update({
        'total_net_profit': round(total_net_profit, 4),
        'total_margin': round(total_margin, 4),
        'total_return_rate': round(total_return_rate, 6),
        'yearly_return_rate': round(yearly_return_rate, 6),
        'yearly_return_profit': round(yearly_return_profit, 4),
        'total_principal': round(total_principal, 4)
    })
    return summary


TRIANGLE_CLOSE_TYPES = {'平仓', '止盈', '止损'}


def _sum_triangle_round_profit(round_records):
    if not isinstance(round_records, list):
        return 0.0

    total_profit = 0.0
    for record in round_records:
        if not isinstance(record, dict):
            continue
        total_profit += _to_float(record.get('pnl', record.get('profit', 0.0)), 0.0)
    return total_profit


def _extract_triangle_profit_delta(trade_data):
    if not isinstance(trade_data, dict):
        return None

    for field_name in ('realized_pnl', 'net_profit'):
        field_value = trade_data.get(field_name)
        if field_value is not None:
            return _to_float(field_value, 0.0)

    gross_pnl = trade_data.get('gross_pnl')
    if gross_pnl is not None:
        gross_pnl_value = _to_float(gross_pnl, 0.0)
        open_fee = _to_float(trade_data.get('open_fee', 0.0), 0.0)
        close_fee = _to_float(trade_data.get('close_fee', 0.0), 0.0)
        return round(gross_pnl_value - open_fee - close_fee, 4)

    trade_type = str(trade_data.get('trade_type') or '').strip()
    if trade_type not in TRIANGLE_CLOSE_TYPES and not any(keyword in trade_type for keyword in TRIANGLE_CLOSE_TYPES):
        return None

    entry_price = _to_float(trade_data.get('entry_price'), None)
    exit_price = _to_float(trade_data.get('exit_price'), None)
    quantity = _to_float(trade_data.get('quantity'), None)
    if entry_price is None or exit_price is None or quantity is None or quantity <= 0:
        return None

    side = str(trade_data.get('side') or '').strip().upper()
    if side == 'SELL':
        gross_pnl_value = (exit_price - entry_price) * quantity
    elif side == 'BUY':
        gross_pnl_value = (entry_price - exit_price) * quantity
    else:
        return None

    open_fee = _to_float(trade_data.get('open_fee', 0.0), 0.0)
    close_fee = _to_float(trade_data.get('close_fee', 0.0), 0.0)
    return round(gross_pnl_value - open_fee - close_fee, 4)


def _trade_type_matches(trade_type, keywords):
    normalized = str(trade_type or '').strip()
    if not normalized:
        return False
    if normalized in keywords:
        return True
    return any(keyword in normalized for keyword in keywords)


def _build_lead_record_key(trade_data):
    account_id = str(trade_data.get('account_id') or 'unknown').strip()
    order_id = str(trade_data.get('order_id') or '').strip()
    if order_id:
        return f'{account_id}:{order_id}'

    signal_id = str(trade_data.get('signal_id') or '').strip()
    if signal_id:
        trade_type = str(trade_data.get('trade_type') or '').strip()
        return f'{account_id}:signal:{signal_id}:{trade_type}'

    return ':'.join([
        account_id,
        str(trade_data.get('symbol') or '').strip(),
        str(trade_data.get('side') or '').strip(),
        str(trade_data.get('trade_type') or '').strip(),
        str(trade_data.get('timestamp') or '').strip(),
        f"{_to_float(trade_data.get('quantity'), 0.0):.8f}",
        f"{_to_float(trade_data.get('price'), 0.0):.8f}",
    ])


def _to_bool_flag(value):
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _format_signed_position_text(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ''
    if number > 0:
        return f'多 {number:g}'
    if number < 0:
        return f'空 {abs(number):g}'
    return '0'


NET_ADJUSTMENT_REASON_KEYWORD = '净头寸调整'
NET_ADJUSTMENT_MECHANISM = 'net_position_alignment'
NET_ADJUSTMENT_MECHANISM_LABEL = '净头寸调整执行'
NET_ADJUSTMENT_NOTE_REASON_MAX_CHARS = 120


def _is_net_adjustment_record(trade_data):
    """净头寸调整判定：新 payload mechanism 优先，显式标记与 reason 关键字兜底。"""
    mechanism = str(trade_data.get('mechanism') or '').strip().lower()
    if mechanism:
        return mechanism == NET_ADJUSTMENT_MECHANISM
    if _to_bool_flag(trade_data.get('net_adjustment')):
        return True
    reason_text = str(trade_data.get('reason') or trade_data.get('alert_message') or '')
    return NET_ADJUSTMENT_REASON_KEYWORD in reason_text


def _resolve_net_adjustment_leg_fields(trade_data):
    """读取 BStrategy 单侧载荷字段（leg_direction/leg_action/leg_reason/mechanism/mechanism_label）。

    非法/缺失值归一为空串，由调用方按历史旧字段（attribution / 执行语义）兜底。
    """
    leg_direction = str(trade_data.get('leg_direction') or '').strip().lower()
    if leg_direction not in ('long', 'short'):
        leg_direction = ''
    leg_action = str(trade_data.get('leg_action') or '').strip().lower()
    if leg_action not in ('open', 'add', 'close'):
        leg_action = ''
    return {
        'leg_direction': leg_direction,
        'leg_action': leg_action,
        'leg_reason': str(trade_data.get('leg_reason') or '').strip(),
        'mechanism': str(trade_data.get('mechanism') or '').strip().lower(),
        'mechanism_label': str(trade_data.get('mechanism_label') or '').strip(),
    }


def _resolve_decision_leg_fields(trade_data):
    """决策腿字段（decision_leg_direction/decision_leg_action）：非法/缺失归一为空串。"""
    direction = str(trade_data.get('decision_leg_direction') or '').strip().lower()
    if direction not in ('long', 'short'):
        direction = ''
    action = str(trade_data.get('decision_leg_action') or '').strip().lower()
    if action not in ('open', 'add', 'close'):
        action = ''
    return direction, action


def _describe_net_adjustment_execution(trade_data, decision_direction):
    """描述净头寸调整的“实际执行”摘要（信息可见即可，用于决策腿开/加备注）。

    优先用 attribution 净头寸前后值判定增减；缺失时按决策腿语义（多腿开仓 → 减少空头）兜底。
    """
    attribution_raw = trade_data.get('attribution')
    attribution = attribution_raw if isinstance(attribution_raw, dict) else {}
    quantity = _to_float(trade_data.get('quantity'), None)
    if quantity is None or quantity <= 0:
        quantity = _to_float(attribution.get('quantity'), None)
    quantity_text = f'{quantity:g}' if quantity is not None and quantity > 0 else ''

    before = _to_float(attribution.get('net_position_before'), None)
    after = _to_float(attribution.get('net_position_after'), None)
    if before is not None and after is not None:
        before_direction = '空头' if before < 0 else ('多头' if before > 0 else '')
        after_direction = '空头' if after < 0 else ('多头' if after > 0 else '')
        if before != 0 and after != 0 and (before > 0) != (after > 0):
            text = f'转为{after_direction}'
        elif before_direction:
            if abs(after) < abs(before):
                text = f'减少{before_direction}'
            elif abs(after) > abs(before):
                text = f'增加{before_direction}'
            else:
                text = f'维持{before_direction}'
        else:
            text = f'{after_direction}仓位' if after_direction else ''
        if text:
            return f'{text} {quantity_text}'.strip()

    actual_direction = '空头' if decision_direction == 'long' else ('多头' if decision_direction == 'short' else '')
    if actual_direction:
        return f'减少{actual_direction} {quantity_text}'.strip()

    side = str(trade_data.get('side') or '').strip().upper()
    side_text = {'BUY': '买入', 'SELL': '卖出'}.get(side, '')
    if side_text and quantity_text:
        return f'{side_text} {quantity_text}'
    return ''


def _resolve_execution_action(trade_data):
    """执行层动作 close/open/add：execution_action 优先，其次 execution_trade_type，最后回退 trade_type。"""
    action = str(trade_data.get('execution_action') or '').strip().lower()
    if action in ('close', 'open', 'add'):
        return action

    execution_trade_type = str(trade_data.get('execution_trade_type') or '').strip()
    trade_type = str(trade_data.get('trade_type') or '').strip()
    for candidate in (execution_trade_type, trade_type):
        if not candidate:
            continue
        if '加仓' in candidate or '补仓' in candidate:
            return 'add'
        return 'close' if _trade_type_matches(candidate, TRIANGLE_CLOSE_TYPES) else 'open'
    return 'open'


DISPLAY_DIRECTION_TEXT = {'long': '多头', 'short': '空头'}
DISPLAY_ACTION_TEXT = {'open': '开仓', 'add': '加仓', 'close': '平仓'}


def _display_direction_from_side(side, action):
    """普通订单展示方向：开/加 BUY→多头、SELL→空头；平 BUY→空头（平空）、SELL→多头（平多）。"""
    side = str(side or '').strip().upper()
    if side == 'BUY':
        return 'short' if action == 'close' else 'long'
    if side == 'SELL':
        return 'long' if action == 'close' else 'short'
    return ''


def _resolve_net_adjustment_display(trade_data, trade_type, reason_text):
    """订单展示派生（全部订单行）：方向在前统一文案 + 净头寸调整备注。

    徽章/方向：decision_leg_*（决策腿）优先；缺失时按执行动作 + side 派生
    （开/加：BUY→多头、SELL→空头；平：BUY→空头平仓、SELL→多头平仓）。
    统一文案：多头开仓/空头开仓/多头平仓/空头平仓/多头加仓/空头加仓。
    备注（仅净头寸调整记录）：
    - 决策腿为开/加（含机制=净头寸对齐）：备注含实际执行净额说明
      （如“净头寸调整（实际执行：减少空头 0.187）”），不呈现为新的信号开仓；
    - 平仓记录：该侧自身原因（leg_reason，如“信号平仓”）优先，机制作次要说明；
    - 字段缺失：回退执行语义备注（原因/净头寸），不再输出“归因：…”叙事。

    返回 (net_adjustment, attribution, display_trade_type, display_direction, display_note)。
    仅影响展示字段；trade_type 保持原值供开/平仓盈亏配对使用。
    """
    attribution_raw = trade_data.get('attribution')
    attribution = attribution_raw if isinstance(attribution_raw, dict) else {}
    net_adjustment = _is_net_adjustment_record(trade_data)
    side = str(trade_data.get('side') or '').strip().upper()
    action = _resolve_execution_action(trade_data)
    decision_direction, decision_action = _resolve_decision_leg_fields(trade_data)

    if decision_direction and decision_action:
        effective_direction = decision_direction
        effective_action = decision_action
    else:
        effective_direction = _display_direction_from_side(side, action)
        effective_action = action

    direction_text = DISPLAY_DIRECTION_TEXT.get(effective_direction, '')
    action_text = DISPLAY_ACTION_TEXT.get(effective_action, '')
    if direction_text and action_text:
        display_trade_type = f'{direction_text}{action_text}'
    else:
        display_trade_type = trade_type
        direction_text = ''

    if not net_adjustment:
        return False, attribution, display_trade_type, direction_text, ''

    leg_fields = _resolve_net_adjustment_leg_fields(trade_data)
    leg = leg_fields['leg_direction'] or str(attribution.get('leg') or '').strip().lower()
    leg_direction_text = {'long': '多头', 'short': '空头'}.get(leg, '')
    leg_reason = leg_fields['leg_reason']
    mechanism_label = leg_fields['mechanism_label']
    if not mechanism_label and leg_fields['mechanism'] == NET_ADJUSTMENT_MECHANISM:
        mechanism_label = NET_ADJUSTMENT_MECHANISM_LABEL

    if effective_action != 'close':
        if decision_direction and decision_action:
            execution_text = _describe_net_adjustment_execution(trade_data, decision_direction)
            display_note = (
                f'净头寸调整（实际执行：{execution_text}）'
                if execution_text
                else f'净头寸调整（{mechanism_label or NET_ADJUSTMENT_MECHANISM_LABEL}）'
            )
        else:
            aligned_direction = leg_direction_text or direction_text
            alignment_primary = f'{aligned_direction}仓位对齐' if aligned_direction else '仓位对齐'
            display_note = f'{alignment_primary}（{mechanism_label or NET_ADJUSTMENT_MECHANISM_LABEL}）'
    elif leg_reason:
        display_note = f'{leg_reason}（{mechanism_label}）' if mechanism_label else leg_reason
    elif mechanism_label:
        display_note = mechanism_label
    else:
        note_parts = []
        net_before = _format_signed_position_text(attribution.get('net_position_before'))
        net_after = _format_signed_position_text(attribution.get('net_position_after'))
        if net_before or net_after:
            note_parts.append(f'净头寸：{net_before}→{net_after}')
        if reason_text:
            note_parts.append(f'原因：{reason_text[:NET_ADJUSTMENT_NOTE_REASON_MAX_CHARS]}')
        display_note = '净头寸调整' + (f'（{"；".join(note_parts)}）' if note_parts else '')

    return True, attribution, display_trade_type, direction_text, display_note


def _normalize_lead_trade_record(trade_data):
    timestamp = str(
        trade_data.get('timestamp')
        or trade_data.get('exit_timestamp')
        or trade_data.get('entry_timestamp')
        or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    ).strip()
    trade_type = str(trade_data.get('trade_type') or '未知').strip() or '未知'
    reason_text = str(trade_data.get('reason') or trade_data.get('alert_message') or '').strip()
    net_adjustment, attribution, display_trade_type, display_direction, display_note = (
        _resolve_net_adjustment_display(trade_data, trade_type, reason_text)
    )
    leg_fields = _resolve_net_adjustment_leg_fields(trade_data)
    decision_leg_direction, decision_leg_action = _resolve_decision_leg_fields(trade_data)
    order_pnl = _extract_triangle_profit_delta(trade_data)
    realized_pnl = trade_data.get('realized_pnl')

    normalized = {
        'order_key': '',
        'order_id': str(trade_data.get('order_id') or '').strip(),
        'account_id': str(trade_data.get('account_id') or '').strip(),
        'account_label': str(trade_data.get('account_label') or trade_data.get('account_id') or '默认账户').strip(),
        'symbol': str(trade_data.get('symbol') or '').strip(),
        'side': str(trade_data.get('side') or '').strip().upper(),
        'quantity': round(_to_float(trade_data.get('quantity'), 0.0), 8),
        'price': _to_float(trade_data.get('price'), 0.0),
        'trade_type': trade_type,
        'execution_trade_type': str(trade_data.get('execution_trade_type') or '').strip(),
        'execution_action': _resolve_execution_action(trade_data),
        'net_adjustment': bool(net_adjustment),
        'attribution': attribution,
        'leg_direction': leg_fields['leg_direction'],
        'leg_action': leg_fields['leg_action'],
        'leg_reason': leg_fields['leg_reason'],
        'mechanism': leg_fields['mechanism'],
        'mechanism_label': leg_fields['mechanism_label'],
        'decision_leg_direction': decision_leg_direction,
        'decision_leg_action': decision_leg_action,
        'display_trade_type': display_trade_type,
        'display_direction': display_direction,
        'display_note': display_note,
        'reason': reason_text,
        'timestamp': timestamp,
        'gross_pnl': trade_data.get('gross_pnl'),
        'realized_pnl': round(_to_float(realized_pnl, order_pnl), 4) if (realized_pnl is not None or order_pnl is not None) else None,
        'order_pnl': round(_to_float(order_pnl, 0.0), 4) if order_pnl is not None else None,
        'open_fee': round(_to_float(trade_data.get('open_fee'), 0.0), 4) if trade_data.get('open_fee') is not None else 0.0,
        'close_fee': round(_to_float(trade_data.get('close_fee'), 0.0), 4) if trade_data.get('close_fee') is not None else 0.0,
        'entry_price': _to_float(trade_data.get('entry_price'), None),
        'exit_price': _to_float(trade_data.get('exit_price'), None),
        # ---- 交易所实际账务（2026-10-18；由 TradeSync 拉 userTrades 后回填）----
        'actual_net_pnl': _to_float(trade_data.get('actual_net_pnl'), None),
        'actual_realized_pnl': _to_float(trade_data.get('actual_realized_pnl'), None),
        'actual_commission': _to_float(trade_data.get('actual_commission'), None),
        'actual_commission_asset': str(trade_data.get('actual_commission_asset') or '').strip(),
        'actual_commission_other': trade_data.get('actual_commission_other')
                                  if isinstance(trade_data.get('actual_commission_other'), dict) else {},
        'actual_filled_qty': _to_float(trade_data.get('actual_filled_qty'), None),
        'actual_avg_price': _to_float(trade_data.get('actual_avg_price'), None),
        'actual_fills': int(_to_float(trade_data.get('actual_fills'), 0.0) or 0) or None,
        'actual_source': str(trade_data.get('actual_source') or '').strip(),
        'actual_updated_at': str(trade_data.get('actual_updated_at') or '').strip(),
    }
    normalized['order_key'] = _build_lead_record_key(normalized)
    return normalized


def _extract_lead_realized_pnl(record):
    """记录计入累计已实现盈亏的数值；不计入返回 None（与 _build_lead_summary 口径一致）。"""
    if not isinstance(record, dict):
        return None
    profit_value = record.get('order_pnl')
    if profit_value is None:
        profit_value = _extract_triangle_profit_delta(record)
    if profit_value is None and not _trade_type_matches(record.get('trade_type'), TRIANGLE_CLOSE_TYPES):
        return None
    return _to_float(profit_value, 0.0)


def _lead_effective_pnl(record):
    """展示/汇总口径：交易所实际净盈亏（userTrades realized − commission）优先，否则回退模型 order_pnl。

    注意：开仓记录的实际净盈亏 = −开仓手续费（交易所逐笔口径），计入后可覆盖开仓成本；
    模型回退仍只计平仓（order_pnl 已含模型分摊费用）。
    """
    if not isinstance(record, dict):
        return None
    actual = record.get('actual_net_pnl')
    if actual is not None:
        return _to_float(actual, None)
    return _extract_lead_realized_pnl(record)


def _build_lead_summary(trade_records, initial_funds=0.0, archived_realized_pnl=0.0, pnl_offset=0.0):
    """汇总（2026-10-18：实际优先 + 基线偏移）。

    - 金额口径 = Σ 有效盈亏（实际优先，缺失回退模型）+ 归档 + pnl_offset（"盈亏归 0"基线）；
    - 胜/负/平仓笔数仍按模型平仓口径（`_extract_lead_realized_pnl`）统计，避免开仓手续费行混入胜负；
    - `raw_total_realized_pnl` = 未加偏移的真实累计（对账用）；`actual_coverage` = 带实际值的记录占比。
    """
    raw_total = _to_float(archived_realized_pnl, 0.0)
    close_trade_count = 0
    win_trades = 0
    lose_trades = 0
    actual_count = 0
    actual_commission_total = 0.0
    record_count = 0

    if isinstance(trade_records, list):
        for record in trade_records:
            if not isinstance(record, dict):
                continue
            record_count += 1
            profit = _lead_effective_pnl(record)
            if profit is not None:
                raw_total += profit
            if record.get('actual_net_pnl') is not None:
                actual_count += 1
                actual_commission_total += _to_float(record.get('actual_commission'), 0.0)
            model_profit = _extract_lead_realized_pnl(record)
            if model_profit is None:
                continue
            close_trade_count += 1
            if model_profit > 0:
                win_trades += 1
            elif model_profit < 0:
                lose_trades += 1

    offset = _to_float(pnl_offset, 0.0)
    total_realized_pnl = raw_total + offset
    initial_funds_value = _to_float(initial_funds, 0.0)
    current_funds = initial_funds_value + total_realized_pnl
    total_return_rate = (total_realized_pnl / initial_funds_value * 100) if initial_funds_value > 0 else 0.0

    return {
        'initial_funds': round(initial_funds_value, 4),
        'total_realized_pnl': round(total_realized_pnl, 4),
        'raw_total_realized_pnl': round(raw_total, 4),
        'pnl_offset': round(offset, 4),
        'current_funds': round(current_funds, 4),
        'total_return_rate': round(total_return_rate, 6),
        'close_trade_count': close_trade_count,
        'win_trades': win_trades,
        'lose_trades': lose_trades,
        'archived_realized_pnl': round(_to_float(archived_realized_pnl, 0.0), 4),
        'retained_record_count': len(trade_records) if isinstance(trade_records, list) else 0,
        'actual_commission_total': round(actual_commission_total, 4),
        'actual_coverage': round(actual_count / record_count, 4) if record_count else 0.0,
    }


def _closed_position_side(record):
    """执行平仓动作减少/平掉的持仓方向（BUY→空头，SELL→多头）；非平仓或方向未知返回空串。"""
    if _resolve_execution_action(record) != 'close':
        return ''
    side = str(record.get('side') or '').strip().upper()
    if side == 'BUY':
        return 'short'
    if side == 'SELL':
        return 'long'
    return ''


def _displays_own_close(record, closed_side):
    """行展示是否为被平侧自身的平仓行（如空头平仓行）。"""
    display_trade_type = str(record.get('display_trade_type') or '')
    if '平仓' not in display_trade_type:
        return False
    expected = DISPLAY_DIRECTION_TEXT.get(closed_side, '')
    return bool(expected) and str(record.get('display_direction') or '') == expected


def _display_pnl_source_date(record):
    """结转来源日期短文本（MM-DD）。"""
    raw = str(record.get('timestamp') or '').strip()
    if len(raw) >= 10 and raw[4] == '-' and raw[7] == '-':
        return f'{raw[5:7]}-{raw[8:10]}'
    return raw or '未知'


def _apply_display_pnl_attribution(trade_records):
    """按方向归属派生 display_pnl：净额执行的已实现盈亏归属“被减仓/被平的那一侧”。

    - 行展示为被平侧自身的平仓（如“空头平仓”）→ 显示本行盈亏 + 结转盈亏，
      结转以 display_pnl_note 标注来源日期（如“含 10-06 结转”）；
    - 行展示其它动作（如“多头开仓”行实际执行的是减少空头）→ 本行 display_pnl=None（"-"），
      盈亏挂起到被平侧，累计到该侧下一行平仓；
    - 无对应平仓行时挂起金额不再显示（仅展示层；摘要/总账仍按原始 order_pnl 计）。
    幂等：每次调用先重置 display_pnl/display_pnl_note，再按时间顺序重算。
    """
    if not isinstance(trade_records, list):
        return
    ordered = sorted(
        enumerate(trade_records),
        key=lambda item: (
            _parse_triangle_trade_timestamp(
                item[1].get('timestamp') if isinstance(item[1], dict) else None
            ) or datetime.min,
            item[0],
        ),
    )
    parked = {'long': [], 'short': []}
    for _, record in ordered:
        if not isinstance(record, dict):
            continue
        record['display_pnl'] = None
        record.pop('display_pnl_note', None)
        closed_side = _closed_position_side(record)
        if not closed_side:
            # 开/加执行：无被平侧，行内显式盈亏按旧口径展示
            fallback_pnl = _extract_lead_realized_pnl(record)
            if fallback_pnl is not None:
                record['display_pnl'] = round(fallback_pnl, 4)
            continue
        if _displays_own_close(record, closed_side):
            carry = parked[closed_side]
            raw_pnl = _extract_lead_realized_pnl(record)
            has_value = raw_pnl is not None or bool(carry)
            record['display_pnl'] = (
                round((raw_pnl or 0.0) + sum(amount for _, amount in carry), 4)
                if has_value else None
            )
            if carry:
                dates = sorted({date_text for date_text, _ in carry})
                record['display_pnl_note'] = f'含 {"、".join(dates)} 结转'
            parked[closed_side] = []
        else:
            raw_pnl = _extract_lead_realized_pnl(record)
            if raw_pnl is not None:
                parked[closed_side].append((_display_pnl_source_date(record), raw_pnl))
            record['display_pnl'] = None


def _normalize_triangle_trade_record(trade_data):
    normalized = _normalize_lead_trade_record(trade_data)
    strategy_type = str(trade_data.get('strategy_type') or '').strip().lower()
    if strategy_type in {'', 'legacy_triangle', 'triangle', 'multistrategy_4h', 'multi'}:
        strategy_type = 'triangle'

    normalized['strategy_type'] = strategy_type
    normalized['strategy_label'] = str(trade_data.get('strategy_label') or '三角策略').strip() or '三角策略'
    normalized['web_strategy_label'] = str(trade_data.get('web_strategy_label') or '三角策略').strip() or '三角策略'
    return normalized


def _parse_triangle_trade_timestamp(value):
    raw_value = str(value or '').strip()
    if not raw_value:
        return None

    for format_pattern in ('%Y-%m-%d-%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(raw_value, format_pattern)
        except ValueError:
            continue
    return None


def _triangle_position_bucket_key(trade_data):
    account_id = str(trade_data.get('account_id') or trade_data.get('account_label') or 'unknown').strip()
    symbol = str(trade_data.get('symbol') or '').strip()
    return f'{account_id}:{symbol}'


def _triangle_get_position_bucket(position_buckets, trade_data, side):
    bucket_key = _triangle_position_bucket_key(trade_data)
    bucket = position_buckets.setdefault(bucket_key, {
        'BUY': {'quantity': 0.0, 'avg_price': 0.0},
        'SELL': {'quantity': 0.0, 'avg_price': 0.0},
    })
    return bucket[side]


def _triangle_apply_open_trade(position_buckets, trade_data):
    side = str(trade_data.get('side') or '').strip().upper()
    if side not in {'BUY', 'SELL'}:
        return None

    quantity = _to_float(trade_data.get('quantity'), 0.0)
    if quantity <= 0:
        return None

    price = _to_float(trade_data.get('price'), 0.0)
    bucket = _triangle_get_position_bucket(position_buckets, trade_data, side)
    current_quantity = _to_float(bucket.get('quantity', 0.0), 0.0)
    new_quantity = current_quantity + quantity
    if new_quantity <= 0:
        bucket['quantity'] = 0.0
        bucket['avg_price'] = 0.0
        return None

    bucket['avg_price'] = round((bucket.get('avg_price', 0.0) * current_quantity + price * quantity) / new_quantity, 8)
    bucket['quantity'] = round(new_quantity, 8)
    return None


def _triangle_apply_close_trade(position_buckets, trade_data, update_record=True, preserve_explicit_pnl=False):
    side = str(trade_data.get('side') or '').strip().upper()
    if side not in {'BUY', 'SELL'}:
        return None

    quantity = _to_float(trade_data.get('quantity'), 0.0)
    if quantity <= 0:
        return None

    open_side = 'SELL' if side == 'BUY' else 'BUY'
    bucket = _triangle_get_position_bucket(position_buckets, trade_data, open_side)
    available_quantity = _to_float(bucket.get('quantity', 0.0), 0.0)
    if available_quantity <= 0:
        return None

    matched_quantity = min(quantity, available_quantity)
    entry_price = _to_float(bucket.get('avg_price', 0.0), 0.0)
    exit_price = _to_float(trade_data.get('price'), 0.0)
    if open_side == 'SELL':
        gross_pnl = (entry_price - exit_price) * matched_quantity
    else:
        gross_pnl = (exit_price - entry_price) * matched_quantity

    open_fee = _to_float(trade_data.get('open_fee', 0.0), 0.0)
    close_fee = _to_float(trade_data.get('close_fee', 0.0), 0.0)
    order_pnl = round(gross_pnl - open_fee - close_fee, 4)

    if update_record:
        trade_data['entry_price'] = round(entry_price, 4)
        trade_data['exit_price'] = round(exit_price, 4)
        trade_data['open_price'] = round(entry_price, 4)
        trade_data['close_price'] = round(exit_price, 4)
        has_explicit_pnl = (
            trade_data.get('realized_pnl') is not None
            or trade_data.get('order_pnl') is not None
        )
        if preserve_explicit_pnl and has_explicit_pnl:
            # 净头寸调整平仓：保留策略/交易所给出的已实现盈亏，仅补缺字段
            if trade_data.get('gross_pnl') is None:
                trade_data['gross_pnl'] = round(gross_pnl, 4)
            if trade_data.get('open_fee') is None:
                trade_data['open_fee'] = round(open_fee, 4) if open_fee else 0.0
            if trade_data.get('close_fee') is None:
                trade_data['close_fee'] = round(close_fee, 4) if close_fee else 0.0
        else:
            trade_data['gross_pnl'] = round(gross_pnl, 4)
            trade_data['realized_pnl'] = order_pnl
            trade_data['order_pnl'] = order_pnl
            trade_data['open_fee'] = round(open_fee, 4) if open_fee else 0.0
            trade_data['close_fee'] = round(close_fee, 4) if close_fee else 0.0

    remaining_quantity = round(available_quantity - matched_quantity, 8)
    if remaining_quantity <= 0:
        bucket['quantity'] = 0.0
        bucket['avg_price'] = 0.0
    else:
        bucket['quantity'] = remaining_quantity

    return order_pnl


def _rebuild_triangle_open_positions(trade_records):
    position_buckets = {}
    if not isinstance(trade_records, list):
        return position_buckets

    ordered_records = sorted(
        enumerate(trade_records),
        key=lambda item: (
            _parse_triangle_trade_timestamp(
                item[1].get('timestamp')
                or item[1].get('exit_timestamp')
                or item[1].get('entry_timestamp')
            ) or datetime.min,
            -item[0],
        ),
    )

    for _, record in ordered_records:
        if not isinstance(record, dict):
            continue
        action = _resolve_execution_action(record)
        if action in ('open', 'add'):
            _triangle_apply_open_trade(position_buckets, record)
        elif action == 'close':
            _triangle_apply_close_trade(position_buckets, record, update_record=False)

    return position_buckets


def _replay_trade_records_with_pnl(trade_records):
    position_buckets = {}
    if not isinstance(trade_records, list):
        return position_buckets

    ordered_records = sorted(
        enumerate(trade_records),
        key=lambda item: (
            _parse_triangle_trade_timestamp(
                item[1].get('timestamp')
                or item[1].get('exit_timestamp')
                or item[1].get('entry_timestamp')
            ) or datetime.min,
            -item[0],
        ),
    )

    for _, record in ordered_records:
        if not isinstance(record, dict):
            continue
        action = _resolve_execution_action(record)
        if action in ('open', 'add'):
            _triangle_apply_open_trade(position_buckets, record)
        elif action == 'close':
            _triangle_apply_close_trade(
                position_buckets,
                record,
                update_record=True,
                preserve_explicit_pnl=_is_net_adjustment_record(record),
            )

    return position_buckets


def _finalize_lead_records(trade_records):
    """带单记录统一收尾：账务回放 + 展示盈亏方向归属（加载/更新入口，幂等）。"""
    _replay_trade_records_with_pnl(trade_records)
    _apply_display_pnl_attribution(trade_records)


def _normalize_triangle_summary(summary, round_records=None):
    normalized = dict(summary) if isinstance(summary, dict) else {}
    round_profit = _sum_triangle_round_profit(round_records)
    initial_funds = _to_float(normalized.get('initial_funds', 0.0), 0.0)

    total_realized_pnl = normalized.get('total_realized_pnl')
    if total_realized_pnl is None:
        total_realized_pnl = normalized.get('total_profit', normalized.get('total_profit_all', 0.0))
    total_realized_pnl = _to_float(total_realized_pnl, 0.0)

    normalized['initial_funds'] = round(initial_funds, 4)
    normalized['total_realized_pnl'] = round(total_realized_pnl, 4)
    normalized['current_funds'] = round(initial_funds + total_realized_pnl, 4)
    normalized['total_return_rate'] = round((total_realized_pnl / initial_funds * 100) if initial_funds > 0 else 0.0, 6)
    normalized['total_profit'] = round(_to_float(normalized.get('total_profit', total_realized_pnl), total_realized_pnl), 4)
    normalized['total_profit_all'] = round(_to_float(normalized.get('total_profit_all', total_realized_pnl + round_profit), total_realized_pnl + round_profit), 4)
    normalized['close_trade_count'] = int(_to_float(normalized.get('close_trade_count', 0), 0.0))
    normalized['win_trades'] = int(_to_float(normalized.get('win_trades', 0), 0.0))
    normalized['lose_trades'] = int(_to_float(normalized.get('lose_trades', 0), 0.0))
    normalized['archived_realized_pnl'] = round(_to_float(normalized.get('archived_realized_pnl', 0.0), 0.0), 4)
    normalized['retained_record_count'] = int(_to_float(normalized.get('retained_record_count', 0), 0.0))
    return normalized


def _build_triangle_summary(trade_records, initial_funds=0.0, archived_realized_pnl=0.0, round_records=None):
    summary = _build_lead_summary(
        trade_records,
        initial_funds=initial_funds,
        archived_realized_pnl=archived_realized_pnl,
    )
    total_realized_pnl = _to_float(summary.get('total_realized_pnl', 0.0), 0.0)
    round_profit = _sum_triangle_round_profit(round_records)

    summary['total_profit'] = round(total_realized_pnl, 4)
    summary['total_profit_all'] = round(total_realized_pnl + round_profit, 4)
    return summary


def _sync_total_profit_from_lead(total_profit_data, lead_data, now=None):
    """按 lead_trades 已实现盈亏增量维护 total_profit 当日曲线点（幂等、确定性）。

    规则：
    - 基线 = 最新一个早于今日的曲线点；当日点 = 基线本金/总资金 + 窗口内
      lead 记录的已实现盈亏之和（口径与 lead summary 一致，含净头寸调整平仓）。
    - 窗口盈亏按展示归属日计入：记录含 display_pnl 字段时取该值（结转盈亏落被平侧
      平仓行）；无该字段（旧调用/旧 payload）时回退原始已实现盈亏。
    - 窗口起点按基线粒度：日粒度点（YYYY-MM-DD）为当日结算值，次日起算；年月粒度点
      （YYYY-MM）为月末结算值，次月 1 日起算（基线月内记录视为已包含在基线中）。
    - 基线格式无法判定时打印告警并跳过自动同步（不改动文件）。
    - 窗口不覆盖基线之前及 archived 记录（视为已包含在基线中），避免重复累计。
    - 窗口盈亏为 0（|window_pnl| < 1e-9）且不存在当日点 → 不改动；重复调用结果一致。
    返回 True 表示 total_profit_data 有变化。
    """
    if not isinstance(total_profit_data, dict) or not isinstance(lead_data, dict):
        return False
    curve_data = total_profit_data.get('profit_curve_data')
    if not isinstance(curve_data, dict):
        return False
    points = curve_data.get('data_points')
    if not isinstance(points, list):
        return False

    now = now or datetime.now()
    today_key = (now.year, now.month, now.day)
    today_label = f'{now.year:04d}-{now.month:02d}-{now.day:02d}'

    parsed_points = []
    for index, point in enumerate(points):
        if not isinstance(point, dict):
            continue
        date_key = _parse_profit_curve_date(point.get('date'))
        if not date_key:
            continue
        parsed_points.append((date_key, index, point))
    if not parsed_points:
        return False
    parsed_points.sort(key=lambda item: (item[0], item[1]))

    baseline = None
    existing_today_index = None
    for date_key, index, point in parsed_points:
        if date_key < today_key:
            baseline = (date_key, point)
        elif date_key == today_key:
            existing_today_index = index
    if baseline is None:
        return False

    _, baseline_point = baseline
    window_start_key = _profit_curve_window_start(baseline_point.get('date'))
    if window_start_key is None:
        print(f"总盈亏自动同步跳过：无法判定基线点日期格式 {baseline_point.get('date')!r}")
        return False

    window_pnl = 0.0
    records = lead_data.get('trade_records')
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            record_time = _parse_triangle_trade_timestamp(record.get('timestamp'))
            if record_time is None:
                continue
            record_key = (record_time.year, record_time.month, record_time.day)
            if record_key < window_start_key or record_key > today_key:
                continue
            if 'display_pnl' in record:
                pnl = _to_float(record.get('display_pnl'), None)
            else:
                pnl = _extract_lead_realized_pnl(record)
            if pnl is not None:
                window_pnl += pnl
    if abs(window_pnl) < 1e-9:
        return False

    new_point = {
        'date': today_label,
        'principal': round(_to_float(baseline_point.get('principal'), 0.0), 4),
        'total_funds': round(_to_float(baseline_point.get('total_funds'), 0.0) + window_pnl, 4),
    }
    if existing_today_index is not None:
        existing_point = points[existing_today_index]
        existing_principal = _to_float(existing_point.get('principal'), None)
        existing_total_funds = _to_float(existing_point.get('total_funds'), None)
        if (
            existing_principal is not None
            and existing_total_funds is not None
            and abs(existing_principal - new_point['principal']) < 1e-9
            and abs(existing_total_funds - new_point['total_funds']) < 1e-9
        ):
            return False
        points[existing_today_index] = new_point
        return True

    points.append(new_point)
    return True


def load_lead_data(strict=False):
    """读取带单数据；strict=True 时解析失败返回 None（热加载用，保留现有内存）。"""
    file_path = os.path.join(data_dir, 'lead_trades.json')
    if os.path.exists(file_path):
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                raw_records = data.get('trade_records', []) if isinstance(data, dict) else []
                summary = data.get('summary', {}) if isinstance(data, dict) else {}
                normalized_records = []
                seen_keys = set()
                for raw_record in raw_records:
                    if not isinstance(raw_record, dict):
                        continue
                    record = _normalize_lead_trade_record(raw_record)
                    if record['order_key'] in seen_keys:
                        continue
                    seen_keys.add(record['order_key'])
                    normalized_records.append(record)
                _finalize_lead_records(normalized_records)
                archived_realized_pnl = _to_float(summary.get('archived_realized_pnl', 0.0), 0.0)
                initial_funds = _to_float(summary.get('initial_funds', 0.0), 0.0)
                pnl_offset = _to_float(summary.get('pnl_offset', 0.0), 0.0)
                return {
                    'summary': _build_lead_summary(normalized_records, initial_funds=initial_funds,
                                                   archived_realized_pnl=archived_realized_pnl,
                                                   pnl_offset=pnl_offset),
                    'trade_records': normalized_records,
                }
        except Exception as e:
            print(f"读取带单策略数据失败: {e}")
            if strict:
                return None
    return {
        'summary': _build_lead_summary([], initial_funds=0.0, archived_realized_pnl=0.0),
        'trade_records': [],
    }


def _save_json_if_changed(file_path, data, label):
    """内容变化时原子写盘（tempfile + os.replace），避免半截文件被热加载读到。"""
    try:
        new_content = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
        old_content = ''
        if os.path.exists(file_path):
            with open(file_path, 'r', encoding='utf-8') as f:
                old_content = f.read()
        if new_content == old_content:
            return
        directory = os.path.dirname(os.path.abspath(file_path)) or '.'
        handle, temp_path = tempfile.mkstemp(
            prefix=os.path.basename(file_path) + '.', suffix='.tmp', dir=directory
        )
        try:
            with os.fdopen(handle, 'w', encoding='utf-8') as f:
                f.write(new_content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, file_path)
        except Exception:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
            raise
        print(f"{label}已保存")
    except Exception as e:
        print(f"保存{label}失败: {e}")


def save_lead_data(data):
    _save_json_if_changed(os.path.join(data_dir, 'lead_trades.json'), data, '带单策略数据')


# 从本地文件读取总盈亏数据
def load_total_profit_data(strict=False):
    """读取总盈亏数据；strict=True 时解析失败返回 None（热加载用，保留现有内存）。"""
    file_path = os.path.join(data_dir, 'total_profit.json')
    if os.path.exists(file_path):
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                data['profit_summary'] = _build_total_profit_summary(data)
                return data
        except Exception as e:
            print(f"读取总盈亏数据失败: {e}")
            if strict:
                return None
    return {
        'profit_summary': {
            'total_net_profit': 0.0,
            'total_margin': 0.0,
            'total_return_rate': 0.0,
            'yearly_return_rate': 0.0,
            'yearly_return_profit': 0.0,
            'total_principal': 0.0
        },
        'trade_records': [],
        'symbol_profit_tracker': {}
    }

# 套利策略数据不再从本地文件加载，完全依赖在线数据

# 从本地文件读取三角策略数据
def load_triangle_data(strict=False):
    """读取三角策略数据；strict=True 时解析失败返回 None（热加载用，保留现有内存）。"""
    triangle_file_path = os.path.join(data_dir, 'triangle_trades.json')
    legacy_triangle_file_path = os.path.join(data_dir, 'triangle_trades.json')
    source_file_path = triangle_file_path if os.path.exists(triangle_file_path) else legacy_triangle_file_path

    if os.path.exists(source_file_path):
        try:
            with open(source_file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)

            raw_records = data.get('trade_records', []) if isinstance(data, dict) else []
            round_records = data.get('round_records', []) if isinstance(data, dict) else []
            summary = data.get('summary', {}) if isinstance(data, dict) else {}

            normalized_records = []
            seen_keys = set()
            for raw_record in raw_records:
                if not isinstance(raw_record, dict):
                    continue
                record = _normalize_triangle_trade_record(raw_record)
                if record['order_key'] in seen_keys:
                    continue
                seen_keys.add(record['order_key'])
                normalized_records.append(record)

            computed_summary = _normalize_triangle_summary(summary, round_records)

            return {
                'trade_records': normalized_records,
                'round_records': round_records,
                'summary': computed_summary,
            }
        except Exception as e:
            print(f"读取三角策略数据失败: {e}")
            if strict:
                return None

    return {
        'trade_records': [],
        'round_records': [],
        'summary': _build_triangle_summary([], initial_funds=0.0, archived_realized_pnl=0.0, round_records=[]),
    }


def save_triangle_data(data):
    _save_json_if_changed(os.path.join(data_dir, 'triangle_trades.json'), data, '三角策略数据')

# 从本地文件读取套利策略数据
def load_arbitrage_data(strict=False):
    """读取套利策略数据；strict=True 时解析失败返回 None（热加载用，保留现有内存）。"""
    file_path = os.path.join(data_dir, 'arbitrage_trades.json')
    if os.path.exists(file_path):
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data
        except Exception as e:
            print(f"读取套利策略数据失败: {e}")
            if strict:
                return None
    return {
        'profit_summary': {
            'total_net_profit': 0.0,
            'total_margin': 0.0,
            'total_return_rate': 0.0,
            'yearly_return_rate': 0.0,
            'yearly_return_profit': 0.0,
            'initial_funds': 0.0
        },
        'trade_records': [],
    }

# 将套利策略数据保存到本地文件
def save_arbitrage_data(data):
    _save_json_if_changed(os.path.join(data_dir, 'arbitrage_trades.json'), data, '套利策略数据')

def load_spot_data(strict=False):
    """读取现货策略数据（spot_trades.json）；strict=True 时解析失败返回 None（热加载用）。"""
    file_path = os.path.join(data_dir, 'spot_trades.json')
    if os.path.exists(file_path):
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"读取现货策略数据失败: {e}")
            if strict:
                return None
    return {'position_status': '现货', 'position_quantity': 0.0, 'position_avg_price': 0.0,
            'position_symbol': 'BTCUSDT', 'status': '清仓', 'trade_records': []}


def save_spot_data(data):
    _save_json_if_changed(os.path.join(data_dir, 'spot_trades.json'), data, '现货策略数据')


def load_bottom_top_data(strict=False):
    """读取摸顶摸底数据（bottom_top_trades.json）：top=摸顶，bottom=摸底/AHR999。"""
    file_path = os.path.join(data_dir, 'bottom_top_trades.json')
    if os.path.exists(file_path):
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault('top', {})
                data.setdefault('bottom', {})
                return data
        except Exception as e:
            print(f"读取摸顶摸底策略数据失败: {e}")
            if strict:
                return None
    return {
        'top': {'position_status': '空仓', 'position_side': '', 'position_quantity': 0.0,
                'position_avg_price': 0.0, 'position_symbol': 'BTCUSDT', 'trade_records': []},
        'bottom': {'status': '清仓', 'ahr999': None, 'trade_records': []},
    }


def save_bottom_top_data(data):
    _save_json_if_changed(os.path.join(data_dir, 'bottom_top_trades.json'), data, '摸顶摸底策略数据')

def _hot_reload_json(loader, label):
    """热加载专用：读取/解析失败（loader(strict=True) 返回 None）时告警并返回 None，
    由调用方保留现有内存数据，防止半截文件把面板数据清空。"""
    data = loader(strict=True)
    if data is None:
        print(f"{label}热加载失败，保留现有内存数据")
    return data


# 定期检查文件更新的函数
def check_file_updates():
    import gc
    total_profit_file_path = os.path.join(data_dir, 'total_profit.json')
    bottom_top_file_path = os.path.join(data_dir, 'bottom_top_trades.json')
    spot_file_path = os.path.join(data_dir, 'spot_trades.json')
    # GC 节流：每 10 分钟主动回收一次
    _GC_INTERVAL = 600.0
    _last_gc = time.monotonic()
    triangle_file_path = os.path.join(data_dir, 'triangle_trades.json')
    legacy_triangle_file_path = os.path.join(data_dir, 'triangle_trades.json')
    lead_file_path = os.path.join(data_dir, 'lead_trades.json')
    arbitrage_file_path = os.path.join(data_dir, 'arbitrage_trades.json')
    last_modified_alpha_engine = 0
    last_modified_total_profit = 0
    last_modified_bottom_top = 0
    last_modified_spot = 0
    last_modified_triangle = 0
    last_modified_triangle_legacy = 0
    last_modified_lead = 0
    last_modified_arbitrage = 0
    last_modified_promo_posts = 0
    last_modified_promo_alpha = 0
    
    while True:
        try:
            # 只读 AlphaEngine 状态，并在其状态变更后推送新的估值与 K 线趋势
            if os.path.exists(alpha_engine_state_file):
                current_modified = os.path.getmtime(alpha_engine_state_file)
                if current_modified > last_modified_alpha_engine:
                    new_valuation = load_alpha_engine_valuation()
                    new_ma = load_alpha_engine_ma()
                    last_modified_alpha_engine = current_modified
                    if alpha_engine_update_changed(data_storage.market_data,
                                                   new_valuation, new_ma):
                        data_storage.update_market_data({
                            'alpha_engine_valuation': new_valuation,
                            'alpha_engine_ma': new_ma,
                        })
                        socketio.emit('market_update', {
                            'market_data': data_storage.market_data,
                            'strategy_status': data_storage.strategy_status,
                        })
                        if new_valuation:
                            print(f"AlphaEngine 估值已更新: {new_valuation['value']:.2f} "
                                  f"{new_valuation['label']}")
                        else:
                            print('AlphaEngine 状态已更新: 估值未评估')

            # 检查总盈亏数据文件
            if os.path.exists(total_profit_file_path):
                current_modified = os.path.getmtime(total_profit_file_path)
                if current_modified > last_modified_total_profit:
                    last_modified_total_profit = current_modified
                    new_data = _hot_reload_json(load_total_profit_data, '总盈利数据')
                    if new_data is not None:
                        old_snapshot = json.dumps(data_storage.total_profit_data, ensure_ascii=False, sort_keys=True)
                        data_storage.total_profit_data = new_data
                        data_storage.update_global_data()
                        new_snapshot = json.dumps(data_storage.total_profit_data, ensure_ascii=False, sort_keys=True)
                        if old_snapshot != new_snapshot:
                            print("总盈利数据已更新")
            
            # 检查摸顶摸底策略文件（bottom_top_trades.json：top + bottom/AHR999）
            if os.path.exists(bottom_top_file_path):
                current_modified = os.path.getmtime(bottom_top_file_path)
                if current_modified > last_modified_bottom_top:
                    last_modified_bottom_top = current_modified
                    new_data = _hot_reload_json(load_bottom_top_data, '摸顶摸底策略数据')
                    if new_data is not None:
                        old_snapshot = json.dumps(data_storage.bottom_top_data, ensure_ascii=False, sort_keys=True)
                        data_storage.bottom_top_data.update(new_data)
                        top_section = data_storage.bottom_top_data.get('top') or {}
                        data_storage.strategy_status['top'] = top_section.get('status', '持仓')
                        data_storage.update_global_data()
                        new_snapshot = json.dumps(data_storage.bottom_top_data, ensure_ascii=False, sort_keys=True)
                        if old_snapshot != new_snapshot:
                            print("摸顶摸底策略数据已更新")

            # 检查现货策略文件（spot_trades.json）
            if os.path.exists(spot_file_path):
                current_modified = os.path.getmtime(spot_file_path)
                if current_modified > last_modified_spot:
                    last_modified_spot = current_modified
                    new_data = _hot_reload_json(load_spot_data, '现货策略数据')
                    if new_data is not None:
                        old_snapshot = json.dumps(data_storage.spot_data, ensure_ascii=False, sort_keys=True)
                        data_storage.spot_data.update(new_data)
                        data_storage.strategy_status['spot'] = data_storage.spot_data.get('status', '清仓')
                        data_storage.update_global_data()
                        new_snapshot = json.dumps(data_storage.spot_data, ensure_ascii=False, sort_keys=True)
                        if old_snapshot != new_snapshot:
                            print("现货策略数据已更新")

            
            # 检查三角策略数据文件
            triangle_source_file_path = triangle_file_path if os.path.exists(triangle_file_path) else legacy_triangle_file_path
            if os.path.exists(triangle_source_file_path):
                current_modified = os.path.getmtime(triangle_source_file_path)
                last_modified_ref = last_modified_triangle if triangle_source_file_path == triangle_file_path else last_modified_triangle_legacy

                if current_modified > last_modified_ref:
                    if triangle_source_file_path == triangle_file_path:
                        last_modified_triangle = current_modified
                    else:
                        last_modified_triangle_legacy = current_modified

                    # 重新加载数据
                    new_data = _hot_reload_json(load_triangle_data, '三角策略数据')
                    if new_data is not None:
                        old_records = json.dumps(data_storage.triangle_data, ensure_ascii=False, sort_keys=True)
                        old_summary = json.dumps(data_storage.triangle_summary, ensure_ascii=False, sort_keys=True)
                        data_storage.triangle_data = new_data.get('trade_records', [])
                        data_storage.triangle_rounds = new_data.get('round_records', [])
                        data_storage.triangle_summary = new_data.get('summary', {
                            'initial_funds': 0.0,
                            'total_realized_pnl': 0.0,
                            'current_funds': 0.0,
                            'total_return_rate': 0.0,
                            'close_trade_count': 0,
                            'win_trades': 0,
                            'lose_trades': 0,
                            'archived_realized_pnl': 0.0,
                            'retained_record_count': 0,
                        })
                        data_storage._triangle_open_positions = _rebuild_triangle_open_positions(data_storage.triangle_data)

                        data_storage.update_global_data()
                        new_records = json.dumps(data_storage.triangle_data, ensure_ascii=False, sort_keys=True)
                        new_summary = json.dumps(data_storage.triangle_summary, ensure_ascii=False, sort_keys=True)
                        if old_records != new_records or old_summary != new_summary:
                            print("三角策略数据已更新")

            # 检查带单策略数据文件
            if os.path.exists(lead_file_path):
                current_modified = os.path.getmtime(lead_file_path)
                if current_modified > last_modified_lead:
                    last_modified_lead = current_modified
                    new_data = _hot_reload_json(load_lead_data, '带单策略数据')
                    if new_data is not None:
                        old_snapshot = json.dumps(data_storage.lead_data, ensure_ascii=False, sort_keys=True)
                        data_storage.lead_data = new_data
                        data_storage.update_global_data()
                        new_snapshot = json.dumps(data_storage.lead_data, ensure_ascii=False, sort_keys=True)
                        if old_snapshot != new_snapshot:
                            print("带单策略数据已更新")
            
            # 检查套利策略数据文件
            if os.path.exists(arbitrage_file_path):
                current_modified = os.path.getmtime(arbitrage_file_path)
                if current_modified > last_modified_arbitrage:
                    last_modified_arbitrage = current_modified
                    new_data = _hot_reload_json(load_arbitrage_data, '套利策略数据')
                    if new_data is not None:
                        old_snapshot = json.dumps(data_storage.arbitrage_data, ensure_ascii=False, sort_keys=True)
                        data_storage.arbitrage_data = new_data
                        data_storage.update_global_data()
                        new_snapshot = json.dumps(data_storage.arbitrage_data, ensure_ascii=False, sort_keys=True)
                        if old_snapshot != new_snapshot:
                            print("套利策略数据已更新")

            # 检查本地发帖数据文件 (用户手动编辑 post_feed.json 时刷新)
            try:
                post_feed_file = os.path.join(data_dir, 'post_feed.json')
                if os.path.exists(post_feed_file):
                    current_mtime = os.path.getmtime(post_feed_file)
                    if current_mtime > last_modified_promo_posts:
                        last_modified_promo_posts = current_mtime
                        if data_storage.update_post_feed():
                            socketio.emit('post_feed_update', {
                                **_post_feed_payload(data_storage.post_feed),
                            })
                            print('发帖动态已更新 (本地文件)')
            except Exception as exc:
                print(f'检查发帖数据失败: {exc}')

            # 周期 GC：释放文件读取 / json 解析残留的临时 dict
            _now = time.monotonic()
            if _now - _last_gc >= _GC_INTERVAL:
                _last_gc = _now
                gc.collect()

            # 每 5 秒检查一次
            time.sleep(5)
        except Exception as e:
            print(f"检查文件更新失败: {e}")
            time.sleep(5)

# 全局数据存储
# 加载摸顶摸底策略数据（top + bottom/AHR999）
bottom_top_file_data = load_bottom_top_data()
# 加载现货策略数据
spot_file_data = load_spot_data()
# 加载总盈亏数据
total_profit_data = load_total_profit_data()
# 加载套利策略数据
arbitrage_data = load_arbitrage_data()
# 加载带单策略数据
lead_data = load_lead_data()
# 加载三角策略数据
triangle_data = load_triangle_data()
triangle_trade_records = triangle_data.get('trade_records', [])
triangle_round_records = triangle_data.get('round_records', [])
triangle_summary = triangle_data.get('summary', {
    'win_trades': 0,
    'lose_trades': 0,
    'total_profit': 0.0,
    'total_profit_all': 0.0,
    'initial_funds': 1000.0
})

alpha_engine_valuation = load_alpha_engine_valuation()
alpha_engine_ma = load_alpha_engine_ma()

# 定期获取 BTC 价格（DataFeed 优先 → Binance API → CoinGecko 回退）
def fetch_btc_price():
    time.sleep(10)

    feeder = None
    last_df_status = ''
    try:
        _df_dir = os.path.abspath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), '..', 'DataFeed'
        ))
        if _df_dir not in sys.path:
            sys.path.insert(0, _df_dir)
        from datafeed.price_feeder import get_price_feeder

        feeder = get_price_feeder()
        feeder.watch_coins(['BTC'])
        feeder.start()
        time.sleep(3)
        st = feeder.get_status_log()
        print(f'[Web] {st}')
        last_df_status = st
    except Exception as e:
        print(f'[Web] DataFeed 不可用 ({e})，使用直接 API 模式')

    last_source = 'none'
    last_price = 0.0
    last_emit_time = 0.0
    last_emit_log_time = 0.0
    EMIT_INTERVAL = 5.0
    retry_coingecko_at = 0.0
    datafeed_reported = False
    last_ahr_fetch = 0.0
    ahr_interval = AHR999_REFRESH_SECONDS
    last_fng_fetch = 0.0

    while True:
        now_fng = time.time()
        if now_fng - last_fng_fetch >= 60:
            last_fng_fetch = now_fng
            try:
                fng_data = load_fear_greed()
                if fng_data != data_storage.market_data.get('fear_greed'):
                    data_storage.update_market_data({'fear_greed': fng_data})
                    socketio.emit('market_update', {
                        'market_data': data_storage.market_data,
                        'strategy_status': data_storage.strategy_status,
                    })
                    if fng_data:
                        print(f"[Web] F&G={fng_data.get('value')} "
                              f"({fng_data.get('label')}) as_of={fng_data.get('as_of')} "
                              f"source={fng_data.get('source')}")
            except Exception as exc:  # noqa: BLE001
                print(f"[Web] F&G 更新异常: {type(exc).__name__}: {exc}")

        now_ahr = time.time()
        if now_ahr - last_ahr_fetch >= ahr_interval:
            last_ahr_fetch = now_ahr
            try:
                ahr999_result = refresh_ahr999()
                data_storage.update_market_data({'ahr999': ahr999_result})
                socketio.emit('market_update', {
                    'market_data': data_storage.market_data,
                    'strategy_status': data_storage.strategy_status,
                })
                ahr_interval = (_seconds_until_next_ahr999_refresh()
                                if ahr999_result.get('available')
                                else AHR999_RETRY_SECONDS)
                if ahr999_result.get('available'):
                    print(f"[Web] AHR999={ahr999_result.get('value')} "
                          f"({ahr999_result.get('zone')}) as_of={ahr999_result.get('as_of')} "
                          f"source={ahr999_result.get('source')}")
                else:
                    print(f"[Web] AHR999 不可用: {ahr999_result.get('error')}")
            except Exception as exc:
                ahr_interval = AHR999_RETRY_SECONDS
                print(f'[Web] AHR999 刷新失败: {type(exc).__name__}: {exc}')

        btc_price = 0.0
        source = 'none'
        try:
            # 1. 优先 DataFeed 缓存
            if feeder is not None:
                price, source = feeder.get_price('BTC')
                if price is not None and price > 0:
                    btc_price = float(price)
                    if not datafeed_reported:
                        print(f'[Web] DataFeed 首帧到达 BTC={btc_price}')
                        datafeed_reported = True

            # 2. DataFeed 无数据 → 回退到直接 Binance API
            if btc_price <= 0:
                btc_price = _fetch_binance_price()
                if btc_price > 0:
                    source = 'api'

            # 3. Binance 也失败 → 回退 CoinGecko
            if btc_price <= 0:
                now = time.time()
                if now >= retry_coingecko_at:
                    btc_price = _fetch_coingecko_price()
                    if btc_price > 0:
                        source = 'coingecko'
                    retry_coingecko_at = now + 120
                else:
                    time.sleep(1)
                    continue

            if btc_price > 0:
                source_changed = source != last_source
                price_changed = abs(btc_price - last_price) > 0.01
                last_source = source
                last_price = btc_price

                data_storage.update_market_data({'btc_price': btc_price})
                now = time.time()
                should_emit = (source_changed or price_changed
                               or now - last_emit_time >= EMIT_INTERVAL)
                if source_changed:
                    print(f'[Web] BTC 价格源切换: {last_source} -> {source} price={btc_price}')
                elif abs(btc_price - last_price) > 1000:
                    print(f'[Web] BTC 价格显著变动 source={source} price={btc_price}')
                    last_price = btc_price
                elif now - last_emit_time >= 30.0:
                    print(f'[Web] BTC 当前 source={source} price={btc_price}')
                    last_emit_log_time = now
                if should_emit:
                    socketio.emit('market_update', {
                        'market_data': data_storage.market_data,
                        'strategy_status': data_storage.strategy_status,
                    })
                    last_emit_time = now

            if feeder is not None:
                try:
                    st = feeder.get_status_log()
                    if st != last_df_status:
                        print(f'[Web] {st}')
                        last_df_status = st
                except Exception:
                    pass

        except Exception as e:
            print(f'[Web] 获取 BTC 价格失败: {e}')

        time.sleep(1)


def _fetch_binance_price() -> float:
    try:
        response = requests.get(
            'https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT', timeout=3
        )
        if response.status_code == 200:
            data = response.json()
            return float(data.get('price', 0))
    except Exception:
        pass
    return 0.0


def _fetch_coingecko_price() -> float:
    try:
        response = requests.get(
            'https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd',
            timeout=3,
        )
        if response.status_code == 200:
            data = response.json()
            if 'bitcoin' in data and 'usd' in data['bitcoin']:
                return float(data['bitcoin']['usd'])
    except Exception:
        pass
    return 0.0

global_data = {
    'triangle': triangle_trade_records,
    'triangle_rounds': triangle_round_records,
    'triangle_summary': triangle_summary,
    'arbitrage_data': arbitrage_data,
    'lead_data': lead_data,
    'total_profit_data': total_profit_data,
    'bottom_top_data': bottom_top_file_data,
    'spot_data': spot_file_data,
    'strategy_status': {
        'lead': '空仓',
        'triangle': '暂停',
        'arbitrage': '暂停',
        'top': (bottom_top_file_data.get('top') or {}).get('status', '持仓'),
        'spot': spot_file_data.get('status', '清仓'),
    },
'market_data': {
        'alpha_engine_valuation': alpha_engine_valuation,
        'alpha_engine_ma': alpha_engine_ma,
        'ahr999': None,
        'fear_greed': None,
        'btc_price': 58000.0
    },
    'post_feed': load_promo_posts()
}

    # 数据存储类
class DataStorage:
    def __init__(self):
        self.triangle_data = global_data['triangle']
        self.triangle_rounds = global_data.get('triangle_rounds', [])
        self.triangle_summary = global_data['triangle_summary']
        self.arbitrage_data = global_data['arbitrage_data']
        self.lead_data = global_data['lead_data']
        self.total_profit_data = global_data['total_profit_data']
        self.bottom_top_data = global_data['bottom_top_data']
        self.spot_data = global_data['spot_data']
        self.strategy_status = global_data['strategy_status']
        self.market_data = global_data['market_data']
        self.post_feed = global_data.get('post_feed', [])
        self.arbitrage_start_time = None  # 套利策略启动时间
        self._triangle_signal_ids = set()
        self._apply_memory_limits()
        self._refresh_triangle_signal_ids()
        self._triangle_open_positions = _rebuild_triangle_open_positions(self.triangle_data)

    def _refresh_triangle_signal_ids(self):
        self._triangle_signal_ids = {
            str(record.get('signal_id')).strip()
            for record in self.triangle_data
            if isinstance(record, dict) and str(record.get('signal_id') or '').strip()
        }

    def _apply_memory_limits(self):
        _trim_list_inplace(self.triangle_data, MAX_TRIANGLE_RECORDS, keep='head')
        _trim_list_inplace(self.triangle_rounds, MAX_TRIANGLE_ROUNDS, keep='head')

        if isinstance(self.arbitrage_data, dict):
            records = self.arbitrage_data.get('trade_records')
            if isinstance(records, list) and len(records) > MAX_ARBITRAGE_RECORDS:
                summary = self.arbitrage_data.get('profit_summary')
                if not isinstance(summary, dict):
                    summary = {}
                    self.arbitrage_data['profit_summary'] = summary

                drop_count = len(records) - MAX_ARBITRAGE_RECORDS
                dropped = records[:drop_count]
                archived = _to_float(summary.get('archived_net_profit', 0.0), 0.0)
                archived += sum(_to_float(item.get('net_profit', 0.0), 0.0) for item in dropped)

                del records[:drop_count]
                summary['archived_net_profit'] = round(archived, 4)
                summary['retained_record_count'] = len(records)

        if not isinstance(self.lead_data, dict):
            self.lead_data = {'summary': _build_lead_summary([], 0.0, 0.0), 'trade_records': []}
        self.lead_data.setdefault('trade_records', [])
        self.lead_data.setdefault('summary', {})
        lead_records = self.lead_data.get('trade_records')
        if isinstance(lead_records, list) and len(lead_records) > MAX_LEAD_RECORDS:
            lead_summary = self.lead_data.get('summary')
            if not isinstance(lead_summary, dict):
                lead_summary = {}
                self.lead_data['summary'] = lead_summary

            archived_realized_pnl = _to_float(lead_summary.get('archived_realized_pnl', 0.0), 0.0)
            dropped_records = lead_records[MAX_LEAD_RECORDS:]
            archived_realized_pnl += sum(
                _to_float(record.get('order_pnl'), _extract_triangle_profit_delta(record) or 0.0)
                for record in dropped_records
                if isinstance(record, dict)
            )
            del lead_records[MAX_LEAD_RECORDS:]
            self.lead_data['summary'] = _build_lead_summary(
                lead_records,
                initial_funds=lead_summary.get('initial_funds', 0.0),
                archived_realized_pnl=archived_realized_pnl,
                pnl_offset=_to_float(lead_summary.get('pnl_offset', 0.0), 0.0),
            )

        _trim_profit_curve_points(self.total_profit_data)
        if isinstance(self.total_profit_data, dict):
            self.total_profit_data['profit_summary'] = _build_total_profit_summary(self.total_profit_data)
    
    def update_global_data(self):
        global global_data
        self._apply_memory_limits()
        global_data['triangle'] = self.triangle_data
        global_data['triangle_summary'] = self.triangle_summary
        global_data['triangle_rounds'] = self.triangle_rounds
        global_data['arbitrage_data'] = self.arbitrage_data
        global_data['lead_data'] = self.lead_data
        global_data['total_profit_data'] = self.total_profit_data
        global_data['bottom_top_data'] = self.bottom_top_data
        global_data['spot_data'] = self.spot_data
        global_data['strategy_status'] = self.strategy_status
        global_data['market_data'] = self.market_data
        global_data['arbitrage_start_time'] = self.arbitrage_start_time
    
    def add_triangle_trade(self, trade_data):
        signal_id = str(trade_data.get('signal_id') or '').strip()
        if signal_id and signal_id in self._triangle_signal_ids:
            print(f"三角策略重复信号已忽略: {signal_id}")
            return

        if not isinstance(self.triangle_data, list):
            self.triangle_data = []
        if not isinstance(self.triangle_rounds, list):
            self.triangle_rounds = []
        if not isinstance(self.triangle_summary, dict):
            self.triangle_summary = {}
        if not isinstance(getattr(self, '_triangle_open_positions', None), dict):
            self._triangle_open_positions = _rebuild_triangle_open_positions(self.triangle_data)

        raw_records = trade_data.get('trade_records') if isinstance(trade_data, dict) and isinstance(trade_data.get('trade_records'), list) else [trade_data]
        existing_records = []
        existing_keys = set()

        for current in self.triangle_data:
            if not isinstance(current, dict):
                continue
            record = _normalize_triangle_trade_record(current)
            if record['order_key'] in existing_keys:
                continue
            existing_keys.add(record['order_key'])
            existing_records.append(record)

        added_records = 0
        duplicate_records = 0
        added_close_profit = 0.0
        added_close_count = 0
        added_win_count = 0
        added_lose_count = 0
        for raw_record in raw_records:
            if not isinstance(raw_record, dict):
                continue
            record = _normalize_triangle_trade_record(raw_record)
            if record['order_key'] in existing_keys:
                duplicate_records += 1
                continue
            existing_keys.add(record['order_key'])

            trade_type = str(record.get('trade_type') or '').strip()
            if trade_type in TRIANGLE_OPEN_TYPES:
                _triangle_apply_open_trade(self._triangle_open_positions, record)
            elif _trade_type_matches(trade_type, TRIANGLE_CLOSE_TYPES):
                computed_pnl = _triangle_apply_close_trade(self._triangle_open_positions, record, update_record=True)
                if computed_pnl is not None:
                    added_close_profit += _to_float(computed_pnl, 0.0)
                    added_close_count += 1
                    if computed_pnl > 0:
                        added_win_count += 1
                    elif computed_pnl < 0:
                        added_lose_count += 1

            existing_records.insert(0, record)
            added_records += 1

        summary = self.triangle_summary if isinstance(self.triangle_summary, dict) else {}
        initial_funds = _to_float(summary.get('initial_funds', trade_data.get('initial_funds', 0.0) if isinstance(trade_data, dict) else 0.0), 0.0)

        if isinstance(trade_data, dict) and isinstance(trade_data.get('round_record'), dict):
            self.triangle_rounds.insert(0, trade_data['round_record'])
        if isinstance(trade_data, dict) and isinstance(trade_data.get('round_records'), list):
            self.triangle_rounds = trade_data['round_records']

        if len(existing_records) > MAX_TRIANGLE_RECORDS:
            del existing_records[MAX_TRIANGLE_RECORDS:]

        self.triangle_data = existing_records
        current_total_realized_pnl = _to_float(summary.get('total_realized_pnl', summary.get('total_profit', 0.0)), 0.0) + added_close_profit
        round_profit = _sum_triangle_round_profit(self.triangle_rounds)
        current_return_rate = (current_total_realized_pnl / initial_funds * 100) if initial_funds > 0 else 0.0
        current_funds = initial_funds + current_total_realized_pnl

        updated_summary = dict(summary)
        updated_summary.update({
            'initial_funds': round(initial_funds, 4),
            'total_realized_pnl': round(current_total_realized_pnl, 4),
            'current_funds': round(current_funds, 4),
            'total_return_rate': round(current_return_rate, 6),
            'total_profit': round(current_total_realized_pnl, 4),
            'total_profit_all': round(current_total_realized_pnl + round_profit, 4),
            'retained_record_count': len(existing_records),
            'close_trade_count': int(_to_float(summary.get('close_trade_count', 0), 0.0)) + added_close_count,
            'win_trades': int(_to_float(summary.get('win_trades', 0), 0.0)) + added_win_count,
            'lose_trades': int(_to_float(summary.get('lose_trades', 0), 0.0)) + added_lose_count,
        })

        if 'archived_realized_pnl' not in updated_summary:
            updated_summary['archived_realized_pnl'] = 0.0

        self.triangle_summary = updated_summary
        self.strategy_status['triangle'] = '运行'
        if signal_id:
            self._triangle_signal_ids.add(signal_id)

        self.update_global_data()
        latest_record = existing_records[0] if existing_records else {}
        latest_symbol = latest_record.get('symbol', '-') if isinstance(latest_record, dict) else '-'
        latest_account = latest_record.get('account_label', '-') if isinstance(latest_record, dict) else '-'
        latest_type = latest_record.get('trade_type', '-') if isinstance(latest_record, dict) else '-'
        latest_pnl = _to_float(latest_record.get('order_pnl'), 0.0) if isinstance(latest_record, dict) else 0.0
        print(
            f"三角更新 | 新增:{added_records} 重复:{duplicate_records} 最新:{latest_account}/{latest_symbol}/{latest_type} "
            f"订单盈亏:{latest_pnl:.4f}USDT"
        )

        # 保存三角策略数据到本地文件
        save_triangle_data({
            'trade_records': self.triangle_data,
            'round_records': self.triangle_rounds,
            'summary': self.triangle_summary,
        })

    def update_lead_data(self, data):
        if not isinstance(self.lead_data, dict):
            self.lead_data = load_lead_data()
        self.lead_data.setdefault('trade_records', [])
        self.lead_data.setdefault('summary', {})

        raw_records = data.get('trade_records') if isinstance(data, dict) and isinstance(data.get('trade_records'), list) else [data]
        existing_records = []
        existing_keys = set()

        for current in self.lead_data.get('trade_records', []):
            if not isinstance(current, dict):
                continue
            record = _normalize_lead_trade_record(current)
            if record['order_key'] in existing_keys:
                continue
            existing_keys.add(record['order_key'])
            existing_records.append(record)

        added_records = 0
        duplicate_records = 0
        for raw_record in raw_records:
            if not isinstance(raw_record, dict):
                continue
            record = _normalize_lead_trade_record(raw_record)
            if record['order_key'] in existing_keys:
                duplicate_records += 1
                continue
            existing_keys.add(record['order_key'])
            existing_records.insert(0, record)
            added_records += 1

        summary = self.lead_data.get('summary', {}) if isinstance(self.lead_data.get('summary'), dict) else {}
        initial_funds = _to_float(summary.get('initial_funds', data.get('initial_funds', 0.0) if isinstance(data, dict) else 0.0), 0.0)
        archived_realized_pnl = _to_float(summary.get('archived_realized_pnl', 0.0), 0.0)
        pnl_offset = _to_float(summary.get('pnl_offset', 0.0), 0.0)

        _finalize_lead_records(existing_records)

        if len(existing_records) > MAX_LEAD_RECORDS:
            dropped_records = existing_records[MAX_LEAD_RECORDS:]
            archived_realized_pnl += sum(
                _to_float(record.get('order_pnl'), _extract_triangle_profit_delta(record) or 0.0)
                for record in dropped_records
                if isinstance(record, dict)
            )
            del existing_records[MAX_LEAD_RECORDS:]

        _finalize_lead_records(existing_records)

        self.lead_data = {
            'summary': _build_lead_summary(
                existing_records,
                initial_funds=initial_funds,
                archived_realized_pnl=archived_realized_pnl,
                pnl_offset=pnl_offset,
            ),
            'trade_records': existing_records,
        }
        self.strategy_status['lead'] = '运行'

        latest_record = existing_records[0] if existing_records else {}
        latest_symbol = latest_record.get('symbol', '-') if isinstance(latest_record, dict) else '-'
        latest_account = latest_record.get('account_label', '-') if isinstance(latest_record, dict) else '-'
        latest_type = latest_record.get('trade_type', '-') if isinstance(latest_record, dict) else '-'
        latest_pnl = _to_float(latest_record.get('order_pnl'), 0.0) if isinstance(latest_record, dict) else 0.0
        print(
            f"带单更新 | 新增:{added_records} 重复:{duplicate_records} 最新:{latest_account}/{latest_symbol}/{latest_type} "
            f"订单盈亏:{latest_pnl:.4f}USDT"
        )

        self.update_global_data()
        save_lead_data(self.lead_data)
        if _sync_total_profit_from_lead(self.total_profit_data, self.lead_data):
            self._save_total_profit_data()
            self.update_global_data()

    def apply_lead_actuals(self, payload):
        """交易所实际成交回填（2026-10-18）：按 order_id(+account_id) 匹配记录并写入 actual_*。

        数据源 = TradeSync 拉取的 Binance userTrades（实际手续费/实际已实现/分腿）。
        返回命中记录数（0 = 尚未有该订单记录或已回填过）。"""
        if not isinstance(self.lead_data, dict):
            self.lead_data = load_lead_data()
        order_id = str((payload or {}).get('order_id') or '').strip()
        if not order_id:
            return 0
        account_id = str((payload or {}).get('account_id') or '').strip()
        records = self.lead_data.get('trade_records')
        if not isinstance(records, list):
            return 0
        matched = 0
        for record in records:
            if not isinstance(record, dict):
                continue
            if str(record.get('order_id') or '') != order_id:
                continue
            if account_id and str(record.get('account_id') or '') != account_id:
                continue
            record['actual_net_pnl'] = _to_float(payload.get('actual_net_pnl'), None)
            record['actual_realized_pnl'] = _to_float(payload.get('realized_pnl'), None)
            record['actual_commission'] = _to_float(payload.get('commission_quote'), None)
            record['actual_commission_asset'] = 'USDT'
            other = payload.get('commission_other_asset')
            record['actual_commission_other'] = other if isinstance(other, dict) else {}
            record['actual_filled_qty'] = _to_float(payload.get('filled_qty'), None)
            record['actual_avg_price'] = _to_float(payload.get('avg_price'), None)
            record['actual_fills'] = int(_to_float(payload.get('fills'), 0.0) or 0) or None
            record['actual_source'] = str(payload.get('source') or 'exchange')
            record['actual_updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            matched += 1
        if not matched:
            return 0
        summary = self.lead_data.get('summary', {}) if isinstance(self.lead_data.get('summary'), dict) else {}
        _finalize_lead_records(records)
        self.lead_data = {
            'summary': _build_lead_summary(
                records,
                initial_funds=_to_float(summary.get('initial_funds', 0.0), 0.0),
                archived_realized_pnl=_to_float(summary.get('archived_realized_pnl', 0.0), 0.0),
                pnl_offset=_to_float(summary.get('pnl_offset', 0.0), 0.0),
            ),
            'trade_records': records,
        }
        self.update_global_data()
        save_lead_data(self.lead_data)
        if _sync_total_profit_from_lead(self.total_profit_data, self.lead_data):
            self._save_total_profit_data()
            self.update_global_data()
        return matched

    def _save_total_profit_data(self):
        """保存 total_profit.json（剔除运行时派生的 profit_summary 字段）。"""
        if not isinstance(self.total_profit_data, dict):
            return
        payload = {
            key: value
            for key, value in self.total_profit_data.items()
            if key != 'profit_summary'
        }
        _save_json_if_changed(os.path.join(data_dir, 'total_profit.json'), payload, '总盈利数据')

    def update_arbitrage_data(self, data):
        """更新套利数据：仅以单笔订单的 net_profit 作为总额计算来源。"""
        arbitrage_data_file = os.path.join(data_dir, 'arbitrage_trades.json')
        existing_data = {}
        if os.path.exists(arbitrage_data_file):
            try:
                with open(arbitrage_data_file, 'r', encoding='utf-8') as f:
                    existing_data = json.load(f)
            except Exception as e:
                print(f"读取套利策略数据文件异常: {e}")

        def build_record(detail):
            symbol = detail.get('symbol', 'UNKNOWN')
            close_time = detail.get('close_time_cn') or detail.get('timestamp') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            close_order_id = detail.get('close_order_id') or detail.get('order_id')
            order_id = str(close_order_id) if close_order_id else f"{symbol}_{close_time}"
            return {
                'symbol': symbol,
                'open_side': detail.get('open_side', 'SELL'),
                'quantity': _to_float(detail.get('open_executed_qty', detail.get('quantity', 0))),
                'open_price': _to_float(detail.get('open_avg_price', detail.get('open_price', 0))),
                'close_price': _to_float(detail.get('close_avg_price', detail.get('close_price', 0))),
                'net_profit': _to_float(detail.get('net_profit', 0)),
                'timestamp': close_time,
                'order_id': order_id
            }

        if not isinstance(self.arbitrage_data, dict):
            self.arbitrage_data = {}
        self.arbitrage_data.setdefault('trade_records', [])
        self.arbitrage_data.setdefault('profit_summary', {})

        # 启动时间只保留首次有效值，避免后续请求覆盖
        self.arbitrage_start_time = (
            existing_data.get('start_time')
            or self.arbitrage_data.get('start_time')
            or data.get('start_time')
        )
        if self.arbitrage_start_time:
            self.arbitrage_data['start_time'] = self.arbitrage_start_time

        incoming_summary = data.get('profit_summary', {}) if isinstance(data.get('profit_summary'), dict) else {}
        current_summary = self.arbitrage_data.get('profit_summary', {}) if isinstance(self.arbitrage_data.get('profit_summary'), dict) else {}
        existing_summary = existing_data.get('profit_summary', {}) if isinstance(existing_data.get('profit_summary'), dict) else {}

        # 初始资金优先使用本地已落盘的值，其次才使用请求中的值
        initial_funds = _to_float(
            existing_summary.get(
                'initial_funds',
                current_summary.get('initial_funds', incoming_summary.get('initial_funds', 500.0))
            ),
            500.0
        )

        # 先规范化已有记录并按 order_id 去重
        normalized_records = []
        existing_ids = set()
        for record in self.arbitrage_data.get('trade_records', []):
            normalized = build_record(record)
            if normalized['order_id'] in existing_ids:
                continue
            existing_ids.add(normalized['order_id'])
            normalized_records.append(normalized)
        self.arbitrage_data['trade_records'] = normalized_records

        # 只接收订单明细，汇总完全由订单 net_profit 自动重算
        incoming_records = data.get('trade_details') or data.get('trade_records') or []
        added_records = 0
        duplicate_records = 0
        added_symbols = []

        for detail in incoming_records:
            record = build_record(detail)
            if record['order_id'] in existing_ids:
                duplicate_records += 1
                continue
            existing_ids.add(record['order_id'])
            self.arbitrage_data['trade_records'].append(record)
            added_records += 1
            added_symbols.append(record['symbol'])

        archived_net_profit = _to_float(
            current_summary.get('archived_net_profit', existing_summary.get('archived_net_profit', 0.0)),
            0.0
        )

        # 套利记录按最新优先保留尾部，被裁剪部分的利润并入归档，保证累计收益不丢失
        records = self.arbitrage_data['trade_records']
        if len(records) > MAX_ARBITRAGE_RECORDS:
            drop_count = len(records) - MAX_ARBITRAGE_RECORDS
            dropped_records = records[:drop_count]
            archived_net_profit += sum(_to_float(item.get('net_profit', 0.0)) for item in dropped_records)
            del records[:drop_count]

        retained_net_profit = sum(_to_float(record.get('net_profit', 0.0)) for record in records)
        total_net_profit = archived_net_profit + retained_net_profit
        total_margin = initial_funds + total_net_profit
        total_return_rate = (total_net_profit / initial_funds * 100) if initial_funds > 0 else 0.0

        profit_summary = {
            'total_net_profit': round(total_net_profit, 4),
            'initial_funds': initial_funds,
            'total_margin': round(total_margin, 4),
            'total_return_rate': round(total_return_rate, 6),
            'archived_net_profit': round(archived_net_profit, 4),
            'retained_record_count': len(records)
        }

        # 非核心扩展字段只做透传，不参与总额计算
        for key in ['yearly_return_rate', 'yearly_return_profit', 'round_net_profit', 'round_return_rate']:
            if key in incoming_summary:
                profit_summary[key] = incoming_summary[key]
            elif key in current_summary:
                profit_summary[key] = current_summary[key]
            elif key in existing_summary:
                profit_summary[key] = existing_summary[key]

        self.arbitrage_data['profit_summary'] = profit_summary

        symbol_summary = ','.join(added_symbols[:5]) if added_symbols else '无新增交易'
        if len(added_symbols) > 5:
            symbol_summary += f" 等{len(added_symbols)}个"

        new_profit = sum(_to_float(record.get('net_profit', 0.0)) for record in self.arbitrage_data['trade_records'][-added_records:]) if added_records > 0 else 0.0
        print(
            f"套利更新 | 收到:{len(incoming_records)} 新增:{added_records} 重复:{duplicate_records} "
            f"新增净收益:{new_profit:.4f}USDT"
        )
        print(
            f"套利汇总 | 交易对:{symbol_summary} 总盈利:{total_net_profit:.4f}USDT "
            f"总保证金:{total_margin:.4f}USDT 收益率:{total_return_rate:.6f}%"
        )

        self.update_global_data()
        save_arbitrage_data(self.arbitrage_data)
    
    def update_strategy_status(self, strategy, status):
        if strategy in self.strategy_status:
            self.strategy_status[strategy] = status
            self.update_global_data()
            return True
        return False
    
    def update_market_data(self, data):
        if 'alpha_engine_valuation' in data:
            self.market_data['alpha_engine_valuation'] = data['alpha_engine_valuation']
        if 'alpha_engine_ma' in data:
            self.market_data['alpha_engine_ma'] = data['alpha_engine_ma']
        if 'ahr999' in data:
            self.market_data['ahr999'] = data['ahr999']
        if 'fear_greed' in data:
            self.market_data['fear_greed'] = data['fear_greed']
        if 'btc_price' in data:
            self.market_data['btc_price'] = data['btc_price']
        self.update_global_data()
        return True

    def update_post_feed(self):
        """从本地 post_feed.json 重载发帖数据 (用户手动编辑后刷新)。"""
        new_feed = load_promo_posts()
        old_snapshot = json.dumps(self.post_feed, ensure_ascii=False, sort_keys=True)
        new_snapshot = json.dumps(new_feed, ensure_ascii=False, sort_keys=True)
        if old_snapshot != new_snapshot:
            self.post_feed = new_feed
            self.update_global_data()
            return True
        return False

    def add_post_to_feed(self, post):
        """接收一条新帖, 追加/去重到 post_feed, 保存并推送。"""
        if not isinstance(post, dict):
            return False
        content = str(post.get('content') or '').strip()
        if not content:
            return False

        item = _normalize_post_record(post, str(post.get('source') or 'promo').strip() or 'promo')
        if not item:
            return False

        # 去重: 同 label + 同 timestamp + 同 post_type 视为重复
        new_key = (str(item.get('label') or ''), str(item.get('timestamp') or ''), str(item.get('post_type') or ''))
        for existing in self.post_feed:
            ekey = (str(existing.get('label') or ''), str(existing.get('timestamp') or ''), str(existing.get('post_type') or ''))
            if ekey == new_key:
                return False

        self.post_feed.append(item)
        self.post_feed.sort(key=_post_sort_key)
        if len(self.post_feed) > 500:
            self.post_feed = self.post_feed[-500:]
        save_post_feed(self.post_feed)
        self.update_global_data()
        return True
    
    def update_top_data(self, data):
        top = self.bottom_top_data.setdefault('top', {})
        for key in ('position_status', 'position_side', 'direction', 'position_quantity',
                    'position_avg_price', 'position_symbol', 'trade_records', 'status'):
            if key in data:
                top[key] = data[key]
        self.strategy_status['top'] = top.get('status', '持仓')
        self.update_global_data()
        save_bottom_top_data(self.bottom_top_data)
        return True

    def add_top_bottom_trade(self, record):
        """追加一条摸顶摸底记录（AutoDCA 定投/止盈同步用）。

        去重键：source + plan_id + cycle + quantity + avg_price(+ slot) + is_closed。
        同一 cycle 内可能多次加仓（数量/均价不同），不能只用 cycle 去重。
        """
        if not isinstance(record, dict):
            return False
        source = str(record.get('source') or '').strip()
        plan_id = str(record.get('plan_id') or '').strip()
        cycle = str(record.get('cycle_id') or record.get('slot') or '').strip()
        quantity = str(record.get('quantity') or '').strip()
        avg_price = str(record.get('avg_price') or record.get('price') or '').strip()
        slot = str(record.get('slot') or record.get('executed_at') or '').strip()
        bottom = self.bottom_top_data.setdefault('bottom', {})
        records = bottom.setdefault('trade_records', [])
        if source and plan_id:
            for item in records:
                if (str(item.get('source') or '') == source
                        and str(item.get('plan_id') or '') == plan_id
                        and str(item.get('cycle_id') or item.get('slot') or '') == cycle
                        and str(item.get('quantity') or '') == quantity
                        and str(item.get('avg_price') or item.get('price') or '') == avg_price
                        and str(item.get('slot') or item.get('executed_at') or '') == slot
                        and bool(item.get('is_closed')) == bool(record.get('is_closed'))):
                    return False
        payload = dict(record)
        payload.setdefault('id', max([int(item.get('id') or 0) for item in records] + [0]) + 1)
        records.append(payload)
        save_bottom_top_data(self.bottom_top_data)
        self.update_global_data()
        return True

    def update_spot_data(self, data):
        for key in ('position_status', 'position_quantity', 'position_avg_price', 'position_symbol', 'trade_records', 'status'):
            if key in data:
                self.spot_data[key] = data[key]
        self.strategy_status['spot'] = self.spot_data.get('status', '清仓')
        self.update_global_data()
        save_spot_data(self.spot_data)
        return True

    def update_top_bottom_summary(self, data):
        """AutoDCA 计划摘要同步：只把 AHR999 定投仓位写入 bottom_top_trades.json 的 bottom.ahr999。

        现货持仓在 spot_trades.json，单独维护；其它定投计划的摘要直接忽略。
        """
        if not isinstance(data, dict):
            return False
        plan_id = str(data.get('plan_id') or '').strip()
        if not plan_id.startswith('ahr999_'):
            return False

        direction = str(data.get('direction') or '').strip().lower()
        summary = {
            'plan_id': plan_id,
            'symbol': str(data.get('position_symbol') or '').strip(),
            'status': str(data.get('position_status') or '').strip(),
            'position_quantity': _to_float(data.get('position_quantity'), 0.0),
            'position_avg_price': _to_float(data.get('position_avg_price'), 0.0),
            'position_side': 'long' if direction == 'long' else direction,
            'execution_mode': str(data.get('execution_mode') or '').strip(),
            'execution_mode_text': str(data.get('execution_mode_text') or '').strip(),
            'strategy_label': str(data.get('strategy_label') or '').strip(),
            'alpha_gate_below': _to_float(data.get('alpha_gate_below'), None),
            'alpha_value': _to_float(data.get('alpha_value'), None),
            'alpha_label': str(data.get('alpha_label') or '').strip(),
            'dca_progress': _to_float(data.get('dca_progress'), 0.0),
            'remaining_quantity': _to_float(data.get('remaining_quantity'), 0.0),
            'next_due_time': str(data.get('next_due_time') or '').strip(),
        }

        bottom = self.bottom_top_data.setdefault('bottom', {})
        current = bottom.get('ahr999')
        if isinstance(current, dict):
            previous = {key: value for key, value in current.items() if key != 'updated_at'}
            if previous == summary:
                return False
        summary['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        bottom['ahr999'] = summary
        bottom['status'] = summary['status']
        save_bottom_top_data(self.bottom_top_data)
        self.update_global_data()
        return True
    
    def get_all_data(self):
        bottom = dict(self.bottom_top_data.get('bottom') or {})
        bottom['ahr999'] = merge_ahr_grid_position(bottom.get('ahr999'))
        bottom_top = dict(self.bottom_top_data)
        bottom_top['bottom'] = bottom
        return {
            'triangle': self.triangle_data,
            'triangle_rounds': self.triangle_rounds,
            'triangle_summary': self.triangle_summary,
            'lead': self.lead_data,
            'arbitrage': self.arbitrage_data,
            'total_profit': self.total_profit_data,
            'top': self.bottom_top_data.get('top', {}),
            'bottom': bottom,
            'spot': self.spot_data,
            'bottom_top': bottom_top,
            'strategy_status': self.strategy_status,
            'market_data': self.market_data,
            **_post_feed_payload(self.post_feed),
            'arbitrage_start_time': self.arbitrage_start_time
        }

# 初始化数据存储
data_storage = DataStorage()

# 启动文件更新检查线程
file_update_thread = threading.Thread(target=check_file_updates, daemon=True)
file_update_thread.start()

# 启动获取 BTC 价格的线程
btc_price_thread = threading.Thread(target=fetch_btc_price, daemon=True)
btc_price_thread.start()

# WebSocket 事件处理
@socketio.on('connect')
def handle_connect():
    # 登录门禁开启时拒绝未登录的 Socket.IO 连接, 避免绕过登录直接获取数据
    if _login_enabled() and session.get('auth') is not True:
        return False
    # print('Client connected')
    socketio.emit('all_data', data_storage.get_all_data())

@socketio.on('disconnect')
def handle_disconnect():
    pass

# API 端点
@app.route('/api/update_triangle', methods=['POST'])
@require_api_token
def update_triangle_data():
    data = request.json
    if data:
        data_storage.add_triangle_trade(data)
        socketio.emit('all_data', data_storage.get_all_data())
        return jsonify({'status': 'success'})
    return jsonify({'status': 'error'}), 400

@app.route('/api/update_lead', methods=['POST'])
@require_api_token
def update_lead_data():
    data = request.json
    if data:
        data_storage.update_lead_data(data)
        socketio.emit('all_data', data_storage.get_all_data())
        return jsonify({'status': 'success'})
    return jsonify({'status': 'error'}), 400

@app.route('/api/update_lead_actuals', methods=['POST'])
@require_api_token
def update_lead_actuals():
    """TradeSync 回填交易所实际成交（userTrades）：实际手续费/实际已实现/分腿。"""
    payload = request.json or {}
    matched = data_storage.apply_lead_actuals(payload)
    if matched:
        socketio.emit('all_data', data_storage.get_all_data())
    return jsonify({'status': 'success', 'matched': matched})


@app.route('/api/update_arbitrage', methods=['POST'])
@require_api_token
def update_arbitrage_data():
    data = request.json
    if data:
        data_storage.update_arbitrage_data(data)
        socketio.emit('all_data', data_storage.get_all_data())
        return jsonify({'status': 'success'})
    return jsonify({'status': 'error'}), 400

@app.route('/api/update_post_feed', methods=['POST'])
@require_api_token
def update_post_feed():
    """接收 Promo / AlphaEngine 推送的单条帖子, 保存到 post_feed.json 并推送前端。"""
    data = request.json
    if data and isinstance(data, dict):
        added = data_storage.add_post_to_feed(data)
        socketio.emit('post_feed_update', {
            **_post_feed_payload(data_storage.post_feed),
        })
        return jsonify({'status': 'success', 'added': added})
    return jsonify({'status': 'error'}), 400

@app.route('/api/get_post_feed', methods=['GET'])
def get_post_feed():
    """分页读取发帖动态，默认返回最新 20 条，before 用于继续读取更早的帖子。"""
    try:
        limit = int(request.args.get('limit', POST_FEED_PAGE_SIZE))
    except (TypeError, ValueError):
        limit = POST_FEED_PAGE_SIZE
    limit = max(1, min(limit, 50))
    before = str(request.args.get('before') or '').strip()
    posts = data_storage.post_feed if isinstance(data_storage.post_feed, list) else []

    candidates = posts
    if before:
        # 按真实时间过滤: 只返回早于 before 时间戳的帖子
        before_dt = _parse_post_timestamp(before)
        if before_dt is not None:
            candidates = [
                post for post in posts
                if _post_sort_key(post) < (0, before_dt.timestamp())
            ]
        else:
            candidates = [post for post in posts if str(post.get('timestamp') or '') < before]

    page = candidates[-limit:]
    return jsonify({
        'post_feed': page,
        'post_feed_total': len(posts),
        'post_feed_has_more': len(candidates) > len(page),
    })

@app.route('/health')
def health():
    return jsonify({
        'ok': True,
        'service': 'Web',
        'auth_required': bool(str(os.getenv('WEB_API_TOKEN', '') or '').strip()),
    })


@app.route('/api/get_data', methods=['GET'])
def get_data():
    return jsonify(data_storage.get_all_data())

@app.route('/api/update_strategy_status', methods=['POST'])
@require_api_token
def update_strategy_status():
    data = request.json
    if data and 'strategy' in data and 'status' in data:
        success = data_storage.update_strategy_status(data['strategy'], data['status'])
        if success:
            socketio.emit('all_data', data_storage.get_all_data())
            return jsonify({'status': 'success'})
    return jsonify({'status': 'error'}), 400

@app.route('/api/update_market_data', methods=['POST'])
@require_api_token
def update_market_data():
    data = request.json
    if data:
        success = data_storage.update_market_data(data)
        if success:
            socketio.emit('all_data', data_storage.get_all_data())
            return jsonify({'status': 'success'})
    return jsonify({'status': 'error'}), 400

@app.route('/api/update_top', methods=['POST'])
@require_api_token
def update_top_data():
    data = request.json
    if data:
        success = data_storage.update_top_data(data)
        if success:
            socketio.emit('all_data', data_storage.get_all_data())
            return jsonify({'status': 'success'})
    return jsonify({'status': 'error'}), 400

@app.route('/api/add_top_bottom_trade', methods=['POST'])
@require_api_token
def add_top_bottom_trade():
    """AutoDCA 定投/止盈记录 → Web 摸顶摸底模块（append-only，去重）。"""
    data = request.json
    if not isinstance(data, dict):
        return jsonify({'status': 'error', 'message': 'JSON 对象必填'}), 400
    added = data_storage.add_top_bottom_trade(data)
    if added:
        socketio.emit('all_data', data_storage.get_all_data())
    return jsonify({'status': 'success', 'added': bool(added)})


@app.route('/api/update_top_bottom', methods=['POST'])
@require_api_token
def update_top_bottom():
    """AutoDCA 计划摘要同步：仅 AHR999 定投仓位落到 bottom_top_trades.json 的 bottom.ahr999。

    现货持仓在 spot_trades.json，单独维护；非 ahr999_ 计划返回 success/updated=0。
    """
    data = request.json
    if not isinstance(data, dict):
        return jsonify({'status': 'error', 'message': 'JSON 对象必填'}), 400
    updated = data_storage.update_top_bottom_summary(data)
    if updated:
        socketio.emit('all_data', data_storage.get_all_data())
    return jsonify({'status': 'success', 'updated': 1 if updated else 0})


@app.route('/api/update_spot', methods=['POST'])
@app.route('/api/update_bottom', methods=['POST'])
@require_api_token
def update_spot_data():
    data = request.json
    if data:
        success = data_storage.update_spot_data(data)
        if success:
            socketio.emit('all_data', data_storage.get_all_data())
            return jsonify({'status': 'success'})
    return jsonify({'status': 'error'}), 400

# 主页
@app.route('/')
def index():
    return render_template('index.html', health=load_strategy_health(),
                           margin=load_margin_state(),
                           fear_greed=load_fear_greed())


@app.route('/api/margin_status', methods=['GET'])
def api_margin_status():
    """保证金风险监控只读状态（登录门禁由 before_request 统一保护）。"""
    return jsonify(load_margin_state())


@app.route('/api/margin_history', methods=['GET'])
def api_margin_history():
    """保证金历史趋势（只读，登录门禁统一保护）。days=1..30，默认 7。"""
    try:
        days = int(request.args.get('days') or 7)
    except (TypeError, ValueError):
        days = 7
    return jsonify(load_margin_history(days=max(1, min(30, days))))


@app.route('/api/fear_greed', methods=['GET'])
def api_fear_greed():
    """加密恐惧与贪婪指数（Alternative.me，只读；登录门禁统一保护）。"""
    return jsonify(load_fear_greed() or {})


@app.route('/skeleton')
def skeleton():
    """系统功能骨架页（登录门禁自动保护）：功能/支持状态地图。"""
    from system_map import view_model
    return render_template('skeleton.html', system_map=view_model())


def _sentinel_snapshot_paths():
    """Sentinel 快照路径（环境变量 SENTINEL_SNAPSHOT_PATHS，逗号分隔；默认两实例）。"""
    raw = str(os.getenv('SENTINEL_SNAPSHOT_PATHS') or '').strip()
    if raw:
        return [item.strip() for item in raw.split(',') if item.strip()]
    base = os.path.dirname(os.path.abspath(__file__))
    return [os.path.join(base, '..', 'Sentinel', 'data', 'sentinel_snapshot.json'),
            os.path.join(base, '..', 'Sentinel', 'data-um-short', 'sentinel_snapshot.json')]


def _portfolio_view_model(portfolio):
    """R9：Sentinel 快照 portfolio 段 → 页面字符串模型（缺字段一律 '—'）。"""
    if not isinstance(portfolio, dict):
        return None

    def _num(value, pattern):
        try:
            return pattern.format(float(value))
        except (TypeError, ValueError):
            return '—'

    legs = portfolio.get('legs') or {}
    net_ratio = portfolio.get('net_ratio')
    gross_ratio = portfolio.get('gross_ratio')

    def _raw(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    long_num = _raw((legs.get('long') or {}).get('exchange_size'))
    short_num = _raw((legs.get('short') or {}).get('exchange_size'))
    net_num = _raw(portfolio.get('net_size'))
    gross_abs = abs(long_num) + abs(short_num)
    return {
        'status': portfolio.get('status') or 'observe',
        'mode': portfolio.get('mode') or '',
        'net_size': _num(portfolio.get('net_size'), '{:+.6f}'),
        'long_size': _num((legs.get('long') or {}).get('exchange_size'), '{:+.6f}'),
        'short_size': _num((legs.get('short') or {}).get('exchange_size'), '{:+.6f}'),
        'long_size_num': long_num,
        'short_size_num': short_num,
        'net_size_num': net_num,
        'gross_abs_num': gross_abs,
        'net_notional': _num(portfolio.get('net_notional'), '{:+,.0f}'),
        'gross_notional': _num(portfolio.get('gross_notional'), '{:,.0f}'),
        'combined_equity': _num(portfolio.get('combined_equity'), '{:,.2f}'),
        'net_ratio': '—' if net_ratio is None else _num(net_ratio, '{:+.2f}×'),
        'gross_ratio': '—' if gross_ratio is None else _num(gross_ratio, '{:.2f}×'),
        'mark_price': _num(portfolio.get('mark_price'), '{:,.2f}'),
        'reasons': portfolio.get('reasons') or [],
        'status_label': _health_status_label(portfolio.get('status') or 'observe'),
    }


_HEALTH_STATUS_LABELS = {
    'ok': '正常',
    'observe': '观察',
    'yellow': '预警',
    'red': '异常',
    'disabled': '停用',
}

_HEALTH_GATE_LABELS = {
    'g0_order_diff': '订单对账',
    'g1_single_leg': '单腿收益',
    'g2_streak_and_gap': '连亏/空窗',
    'g3_cumulative_band': '收益带',
    'g4_float_and_drawdown': '浮亏/回撤',
    'g5_params_guard': '参数一致性',
    'g6_alignment': '开仓对齐',
    'g7_distribution': '分布健康',
}


def _health_status_label(status):
    status = str(status or 'observe')
    return _HEALTH_STATUS_LABELS.get(status, status)


_HEALTH_EVIDENCE_LABELS = {
    'code_commit': '引擎版本变化',
    'data_sha256': '数据文件变化',
    'params_sha256': '参数哈希不一致',
    'effective_fields': '生效参数对比',
    'anchor_exists': '锚状态',
    'effective_exists': '生效快照',
}


def _health_humanize(text):
    """证据串人话化：检查名转中文，anchor/current 转「锚 X → 现 Y」。"""
    out = str(text or '')
    for prefix, label in _HEALTH_EVIDENCE_LABELS.items():
        if out.startswith(prefix + ':'):
            out = label + '：' + out[len(prefix) + 1:].strip()
            break
    return out.replace('anchor=', '锚 ').replace(' current=', ' → 现 ')


def _format_snapshot_time(value):
    """快照时间 -> 'MM-DD HH:MM'（北京时间）；空/解析失败原样返回。"""
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        stamp = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return text
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone(timedelta(hours=8))).strftime('%m-%d %H:%M')


def _health_guard_display(guard):
    """M1 参数一致性 -> 状态 + 一行详情（避免原始 checks 噪音）。"""
    guard = guard if isinstance(guard, dict) else {}
    status = str(guard.get('status') or 'observe')
    if status == 'ok':
        detail = '锚与生效参数一致'
    elif status == 'disabled':
        detail = '监控未启用'
    else:
        bad = [item for item in (guard.get('checks') or [])
               if isinstance(item, dict) and not item.get('ok')]
        lines = []
        for item in bad[:2]:
            name = str(item.get('name') or '').strip()
            text = str(item.get('detail') or '').strip()
            lines.append(_health_humanize(f'{name}: {text}' if name else text))
        detail = '；'.join([line for line in lines if line]) or '待复核'
    return {'status': status, 'label': _health_status_label(status), 'detail': detail}


def _health_align_display(gate):
    """M2 开仓对齐 -> 无配对样本时只报'暂无配对样本'，有样本才展示关键数字。"""
    gate = gate if isinstance(gate, dict) else {}
    metrics = gate.get('metrics') if isinstance(gate.get('metrics'), dict) else {}
    status = str(gate.get('status') or 'observe')

    def _num(value):
        return None if value is None else float(value)

    pairs_n = int(metrics.get('pairs_n') or 0)
    p90 = _num(metrics.get('latency_p90_seconds'))
    p95 = _num(metrics.get('price_bps_p95'))
    return {
        'status': status, 'label': _health_status_label(status),
        'has_pairs': pairs_n > 0, 'pairs_n': pairs_n,
        'missing': int(metrics.get('replay_missing_n') or 0),
        'extra': int(metrics.get('live_extra_n') or 0),
        'p90': '—' if p90 is None else f'{p90:.0f}s',
        'p95': '—' if p95 is None else f'{abs(p95):.1f}bps',
    }


def _health_dist_display(dist):
    """M3 分布健康 -> 样本进度（图形化）+ 达标后的关键指标。"""
    dist = dist if isinstance(dist, dict) else {}
    sample = dist.get('sample') if isinstance(dist.get('sample'), dict) else {}
    metrics = dist.get('metrics') if isinstance(dist.get('metrics'), dict) else {}
    status = str(dist.get('status') or 'observe')
    n_legs = int(sample.get('n_legs') or 0)
    min_legs = int(sample.get('min_legs') or 10) or 10
    months = float(sample.get('months') or 0.0)
    min_months = float(sample.get('min_months') or 1.0) or 1.0
    adequate = bool(sample.get('adequate'))
    progress = 100.0 if adequate else round(
        min(max(n_legs / min_legs, months / min_months), 1.0) * 100.0, 1)

    def _fmt(value, pattern):
        return None if value is None else pattern.format(float(value))

    items = []
    if adequate:
        for label, value in (
            ('胜率', _fmt(metrics.get('win_rate_pct'), '{:.1f}%')),
            ('盈亏因子', _fmt(metrics.get('profit_factor'), '{:.2f}')),
            ('腿/年', _fmt(metrics.get('legs_per_year'), '{:.1f}')),
            ('最长连亏', None if metrics.get('max_losing_streak') is None
             else str(int(metrics.get('max_losing_streak')))),
            ('持仓中位', _fmt(metrics.get('median_holding_days'), '{:.1f} 天')),
        ):
            if value is not None:
                items.append({'label': label, 'value': value})
    return {
        'status': status, 'label': _health_status_label(status),
        'adequate': adequate, 'progress': progress,
        'sample_text': f'{n_legs}/{min_legs} 腿 · {months:.2f}/{min_months:g} 月',
        'metrics': items,
    }


def _health_direction_display(name, branch):
    """单方向：三个模块（M1/M2/M3）+ 闸门矩阵 + 其余闸门汇总 + 黄/红证据。"""
    branch = branch if isinstance(branch, dict) else {}
    gates = branch.get('gates') if isinstance(branch.get('gates'), dict) else {}
    problems, pending, evidence, ok_n = [], 0, [], 0
    gate_list = []
    for key, gate in gates.items():
        gate = gate if isinstance(gate, dict) else {}
        status = str(gate.get('status') or 'observe')
        gate_list.append({
            'key': key,
            'label': _HEALTH_GATE_LABELS.get(key, key),
            'status': status,
            'status_label': _health_status_label(status),
        })
        if key not in ('g5_params_guard', 'g6_alignment', 'g7_distribution'):
            if status == 'ok':
                ok_n += 1
            elif status in ('yellow', 'red'):
                problems.append({'label': _HEALTH_GATE_LABELS.get(key, key),
                                 'status': status, 'status_label': _health_status_label(status)})
            else:
                pending += 1  # observe/disabled：未判定，不算问题
        if status in ('yellow', 'red'):
            for line in (gate.get('evidence') or [])[:2]:
                evidence.append({'gate': _HEALTH_GATE_LABELS.get(key, key),
                                 'status': status, 'line': _health_humanize(line)})
    gate_list.sort(key=lambda item: item['key'])
    total = len(gate_list)
    gate_stats = {
        'total': total,
        'ok': sum(1 for item in gate_list if item['status'] == 'ok'),
        'observe': sum(1 for item in gate_list if item['status'] in ('observe', 'disabled')),
        'yellow': sum(1 for item in gate_list if item['status'] == 'yellow'),
        'red': sum(1 for item in gate_list if item['status'] == 'red'),
    }
    if total:
        gate_stats.update({
            'ok_pct': round(gate_stats['ok'] / total * 100, 1),
            'observe_pct': round(gate_stats['observe'] / total * 100, 1),
            'yellow_pct': round(gate_stats['yellow'] / total * 100, 1),
            'red_pct': round(gate_stats['red'] / total * 100, 1),
        })
    else:
        gate_stats.update({'ok_pct': 0.0, 'observe_pct': 0.0, 'yellow_pct': 0.0, 'red_pct': 0.0})
    return {
        'name': name,
        'guard': _health_guard_display(branch.get('params_guard')),
        'align': _health_align_display(branch.get('alignment_gate')),
        'dist': _health_dist_display(branch.get('distribution_health')),
        'gates': gate_list,
        'gate_stats': gate_stats,
        'other_ok_n': ok_n,
        'other_pending_n': pending,
        'other_problems': problems,
        'evidence': evidence,
    }


TRADESYNC_WEBHOOK_URL = str(os.getenv('TRADESYNC_WEBHOOK_URL') or '').strip()
TRADESYNC_API_BASE = str(os.getenv('TRADESYNC_API_BASE') or '').strip()
if not TRADESYNC_API_BASE:
    TRADESYNC_API_BASE = TRADESYNC_WEBHOOK_URL.rsplit('/webhook', 1)[0].rstrip('/') or 'http://127.0.0.1:8080'
TRADESYNC_ACCOUNT = str(os.getenv('TRADESYNC_ACCOUNT') or 'binance.um').strip() or 'binance.um'
TRADESYNC_TOKEN = str(os.getenv('TRADESYNC_WEBHOOK_TOKEN') or '').strip()
_POSITION_CACHE = {'ts': 0.0, 'value': None}
POSITION_CACHE_SECONDS = 15.0
GRIDBOT_HISTORY_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'GridBot', 'runtime', 'live_state.json')

MARGIN_STATE_FILE = os.getenv('MARGIN_STATE_FILE') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'logs', 'margin_monitor.json')
MARGIN_HEARTBEAT_FILE = os.getenv('MARGIN_HEARTBEAT_FILE') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'logs', 'margin_monitor.heartbeat')
MARGIN_HISTORY_FILE = os.getenv('MARGIN_HISTORY_FILE') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'logs', 'margin_history.jsonl')
MARGIN_STALE_SECONDS = 300.0
try:
    MARGIN_STALE_SECONDS = float(os.getenv('MARGIN_STALE_SECONDS') or MARGIN_STALE_SECONDS)
except ValueError:
    MARGIN_STALE_SECONDS = 300.0
MARGIN_STATUS_LABELS = {'ok': '正常', 'watch': '关注', 'danger': '危险', 'critical': '危急'}
MARGIN_DRAWDOWN_LABELS = {'ok': '正常', 'watch': '关注', 'danger': '危险', 'critical': '危险'}
MARGIN_STABLE_ASSET_CODES = {'USDT', 'USDC', 'BUSD', 'FDUSD', 'TUSD', 'USDP', 'DAI', 'USD1'}


def _margin_age_seconds(value):
    """ISO 时间戳 / epoch 秒 → 距今秒数；无法解析返回 None。"""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return max(0.0, time.time() - float(value))
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())
    except (TypeError, ValueError):
        return None


def _margin_num(value):
    try:
        return round(float(value), 4) if value is not None else None
    except (TypeError, ValueError):
        return None


def load_margin_state():
    """保证金风险监控状态（只读）：读取 logs/margin_monitor.json 的 last_report。

    监控进程独立于 Web（systemd margin-monitor）；本函数只做只读投影，
    文件缺失/损坏/过期时返回 available=False，不影响页面其他模块。
    """
    empty = {
        'available': False, 'stale': True, 'status': 'unknown', 'status_label': '无数据',
        'level': 'unknown', 'age_seconds': None, 'heartbeat_age_seconds': None,
        'ts': '', 'btc_price': None, 'equity': None, 'available_balance': None,
        'futures_notional': None, 'futures_leverage': None, 'gross_leverage': None,
        'equity_beta': None, 'margin_ratio_pct': None, 'initial_margin_usage_pct': None,
        'liquidation_price': None, 'liquidation_distance_pct': None,
        'maintenance_margin': None, 'mm_source': '', 'positions': [], 'stress': [],
        'stress_ahr_filled': [], 'attribution': [], 'sentiment': None, 'income': None,
        'trend': {}, 'var': None, 'episodes': [], 'recommendations': [], 'reasons': [],
        'btc_collateral': None, 'net_btc_delta': None,
        'unrealized_pnl': None, 'futures_unrealized_pnl': None, 'spot_unrealized_pnl': None,
        'pnl_btc_equiv': None, 'futures_pnl_btc_equiv': None, 'spot_pnl_btc_equiv': None,
        'pre_loss_equity': None, 'pnl_equity_pct': None, 'futures_pnl_equity_pct': None,
        'position_entry_avg': None, 'breakeven_pct': None,
        'spot_cost_avg_price': None, 'spot_cost_basis': None,
        'spot_unrealized_pct': None, 'spot_breakeven_pct': None,
        'stable_assets': [], 'stable_net': None,
        'maintenance_margin_account': None, 'maintenance_margin_tiered': None,
        'drawdown': {}, 'drawdown_level': 'unknown', 'drawdown_label': '—',
        'clusters': {}, 'beta_breakdown': [],
    }
    try:
        with open(MARGIN_STATE_FILE, 'r', encoding='utf-8') as handle:
            state = json.load(handle)
    except (OSError, ValueError, TypeError):
        return empty
    report = state.get('last_report') if isinstance(state, dict) else None
    if not isinstance(report, dict):
        return empty

    metrics = report.get('metrics') if isinstance(report.get('metrics'), dict) else {}
    risk = report.get('risk') if isinstance(report.get('risk'), dict) else {}
    level = str(risk.get('level') or state.get('last_level') or 'ok')
    age = _margin_age_seconds(state.get('last_success_ts'))
    if age is None:
        age = _margin_age_seconds(report.get('ts'))
    heartbeat_age = None
    try:
        with open(MARGIN_HEARTBEAT_FILE, 'r', encoding='utf-8') as handle:
            heartbeat_age = _margin_age_seconds(json.load(handle).get('ts'))
    except (OSError, ValueError, TypeError):
        heartbeat_age = None
    stale = age is None or age > MARGIN_STALE_SECONDS
    if heartbeat_age is None or heartbeat_age > MARGIN_STALE_SECONDS:
        stale = True
    status_label = MARGIN_STATUS_LABELS.get(level, level)
    if stale:
        status_label = f'{status_label}（数据过期）'
    drawdown_level = str(risk.get('drawdown_level') or 'unknown')
    drawdown_label = MARGIN_DRAWDOWN_LABELS.get(drawdown_level, drawdown_level)

    positions = []
    for row in metrics.get('positions') or []:
        if not isinstance(row, dict):
            continue
        positions.append({
            'symbol': row.get('symbol'), 'side': row.get('side'),
            'qty': _margin_num(row.get('qty')), 'entry': _margin_num(row.get('entry')),
            'mark': _margin_num(row.get('mark')), 'notional': _margin_num(row.get('notional')),
            'unrealized_pnl': _margin_num(row.get('unrealized_pnl')),
            'leverage': _margin_num(row.get('leverage')),
        })

    btc_price_val = _margin_num(metrics.get('btc_price'))
    equity_val = _margin_num(metrics.get('equity'))
    futures_unrealized = round(sum(
        float(p.get('unrealized_pnl')) for p in positions
        if p.get('unrealized_pnl') is not None
    ), 4)
    try:
        spot_trade_data = load_spot_data() or {}
    except Exception:
        spot_trade_data = {}
    try:
        spot_avg_price = float(spot_trade_data.get('position_avg_price'))
    except (TypeError, ValueError):
        spot_avg_price = None
    if spot_avg_price is not None:
        spot_avg_price = round(spot_avg_price, 4)
    spot_status = str(spot_trade_data.get('status') or '').strip()
    try:
        spot_qty_live = float(metrics.get('btc_collateral'))
    except (TypeError, ValueError):
        spot_qty_live = 0.0
    spot_cost_basis = None
    spot_unrealized = None
    spot_unrealized_pct = None
    spot_breakeven_pct = None
    spot_pnl_btc_equiv = None
    if (spot_status != '清仓' and spot_avg_price and spot_avg_price > 0
            and spot_qty_live > 0 and btc_price_val):
        spot_cost_basis = round(spot_qty_live * spot_avg_price, 2)
        spot_unrealized = round((btc_price_val - spot_avg_price) * spot_qty_live, 4)
        if spot_cost_basis:
            spot_unrealized_pct = round(spot_unrealized / spot_cost_basis * 100.0, 2)
        spot_breakeven_pct = round((spot_avg_price / btc_price_val - 1.0) * 100.0, 2)
        spot_pnl_btc_equiv = round(spot_unrealized / btc_price_val, 8)
    total_unrealized = round(futures_unrealized + (spot_unrealized or 0.0), 4)
    pre_loss_equity = (
        round(equity_val - futures_unrealized, 4) if equity_val is not None else None
    )
    futures_pnl_btc_equiv = (
        round(futures_unrealized / btc_price_val, 8) if btc_price_val else None
    )
    pnl_btc_equiv = (
        round(total_unrealized / btc_price_val, 8) if btc_price_val else None
    )
    pnl_equity_pct = (
        round(futures_unrealized / pre_loss_equity * 100.0, 2)
        if pre_loss_equity else None
    )
    futures_pnl_equity_pct = pnl_equity_pct
    long_qty_total = 0.0
    long_cost_total = 0.0
    for pos in positions:
        pos_qty = pos.get('qty') or 0.0
        pos_entry = pos.get('entry') or 0.0
        if str(pos.get('side') or '').upper() == 'LONG' and pos_qty > 0 and pos_entry > 0:
            long_qty_total += pos_qty
            long_cost_total += pos_qty * pos_entry
    position_entry_avg = (
        round(long_cost_total / long_qty_total, 4) if long_qty_total else None
    )
    breakeven_pct = (
        round((position_entry_avg / btc_price_val - 1.0) * 100.0, 2)
        if position_entry_avg and btc_price_val else None
    )

    def _stress_rows(rows):
        out = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            out.append({
                'price': _margin_num(row.get('price')),
                'is_current': bool(row.get('is_current')),
                'equity': _margin_num(row.get('equity')),
                'margin_ratio_pct': _margin_num(row.get('margin_ratio_pct')),
                'liquidation_distance_pct': _margin_num(row.get('liquidation_distance_pct')),
                'position_pnl': {str(k): _margin_num(v)
                                 for k, v in (row.get('position_pnl') or {}).items()},
            })
        return out

    attribution = []
    raw_attribution = report.get('attribution')
    if isinstance(raw_attribution, dict):
        items = raw_attribution.values()
    elif isinstance(raw_attribution, list):
        items = raw_attribution
    else:
        items = []
    for item in items:
        if not isinstance(item, dict):
            continue
        budget = item.get('budget') if isinstance(item.get('budget'), dict) else {}
        notional = _margin_num(item.get('notional'))
        max_notional = _margin_num(budget.get('max_notional'))
        used_pct = None
        if notional is not None and max_notional:
            used_pct = round(notional / max_notional * 100.0, 2)
        name = item.get('name') or ''
        raw_pnl = _margin_num(item.get('unrealized_pnl'))
        if name == 'spot' and spot_unrealized is not None:
            # 现货浮亏按现货模块成本均价（position_avg_price）与账户实际 BTC 数量折算。
            item_pnl = spot_unrealized
            row_pnl_btc = spot_pnl_btc_equiv
            row_pnl_pct = spot_unrealized_pct
            row_pct_basis = 'cost'
        else:
            item_pnl = raw_pnl
            row_pnl_btc = (
                round(item_pnl / btc_price_val, 8)
                if item_pnl is not None and btc_price_val else None
            )
            row_pnl_pct = (
                round(item_pnl / pre_loss_equity * 100.0, 2)
                if item_pnl is not None and pre_loss_equity else None
            )
            row_pct_basis = 'equity'
        attribution.append({
            'name': name,
            'symbols': item.get('symbols') or [],
            'qty': _margin_num(item.get('qty')),
            'notional': notional,
            'unrealized_pnl': item_pnl,
            'pnl_btc_equiv': row_pnl_btc,
            'pnl_equity_pct': row_pnl_pct,
            'pnl_pct_basis': row_pct_basis,
            'margin_est': _margin_num(item.get('margin_est')),
            'beta_contribution': _margin_num(item.get('beta_contribution')),
            'breaches': item.get('breaches') or [],
            'budget': budget,
            'max_notional': max_notional,
            'used_pct': used_pct,
        })
    attribution.sort(key=lambda item: -(item.get('notional') or 0))

    sentiment = report.get('sentiment') if isinstance(report.get('sentiment'), dict) else None
    if sentiment:
        sentiment = {
            'value': _margin_num(sentiment.get('value')),
            'classification': sentiment.get('classification') or '',
            'as_of': sentiment.get('as_of') or '',
            'source': sentiment.get('source') or '',
            'throttle': {
                'factor': _margin_num((sentiment.get('throttle') or {}).get('factor')),
                'reason': (sentiment.get('throttle') or {}).get('reason') or '',
            },
        }
    income = report.get('income') if isinstance(report.get('income'), dict) else None
    if income:
        income = {
            'funding_7d': _margin_num(income.get('funding_7d')),
            'interest_7d': _margin_num(income.get('interest_7d')),
            'commission_7d': _margin_num(income.get('commission_7d')),
            'total_7d': _margin_num(income.get('total_7d')),
        }
    trend = report.get('trend') if isinstance(report.get('trend'), dict) else {}

    raw_drawdown = report.get('drawdown') if isinstance(report.get('drawdown'), dict) else {}
    drawdown = {
        'equity_peak': _margin_num(raw_drawdown.get('equity_peak')),
        'drawdown_pct': _margin_num(raw_drawdown.get('drawdown_pct')),
        'max_drawdown_pct': _margin_num(raw_drawdown.get('max_drawdown_pct')),
        'drawdown_amount': _margin_num(raw_drawdown.get('drawdown_amount')),
        'daily_pnl': _margin_num(raw_drawdown.get('daily_pnl')),
        'daily_pnl_pct': _margin_num(raw_drawdown.get('daily_pnl_pct')),
        'baseline_equity': _margin_num(raw_drawdown.get('baseline_equity')),
    }
    raw_clusters = report.get('clusters') if isinstance(report.get('clusters'), dict) else {}
    clusters = {
        'btc_long_beta': _margin_num(raw_clusters.get('btc_long_beta')),
        'btc_short_beta': _margin_num(raw_clusters.get('btc_short_beta')),
        'net_beta': _margin_num(raw_clusters.get('net_beta')),
        'members': raw_clusters.get('members') or [],
    }
    beta_breakdown = [
        {
            'name': item.get('name') or '',
            'beta': item.get('beta_contribution'),
            'qty': item.get('qty'),
            'notional': item.get('notional'),
            'unrealized_pnl': item.get('unrealized_pnl'),
            'direction': 'long' if (item.get('beta_contribution') or 0) >= 0 else 'short',
        }
        for item in attribution
    ]

    stable_assets = []
    for asset in metrics.get('assets') or []:
        if not isinstance(asset, dict):
            continue
        code = str(asset.get('asset') or '').upper()
        if code not in MARGIN_STABLE_ASSET_CODES:
            continue
        balance = _margin_num(asset.get('wallet_balance'))
        if balance is None or abs(balance) < 1e-12:
            continue
        stable_assets.append({
            'asset': code,
            'balance': round(balance, 8),
            'usd_value': round(balance, 2),
            'is_negative': balance < 0,
        })
    stable_assets.sort(key=lambda item: item['asset'])
    stable_net = (
        round(sum(item['usd_value'] for item in stable_assets), 2)
        if stable_assets else None
    )

    return {
        'available': True,
        'stale': stale,
        'status': level,
        'status_label': status_label,
        'level': level,
        'age_seconds': _margin_num(age),
        'heartbeat_age_seconds': _margin_num(heartbeat_age),
        'ts': report.get('ts') or '',
        'btc_price': _margin_num(metrics.get('btc_price')),
        'equity': _margin_num(metrics.get('equity')),
        'available_balance': _margin_num(metrics.get('available')),
        'futures_notional': _margin_num(metrics.get('futures_notional')),
        'futures_leverage': _margin_num(metrics.get('futures_leverage')),
        'gross_leverage': _margin_num(metrics.get('gross_leverage')),
        'equity_beta': _margin_num(metrics.get('equity_beta')),
        'margin_ratio_pct': _margin_num(metrics.get('margin_ratio_pct')),
        'initial_margin_usage_pct': _margin_num(metrics.get('initial_margin_usage_pct')),
        'liquidation_price': _margin_num(metrics.get('liquidation_price_estimate')),
        'liquidation_distance_pct': _margin_num(metrics.get('liquidation_distance_pct')),
        'maintenance_margin': _margin_num(
            (metrics.get('maintenance_margin_tiered')
             if metrics.get('mm_source') == 'tiered'
             and metrics.get('maintenance_margin_tiered') is not None
             else metrics.get('maintenance_margin'))),
        'maintenance_margin_account': _margin_num(metrics.get('maintenance_margin')),
        'maintenance_margin_tiered': _margin_num(metrics.get('maintenance_margin_tiered')),
        'mm_source': metrics.get('mm_source') or '',
        'positions': positions,
        'stress': _stress_rows(report.get('stress')),
        'stress_ahr_filled': _stress_rows(report.get('stress_ahr_filled')),
        'attribution': attribution,
        'sentiment': sentiment,
        'income': income,
        'trend': trend,
        'var': report.get('var') if isinstance(report.get('var'), dict) else None,
        'episodes': report.get('episodes') or [],
        'recommendations': report.get('recommendations') or [],
        'reasons': risk.get('reasons') or [],
        'btc_collateral': _margin_num(metrics.get('btc_collateral')),
        'net_btc_delta': _margin_num(metrics.get('net_btc_delta')),
        'unrealized_pnl': total_unrealized,
        'futures_unrealized_pnl': futures_unrealized,
        'spot_unrealized_pnl': spot_unrealized,
        'pnl_btc_equiv': pnl_btc_equiv,
        'futures_pnl_btc_equiv': futures_pnl_btc_equiv,
        'spot_pnl_btc_equiv': spot_pnl_btc_equiv,
        'pre_loss_equity': pre_loss_equity,
        'pnl_equity_pct': pnl_equity_pct,
        'futures_pnl_equity_pct': futures_pnl_equity_pct,
        'position_entry_avg': position_entry_avg,
        'breakeven_pct': breakeven_pct,
        'spot_cost_avg_price': spot_avg_price if spot_cost_basis is not None else None,
        'spot_cost_basis': spot_cost_basis,
        'spot_unrealized_pct': spot_unrealized_pct,
        'spot_breakeven_pct': spot_breakeven_pct,
        'stable_assets': stable_assets,
        'stable_net': stable_net,
        'drawdown': drawdown,
        'drawdown_level': drawdown_level,
        'drawdown_label': drawdown_label,
        'clusters': clusters,
        'beta_breakdown': beta_breakdown,
    }


def _margin_history_epoch(row):
    """历史点的 epoch 时间；优先 ts_epoch，回退解析 ISO ts。"""
    raw = row.get('ts_epoch')
    if raw is not None:
        try:
            value = float(raw)
            if value == value and abs(value) != float('inf'):
                return value
        except (TypeError, ValueError):
            pass
    text = str(row.get('ts') or '').strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError):
        return None


def load_margin_history(days=7, limit=50000):
    """只读读取 logs/margin_history.jsonl，返回降采样后的趋势序列。"""
    try:
        days = max(1, min(30, int(days or 7)))
    except (TypeError, ValueError):
        days = 7
    empty = {'available': False, 'days': days, 'count': 0, 'points': []}
    try:
        with open(MARGIN_HISTORY_FILE, 'r', encoding='utf-8') as handle:
            lines = handle.readlines()[-max(1, int(limit or 50000)):]
    except (OSError, ValueError, TypeError):
        return empty
    cutoff = time.time() - days * 86400
    points = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(row, dict):
            continue
        ts = _margin_history_epoch(row)
        if ts is None or ts < cutoff:
            continue
        points.append({
            'ts': row.get('ts') or '',
            'ts_epoch': ts,
            'equity': _margin_num(row.get('equity')),
            'equity_peak': _margin_num(row.get('equity_peak')),
            'drawdown_pct': _margin_num(row.get('drawdown_pct')),
            'daily_pnl_pct': _margin_num(row.get('daily_pnl_pct')),
            'equity_beta': _margin_num(row.get('equity_beta')),
            'margin_ratio_pct': _margin_num(row.get('margin_ratio_pct')),
            'liquidation_distance_pct': _margin_num(row.get('liquidation_distance_pct')),
            'btc_price': _margin_num(row.get('btc_price')),
        })
    points.sort(key=lambda item: item['ts_epoch'])
    if len(points) > 240:
        step = (len(points) - 1) / 239.0
        sampled = [points[int(i * step)] for i in range(239)]
        sampled.append(points[-1])
        points = sampled
    return {'available': bool(points), 'days': days, 'count': len(points), 'points': points}


def _position_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def load_um_btcusdc_position():
    """只读 TradeSync UM 账户的 BTCUSDC 多头持仓；15s 缓存，失败返回 None。

    AHR999 仓位已移到 BTCUSDC，原做多库存已并入 AHR；
    统计口径以交易所 position_amt/entry_price/unrealized_pnl 为准。
    """
    if not TRADESYNC_TOKEN:
        return None
    now = time.time()
    cached = _POSITION_CACHE.get('value')
    if cached is not None and now - float(_POSITION_CACHE.get('ts') or 0) < POSITION_CACHE_SECONDS:
        return cached
    try:
        response = requests.get(
            f'{TRADESYNC_API_BASE}/account/positions',
            params={'account': TRADESYNC_ACCOUNT},
            headers={'X-Webhook-Token': TRADESYNC_TOKEN},
            timeout=5,
        )
        if response.status_code != 200:
            return cached
        payload = response.json()
    except Exception:
        return cached
    positions = payload.get('positions') if isinstance(payload, dict) else None
    if not isinstance(positions, list):
        return cached
    for row in positions:
        if not isinstance(row, dict):
            continue
        if str(row.get('symbol') or '').upper() != 'BTCUSDC':
            continue
        side = str(row.get('position_side') or '').upper()
        if side not in ('LONG', 'BOTH'):
            continue
        qty = abs(_position_float(row.get('position_amt')))
        if qty <= 0:
            continue
        value = {
            'symbol': 'BTCUSDC',
            'position_side': str(row.get('position_side') or 'LONG').lower(),
            'position_quantity': qty,
            'position_avg_price': _position_float(row.get('entry_price')),
            'mark_price': _position_float(row.get('mark_price')),
            'unrealized_pnl': _position_float(row.get('unrealized_pnl')),
            'notional': _position_float(row.get('notional')),
            'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        }
        _POSITION_CACHE.update(ts=now, value=value)
        return value
    _POSITION_CACHE.update(ts=now, value=None)
    return None


def load_grid_historical_cost():
    """只读原做多库存历史 lots，返回库存/加权成本（用于历史成本口径对照）。"""
    try:
        with open(GRIDBOT_HISTORY_FILE, 'r', encoding='utf-8') as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return None
    lots = state.get('lots') if isinstance(state, dict) else None
    if not isinstance(lots, list):
        return None
    qty = 0.0
    cost = 0.0
    for item in lots:
        if not isinstance(item, dict):
            continue
        try:
            lot_qty = float(item.get('qty') or 0)
            entry = float(item.get('entry') or 0)
        except (TypeError, ValueError):
            continue
        if lot_qty <= 0 or entry <= 0:
            continue
        qty += lot_qty
        cost += lot_qty * entry
    if qty <= 0:
        return None
    realized = state.get('realized_pnl')
    try:
        realized = float(realized) if realized is not None else None
    except (TypeError, ValueError):
        realized = None
    return {'quantity': qty, 'avg_price': cost / qty, 'realized_pnl': realized}


def merge_ahr_grid_position(ahr):
    """把 BTCUSDC 实际仓位按历史成本折成单一 AHR999 持仓（只读视图，不写回文件）。

    用户口径：原做多库存当作一次按历史均价/数量的加仓，与 AHR 合并；
    Web 只展示一个 AHR999 持仓，均价/浮亏均按历史成本口径计算。
    """
    if not isinstance(ahr, dict):
        return ahr
    position = load_um_btcusdc_position()
    if not position:
        return ahr
    ahr_qty = max(0.0, _position_float(ahr.get('position_quantity')))
    ahr_avg = _position_float(ahr.get('position_avg_price'))
    total_qty = max(0.0, _position_float(position.get('position_quantity')))
    mark = _position_float(position.get('mark_price'))
    merged = dict(ahr)
    merged.update({
        'symbol': 'BTCUSDC',
        'position_symbol': 'BTCUSDC',
        'position_side': 'long',
        'position_quantity': total_qty,
        'mark_price': mark,
        'position_status': '持有',
        'status': '持有',
        'execution_mode_text': str(ahr.get('execution_mode_text') or '实盘运行'),
        'source': 'exchange',
        'updated_at': position.get('updated_at') or time.strftime('%Y-%m-%d %H:%M:%S'),
    })

    # 历史成本：AHR 原均价 + 原做多库存按自身均价并入（不再展示原策略/合并字样）
    grid = load_grid_historical_cost()
    grid_qty = max(0.0, total_qty - ahr_qty)
    grid_cost_qty = min(grid_qty, _position_float(grid.get('quantity'))) if grid else 0.0
    if ahr_avg > 0:
        if grid and grid_cost_qty > 0:
            base_qty = ahr_qty + grid_cost_qty
            avg_price = (ahr_qty * ahr_avg + grid_cost_qty * _position_float(grid.get('avg_price'))) / base_qty
        else:
            # AHR 摘要已包含合并后的数量（如重启后 executed=0.411），直接用其历史均价
            avg_price = ahr_avg
    else:
        avg_price = _position_float(position.get('position_avg_price'))
    merged['position_avg_price'] = avg_price
    merged['unrealized_pnl'] = (mark - avg_price) * total_qty if mark and avg_price else None
    return merged

_HEALTH_STATUS_RANK = {'ok': 0, 'observe': 1, 'disabled': 1, 'yellow': 2, 'red': 3}


def _merge_gate_matrix(directions):
    """按 key 并集对齐各方向闸门（缺项显示 disabled），供合并视图渲染。"""
    gate_keys: list[str] = []
    for direction in directions:
        for gate in direction.get('gates') or []:
            if gate['key'] not in gate_keys:
                gate_keys.append(gate['key'])
    matrix = []
    for key in sorted(gate_keys):
        row = {'key': key, 'label': _HEALTH_GATE_LABELS.get(key, key), 'statuses': []}
        for direction in directions:
            match = next((g for g in direction.get('gates') or [] if g['key'] == key), None)
            row['statuses'].append({
                'status': (match or {}).get('status', 'disabled'),
                'status_label': (match or {}).get('status_label', '未配置'),
            })
        matrix.append(row)
    return matrix


def _sum_gate_stats(directions):
    """把多个方向的闸门统计汇总成一个总环。"""
    agg = {'total': 0, 'ok': 0, 'observe': 0, 'yellow': 0, 'red': 0}
    for direction in directions:
        stats = direction.get('gate_stats') or {}
        for key in agg:
            agg[key] += int(stats.get(key) or 0)
    if agg['total']:
        agg.update({
            'ok_pct': round(agg['ok'] / agg['total'] * 100, 1),
            'observe_pct': round(agg['observe'] / agg['total'] * 100, 1),
            'yellow_pct': round(agg['yellow'] / agg['total'] * 100, 1),
            'red_pct': round(agg['red'] / agg['total'] * 100, 1),
        })
    else:
        agg.update({'ok_pct': 0.0, 'observe_pct': 0.0, 'yellow_pct': 0.0, 'red_pct': 0.0})
    return agg


def _merge_portfolios(items):
    """同一基础 pair 的多份快照：按方向合并组合敞口。

    long / short 由两个独立实例各自落快照（long 实例只会有多头腿、short 实例只会有空头腿），
    因此 long 腿取 ``*.long`` 快照、short 腿取 ``*.short`` 快照，避免同一账户被重复计算两次。
    """
    def _raw(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    def _legs(item):
        raw = item.get('portfolio_raw') or {}
        return raw.get('legs') if isinstance(raw.get('legs'), dict) else {}

    raws = [item.get('portfolio_raw') for item in items if isinstance(item.get('portfolio_raw'), dict)]
    if not raws:
        return None

    long_src = next((it for it in items if str(it.get('pair') or '').endswith('.long')), items[0])
    short_src = next((it for it in items if str(it.get('pair') or '').endswith('.short')), items[0])
    long_num = _raw((_legs(long_src).get('long') or {}).get('exchange_size'))
    short_num = _raw((_legs(short_src).get('short') or {}).get('exchange_size'))

    mark_price = 0.0
    for raw in raws:
        mark_price = _raw(raw.get('mark_price')) or mark_price
    equity = max((_raw(raw.get('combined_equity')) for raw in raws), default=0.0)
    net_num = long_num + short_num
    gross_num = abs(long_num) + abs(short_num)
    net_notional = net_num * mark_price
    gross_notional = gross_num * mark_price

    worst_rank = -1
    status = 'observe'
    reasons: list[str] = []
    for raw in raws:
        raw_status = str(raw.get('status') or 'observe')
        rank = _HEALTH_STATUS_RANK.get(raw_status, 1)
        if rank > worst_rank:
            worst_rank = rank
            status = raw_status
        for reason in raw.get('reasons') or []:
            if reason not in reasons:
                reasons.append(reason)

    return {
        'status': status,
        'mode': raws[0].get('mode') or '',
        'symbol': raws[0].get('symbol') or '',
        'mark_price': mark_price,
        'net_size': net_num,
        'gross_size': gross_num,
        'net_notional': net_notional,
        'gross_notional': gross_notional,
        'combined_equity': equity,
        'net_ratio': (net_notional / equity) if equity else None,
        'gross_ratio': (gross_notional / equity) if equity else None,
        'legs': {'long': {'exchange_size': long_num}, 'short': {'exchange_size': short_num}},
        'reasons': reasons[:4],
    }


def load_strategy_health():
    """读取 Sentinel 快照（只读；缺失/损坏跳过），返回策略健康视图模型。

    long / short 常由两个实例各落一份快照（例如 btc.um.long 与 btc.um.short）：
    同一基础 pair 的多份快照合并为一个面板，方向并排对照；单份快照保持原样。
    """
    raw_entries: list[dict] = []
    for path in _sentinel_snapshot_paths():
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                snapshot = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(snapshot, dict):
            continue
        directions = [_health_direction_display(name, branch)
                      for name, branch in (snapshot.get('directions') or {}).items()
                      if isinstance(branch, dict)]
        health_model = dict(snapshot.get('health') or {})
        health_model['status_label'] = _health_status_label(health_model.get('status') or 'observe')
        generated_raw = snapshot.get('generated_at') or (snapshot.get('heartbeat') or {}).get('ts')
        raw_entries.append({
            'pair': snapshot.get('pair'),
            'mode': snapshot.get('mode'),
            'generated_at': _format_snapshot_time(generated_raw),
            'generated_raw': str(generated_raw or ''),
            'health': health_model,
            'directions': directions,
            'portfolio': _portfolio_view_model(snapshot.get('portfolio')),
            'portfolio_raw': snapshot.get('portfolio'),
        })

    # 按基础 pair 分组（btc.um.long + btc.um.short → btc.um）
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for entry in raw_entries:
        pair = str(entry.get('pair') or '')
        base = pair.rsplit('.', 1)[0] if pair.endswith(('.long', '.short')) else pair
        if base not in groups:
            groups[base] = []
            order.append(base)
        groups[base].append(entry)

    entries = []
    for base in order:
        items = groups[base]
        directions = [d for item in items for d in item.get('directions') or []]
        merged_portfolio = _portfolio_view_model(_merge_portfolios(items))
        portfolios = [dict(merged_portfolio, pair=base)] if merged_portfolio else []
        if len(items) == 1:
            entry = dict(items[0])
            entry['gate_stats'] = _sum_gate_stats(directions)
            entry['gate_matrix'] = _merge_gate_matrix(directions)
            entry['portfolios'] = portfolios
            entry.pop('generated_raw', None)
            entries.append(entry)
            continue

        worst = max(items, key=lambda it: _HEALTH_STATUS_RANK.get(
            str((it.get('health') or {}).get('status') or 'observe'), 1))
        health_model = dict(worst.get('health') or {})
        reasons: list[str] = []
        for item in items:
            for reason in (item.get('health') or {}).get('reasons') or []:
                if reason not in reasons:
                    reasons.append(reason)
        health_model['reasons'] = reasons[:4]
        entries.append({
            'pair': base,
            'pair_members': [item.get('pair') for item in items],
            'mode': worst.get('mode'),
            'generated_at': max(items, key=lambda it: it.get('generated_raw') or '').get('generated_at'),
            'health': health_model,
            'directions': directions,
            'gate_stats': _sum_gate_stats(directions),
            'gate_matrix': _merge_gate_matrix(directions),
            'portfolio': portfolios[0] if portfolios else None,
            'portfolios': portfolios,
        })
    return {'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'entries': entries}


@app.route('/strategy_health')
def strategy_health():
    """策略健康页（登录门禁自动保护）：Sentinel M1–M5（参数/对齐/分布/建议）。"""
    return render_template('strategy_health.html', health=load_strategy_health())

# 上下文处理器
@app.context_processor
def inject_datetime():
    return {'current_datetime': datetime.now()}


# ---------------------------------------------------------------------------
# 博客（公开 /blog；内容 = blog/posts/*.md + blog/assets/<slug>/*，Hexo 迁移 2026-10-19）
# ---------------------------------------------------------------------------

def _split_blog_front_matter(text):
    """拆分博客 front matter（'---' 包裹块）；返回 (meta_block 或 None, body)。"""
    text = text.lstrip('\ufeff')
    lines = text.split('\n')
    if not lines or lines[0].strip() != '---':
        return None, text
    for index in range(1, len(lines)):
        if lines[index].strip() == '---':
            return '\n'.join(lines[1:index]), '\n'.join(lines[index + 1:])
    return None, text


def _parse_blog_meta(block):
    """解析 title/date/tags/categories 子集（标量 / 逗号 / 列表）；容错优先、不抛错。"""
    meta = {}
    current_key = None
    for raw_line in (block or '').split('\n'):
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if line.lstrip().startswith('- '):
            if current_key:
                item = line.strip()[2:].strip()
                existing = meta.get(current_key)
                if isinstance(existing, list):
                    existing.append(item)
                elif existing:
                    meta[current_key] = [existing, item]
                else:
                    meta[current_key] = [item]
            continue
        if ':' not in line:
            continue
        key, _, value = line.partition(':')
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        meta[key] = value
        current_key = key
    return meta


def _blog_meta_list(value):
    """tags/categories 归一到去重列表（逗号分隔字符串或列表）。"""
    if not value:
        return []
    raw = value if isinstance(value, list) else str(value).split(',')
    items = []
    for entry in raw:
        entry = str(entry).strip()
        if entry and entry not in items:
            items.append(entry)
    return items


def _blog_sort_timestamp(date_str):
    """日期字符串 → 排序时间戳；无法解析返回 0.0（不抛错）。"""
    value = str(date_str or '').strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.strptime(value[:19], '%Y-%m-%d %H:%M:%S').timestamp()
    except ValueError:
        return 0.0


def _blog_excerpt(body, limit=110):
    """正文纯文本摘要（剥代码块/图片/链接/标记符），供列表页展示。"""
    text = re.sub(r'```.*?```', ' ', body, flags=re.S)
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', text)
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'`([^`]*)`', r'\1', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'(?m)^\s*(#{1,6}\s*|[-*+]\s+|\d+\.\s+|>\s*)', '', text)
    text = text.replace('|', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:limit] + ('…' if len(text) > limit else '')


def _build_blog_timeline(posts):
    """把（按日期倒序的）文章列表按年份分组，供时间线侧栏渲染。"""
    years = []
    for post in posts:
        year = (post.get('date_display') or '')[:4] or '未知'
        if not years or years[-1]['year'] != year:
            years.append({'year': year, 'count': 0, 'posts': []})
        years[-1]['count'] += 1
        years[-1]['posts'].append(post)
    return years


def _blog_reading_minutes(body):
    """粗估阅读时长（中文 400 字/分、西文 250 词/分；最少 1 分钟）。"""
    text = re.sub(r'```.*?```', ' ', body, flags=re.S)
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    cjk = len(re.findall(r'[\u4e00-\u9fff]', text))
    words = len(re.findall(r'[A-Za-z0-9]+', text))
    return max(1, int(round(cjk / 400.0 + words / 250.0)))


def _scan_blog_posts():
    """扫描 blog/posts/*.md 构建索引（按日期倒序）。"""
    posts = []
    posts_path = os.path.join(blog_dir, 'posts')
    try:
        names = sorted(os.listdir(posts_path))
    except OSError:
        return posts
    for name in names:
        if not name.endswith('.md'):
            continue
        try:
            with open(os.path.join(posts_path, name), 'r', encoding='utf-8-sig') as handle:
                text = handle.read()
        except OSError:
            continue
        meta_block, body = _split_blog_front_matter(text)
        meta = _parse_blog_meta(meta_block)
        slug = name[:-3]
        date_str = str(meta.get('date') or '').strip()
        posts.append({
            'slug': slug,
            'filename': name,
            'title': str(meta.get('title') or '').strip() or slug,
            'date': date_str,
            'date_display': date_str[:10],
            'sort_ts': _blog_sort_timestamp(date_str),
            'tags': _blog_meta_list(meta.get('tags')),
            'categories': _blog_meta_list(meta.get('categories')),
            'excerpt': _blog_excerpt(body),
        })
    posts.sort(key=lambda item: (item['sort_ts'], item['title']), reverse=True)
    return posts


def _blog_cache_key():
    """posts 目录 mtime 作为缓存键（mtime 热加载，仿 data/*.json 约定）。"""
    try:
        mtime = os.path.getmtime(os.path.join(blog_dir, 'posts'))
    except OSError:
        return None
    return (blog_dir, mtime)


def load_blog_index(force=False):
    """博客索引（进程内缓存，posts 目录 mtime 变化自动重扫）。"""
    key = _blog_cache_key()
    if force or key is None or _blog_index_cache['key'] != key:
        _blog_index_cache['posts'] = _scan_blog_posts() if key is not None else []
        _blog_index_cache['key'] = key
    return _blog_index_cache['posts']


def _reset_blog_cache():
    """测试辅助：清空索引缓存。"""
    _blog_index_cache['key'] = None
    _blog_index_cache['posts'] = []


def render_blog_post(slug):
    """按 slug 渲染文章；找不到返回 None；缺 Markdown 依赖抛 RuntimeError。"""
    if _markdown_module is None:
        raise RuntimeError('博客渲染依赖缺失：请安装 Markdown/Pygments（requirements.txt）')
    post = next((item for item in load_blog_index() if item['slug'] == slug), None)
    if post is None:
        return None
    try:
        with open(os.path.join(blog_dir, 'posts', post['filename']),
                  'r', encoding='utf-8-sig') as handle:
            text = handle.read()
    except OSError:
        return None
    _, body = _split_blog_front_matter(text)
    html = _markdown_module.markdown(
        body,
        extensions=['extra', 'sane_lists', 'codehilite'],
        extension_configs={'codehilite': {'guess_lang': False, 'css_class': 'codehilite'}},
        output_format='html5',
    )
    # 图片懒加载（正文图片较多，宽屏下按需加载）
    html = html.replace('<img ', '<img loading="lazy" decoding="async" ')
    return post, html, _blog_reading_minutes(body)


@app.route('/blog')
def blog_index():
    """公开博客列表（登录门禁豁免；分页 ?page=）。"""
    posts = load_blog_index()
    try:
        page = int(request.args.get('page') or '1')
    except (TypeError, ValueError):
        page = 1
    total_pages = max(1, (len(posts) + BLOG_PAGE_SIZE - 1) // BLOG_PAGE_SIZE)
    page = min(max(1, page), total_pages)
    start = (page - 1) * BLOG_PAGE_SIZE
    return render_template(
        'blog_list.html',
        posts=posts[start:start + BLOG_PAGE_SIZE],
        total=len(posts), page=page, total_pages=total_pages,
        timeline=_build_blog_timeline(posts), active_slug=None,
        show_dashboard=session.get('auth') is True,
    )


@app.route('/blog/<slug>')
def blog_post(slug):
    """公开博客详情（登录门禁豁免）。"""
    result = render_blog_post(slug)
    if result is None:
        abort(404)
    post, content, reading_minutes = result
    posts = load_blog_index()
    position = next((index for index, item in enumerate(posts) if item['slug'] == slug), 0)
    newer = posts[position - 1] if position > 0 else None
    older = posts[position + 1] if position + 1 < len(posts) else None
    return render_template(
        'blog_post.html', post=post, content=content, reading_minutes=reading_minutes,
        timeline=_build_blog_timeline(posts), active_slug=slug,
        newer=newer, older=older,
        show_dashboard=session.get('auth') is True,
    )


@app.route('/blog/assets/<slug>/<path:filename>')
def blog_asset(slug, filename):
    """公开博客附件（登录门禁豁免）；slug 须为已收录文章，目录穿越由 safe_join 兜底。"""
    if not any(item['slug'] == slug for item in load_blog_index()):
        abort(404)
    return send_from_directory(os.path.join(blog_dir, 'assets'), f'{slug}/{filename}')


# 人际关系网络（独立页面：不链入面板/博客；沿用登录门禁）
@app.route('/network')
def network_page():
    return render_template('network.html')


@app.route('/api/update_network', methods=['POST'])
@require_api_token
def update_network():
    """接收 relationships bot 推送的网络图 JSON（原子写入，无需重启 Web）。

    bot 侧 RELATIONS_WEB_API_URL + RELATIONS_WEB_API_TOKEN 配置后，
    数据每次变更直接 POST 到本接口，/network 下次请求即读到新文件。
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get('nodes'), list):
        return jsonify({'status': 'error', 'message': 'invalid payload'}), 400
    path = os.getenv('NETWORK_GRAPH_FILE') or os.path.join(data_dir, 'network.json')
    tmp = path + '.tmp'
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        return jsonify({'status': 'error', 'message': f'write failed: {exc}'}), 500
    return jsonify({'status': 'success', 'nodes': len(payload.get('nodes') or []),
                    'edges': len(payload.get('edges') or [])})


@app.route('/network/data.json')
def network_data():
    """读取 relationships bot 导出的网络图数据（data/network.json）。"""
    path = os.getenv('NETWORK_GRAPH_FILE') or os.path.join(data_dir, 'network.json')
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        payload = {'nodes': [], 'edges': [], 'generated_at': '', 'missing': True}
    response = jsonify(payload)
    response.headers['Cache-Control'] = 'no-store'
    return response


# 为 data 目录添加静态文件路由
@app.route('/data/<path:filename>')
def serve_data_file(filename):
    return send_from_directory(data_dir, filename)

# 为 static 目录添加静态文件路由
@app.route('/static/<path:filename>')
def serve_static_file(filename):
    static_dir = os.path.join(os.path.dirname(__file__), 'static')
    return send_from_directory(static_dir, filename)

if __name__ == '__main__':
    class FilteredStderr:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def write(self, message):
            if not message:
                return

            if 'Bad request version' in message:
                return
            if 'code 400, message' in message:
                return

            # 过滤包含控制字符的异常协议噪音行
            has_ctrl = any((ord(ch) < 32 and ch not in '\r\n\t') for ch in message)
            if has_ctrl:
                return

            self.wrapped.write(message)

        def flush(self):
            self.wrapped.flush()

    # 降低普通请求日志级别，并屏蔽异常协议扫描噪音
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)
    app.logger.disabled = True
    sys.stderr = FilteredStderr(sys.stderr)
    run_kwargs = {
        'host': '0.0.0.0',
        'port': 5000,
        'debug': False,
        'log_output': False,
    }
    if SOCKETIO_ASYNC_MODE != 'eventlet':
        run_kwargs['allow_unsafe_werkzeug'] = True
    if not str(os.getenv('WEB_API_TOKEN', '') or '').strip():
        print('[Web] WARNING: 未设置 WEB_API_TOKEN, 写接口无鉴权 (建议仅内网暴露或尽快配置)')
    if not _SESSION_SECRET_FROM_ENV:
        print('[Web] WARNING: 未设置 WEB_SESSION_SECRET, 已生成临时会话密钥, 重启后会话失效')
    if _invalid_sha256_configured():
        print(
            '[Web] WARNING: WEB_LOGIN_PASSWORD_SHA256 配置非法（非 64 位 hex），'
            + ('登录未启用' if not _login_enabled() else '已忽略，回退使用 WEB_LOGIN_PASSWORD')
        )
    elif not _login_enabled():
        print('[Web] WARNING: 登录未启用（未配置 WEB_LOGIN_PASSWORD），面板开放访问；部署时必须配置')
    print(f'[Web] 异步模式: {SOCKETIO_ASYNC_MODE} (WEB_DISABLE_EVENTLET={_disable_eventlet})')
    try:
        socketio.run(app, **run_kwargs)
    except TypeError as exc:
        # 旧版 Flask (<2.2) 不支持 allow_unsafe_werkzeug 参数, 去掉后重试
        if 'allow_unsafe_werkzeug' not in str(exc):
            raise
        run_kwargs.pop('allow_unsafe_werkzeug', None)
        socketio.run(app, **run_kwargs)
