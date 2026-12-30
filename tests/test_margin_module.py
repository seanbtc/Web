# -*- coding: utf-8 -*-
"""仓位健康（保证金监控只读）模块测试：状态投影 / 新鲜度 / 接口门禁 / 页面标记。"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

os.environ.setdefault('WEB_DISABLE_EVENTLET', '1')
os.environ.setdefault('WEB_SESSION_SECRET', 'test-session-secret')
os.environ.pop('WEB_API_TOKEN', None)

import web  # noqa: E402


@pytest.fixture(autouse=True)
def _auth_env(monkeypatch):
    monkeypatch.setenv('WEB_LOGIN_USERNAME', 'admin')
    monkeypatch.setenv('WEB_LOGIN_PASSWORD', 'test123')
    monkeypatch.delenv('WEB_LOGIN_PASSWORD_SHA256', raising=False)
    monkeypatch.setattr(web, 'load_spot_data', lambda strict=False: {
        'status': '清仓', 'position_avg_price': 0.0, 'position_quantity': 0.0,
        'position_status': '现货', 'position_symbol': 'BTCUSDT', 'trade_records': [],
    })
    web._login_failures.clear()
    yield
    web._login_failures.clear()


@pytest.fixture()
def client():
    web.app.config['TESTING'] = True
    with web.app.test_client() as test_client:
        yield test_client


def _login(client):
    client.post('/login', data={'username': 'admin', 'password': 'test123'})


REPORT = {
    'ts': '2026-11-16T00:00:00Z',
    'metrics': {
        'btc_price': 64780.1, 'equity': 70928.12, 'available': 61528.51,
        'futures_notional': 25214.81, 'futures_leverage': 0.3555,
        'gross_leverage': 1.4624, 'equity_beta': 1.404,
        'margin_ratio_pct': 0.1632, 'maintenance_margin': 115.75,
        'mm_source': 'tiered', 'liquidation_price_estimate': 18680.0,
        'liquidation_distance_pct': 71.16, 'btc_collateral': 1.20952525,
        'net_btc_delta': 1.59832525,
        'positions': [
            {'symbol': 'BTCUSD1', 'side': 'LONG', 'qty': 0.2263,
             'entry': 72934.44, 'mark': 64823.0, 'notional': 14669.44,
             'unrealized_pnl': -1835.62, 'leverage': 2.0},
            {'symbol': 'BTCUSDC', 'side': 'LONG', 'qty': 0.168,
             'entry': 70541.85, 'mark': 64745.1, 'notional': 10877.18,
             'unrealized_pnl': -973.85, 'leverage': 5.0},
        ],
        'assets': [
            {'asset': 'BTC', 'wallet_balance': 1.20952525},
            {'asset': 'USDT', 'wallet_balance': 10395.32},
            {'asset': 'USDC', 'wallet_balance': -562.59},
            {'asset': 'BNB', 'wallet_balance': 0.0944},
        ],
    },
    'risk': {'level': 'watch', 'drawdown_level': 'watch',
             'reasons': ['F&G=10 极度恐慌', '权益回撤 9.1% ≥ 8%'],
             'solvency_reasons': ['F&G=10 极度恐慌'],
             'drawdown_reasons': ['权益回撤 9.1% ≥ 8%'],
             'price_levels_hit': []},
    'stress': [
        {'price': 64780.1, 'is_current': True, 'equity': 70928.0,
         'margin_ratio_pct': 0.16, 'liquidation_distance_pct': 71.2,
         'position_pnl': {'BTCUSD1': -1835.0, 'BTCUSDC': -974.0}},
        {'price': 40000.0, 'is_current': False, 'equity': 32000.0,
         'margin_ratio_pct': 0.22, 'liquidation_distance_pct': 53.0,
         'position_pnl': {'BTCUSD1': -7450.0, 'BTCUSDC': -5130.0}},
    ],
    'stress_ahr_filled': [
        {'price': 40000.0, 'is_current': False, 'equity': 30000.0,
         'margin_ratio_pct': 0.3, 'liquidation_distance_pct': 45.0,
         'position_pnl': {}},
    ],
    'attribution': {
        'ahr999': {'name': 'ahr999', 'symbols': ['BTCUSD1'], 'qty': 0.2263,
                   'notional': 14669.44, 'unrealized_pnl': -1835.62,
                   'margin_est': 7334.72, 'beta_contribution': 0.2068,
                   'breaches': [], 'budget': {'max_notional': 40000}},
        'spot': {'name': 'spot', 'symbols': ['BTC'], 'qty': 1.20952525,
                 'notional': 78352.0, 'unrealized_pnl': 0.0, 'margin_est': 0.0,
                 'beta_contribution': 1.1047, 'breaches': [], 'budget': {}},
    },
    'sentiment': {'value': 10, 'classification': 'Fear',
                  'throttle': {'factor': 0.5, 'reason': 'F&G 10 ≤ 10'}},
    'income': {'funding_7d': -1.5, 'interest_7d': 0.0, 'commission_7d': -3.2},
    'trend': {'window_days': 7, 'beta_change': 0.2, 'margin_ratio_change': 0.05,
              'liq_distance_change': -5.0, 'price_change_pct': -3.2},
    'var': {'n': 999, 'var95_pct': 5.0, 'cvar95_pct': 7.0},
    'episodes': [{'date': '2020-03-12', 'return_pct': -39.5}],
    'recommendations': ['F&G=10 极度恐慌；建议 AHR 节流 0.50x（仅建议）', '关注保证金率变化'],
    'drawdown': {
        'equity_peak': 78000.0, 'drawdown_pct': 9.06, 'max_drawdown_pct': 12.5,
        'drawdown_amount': 7071.88, 'daily_pnl': -850.0, 'daily_pnl_pct': -1.18,
        'baseline_equity': 71778.12,
    },
    'clusters': {
        'btc_long_beta': 1.3115, 'btc_short_beta': 0.0, 'net_beta': 1.3115,
        'members': [{'name': 'spot', 'beta': 1.1047},
                    {'name': 'ahr999', 'beta': 0.2068}],
    },
}


def _write_state(tmp_path, monkeypatch, report=None, *, state_ts=None,
                 heartbeat_ts=None, raw=None):
    state = {
        'last_level': (report or {}).get('risk', {}).get('level', 'ok'),
        'last_success_ts': time.time() if state_ts is None else state_ts,
        'last_report': REPORT if report is None else report,
    }
    path = tmp_path / 'margin_monitor.json'
    path.write_text(raw if raw is not None else json.dumps(state), encoding='utf-8')
    heartbeat = tmp_path / 'margin_monitor.heartbeat'
    heartbeat.write_text(json.dumps({
        'ts': datetime.now(timezone.utc).isoformat() if heartbeat_ts is None else heartbeat_ts,
        'pid': 1, 'level': 'watch',
    }), encoding='utf-8')
    monkeypatch.setattr(web, 'MARGIN_STATE_FILE', str(path))
    monkeypatch.setattr(web, 'MARGIN_HEARTBEAT_FILE', str(heartbeat))
    return path


def test_load_margin_state_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'MARGIN_STATE_FILE', str(tmp_path / 'missing.json'))
    monkeypatch.setattr(web, 'MARGIN_HEARTBEAT_FILE', str(tmp_path / 'missing.hb'))
    view = web.load_margin_state()
    assert view['available'] is False
    assert view['status_label'] == '无数据'
    assert view['positions'] == []


def test_load_margin_state_projects_report(tmp_path, monkeypatch):
    _write_state(tmp_path, monkeypatch)
    view = web.load_margin_state()
    assert view['available'] is True
    assert view['stale'] is False
    assert view['status'] == 'watch'
    assert view['status_label'] == '关注'
    assert view['equity'] == pytest.approx(70928.12)
    assert view['liquidation_price'] == pytest.approx(18680.0)
    assert view['positions'][0]['symbol'] == 'BTCUSD1'
    assert view['stress'][1]['price'] == pytest.approx(40000.0)
    assert view['stress_ahr_filled'][0]['margin_ratio_pct'] == pytest.approx(0.3)
    assert [item['name'] for item in view['attribution']] == ['spot', 'ahr999']
    assert 'sentiment' not in view
    assert view['trend']['beta_change'] == pytest.approx(0.2)
    assert not any('F&G' in str(item) for item in view['reasons'])
    assert any('权益回撤' in str(item) for item in view['reasons'])
    assert view['recommendations'] == ['关注保证金率变化']
    assert view['drawdown']['drawdown_pct'] == pytest.approx(9.06)
    assert view['drawdown']['daily_pnl_pct'] == pytest.approx(-1.18)
    assert view['drawdown_level'] == 'watch'
    assert view['drawdown_label'] == '关注'
    assert view['clusters']['net_beta'] == pytest.approx(1.3115)
    assert view['beta_breakdown'][0]['name'] == 'spot'
    assert view['attribution'][1]['used_pct'] == pytest.approx(36.67, abs=0.01)
    # 2026-12-17：实际数量 + 浮亏折算（金额/BTC/浮亏前权益占比）
    assert view['unrealized_pnl'] == pytest.approx(-2809.47)
    assert view['pre_loss_equity'] == pytest.approx(70928.12 + 2809.47)
    assert view['pnl_btc_equiv'] == pytest.approx(-2809.47 / 64780.1, abs=1e-6)
    assert view['pnl_equity_pct'] == pytest.approx(-2809.47 / (70928.12 + 2809.47) * 100, abs=0.02)
    assert view['position_entry_avg'] == pytest.approx(
        (0.2263 * 72934.44 + 0.168 * 70541.85) / (0.2263 + 0.168), abs=0.02
    )
    assert view['breakeven_pct'] == pytest.approx(
        (view['position_entry_avg'] / 64780.1 - 1) * 100, abs=0.02
    )
    assert view['attribution'][1]['qty'] == pytest.approx(0.2263)
    assert view['attribution'][1]['pnl_btc_equiv'] == pytest.approx(-1835.62 / 64780.1, abs=1e-6)
    stable = {item['asset']: item for item in view['stable_assets']}
    assert set(stable) == {'USDT', 'USDC'}
    assert stable['USDT']['balance'] == pytest.approx(10395.32)
    assert stable['USDT']['is_negative'] is False
    assert stable['USDC']['balance'] == pytest.approx(-562.59)
    assert stable['USDC']['is_negative'] is True
    assert view['stable_net'] == pytest.approx(9832.73)


def test_load_margin_state_includes_spot_unrealized_pnl(tmp_path, monkeypatch):
    _write_state(tmp_path, monkeypatch)
    monkeypatch.setattr(web, 'load_spot_data', lambda strict=False: {
        'status': '满仓', 'position_avg_price': 80807.0,
        'position_quantity': 1.20952525, 'trade_records': [],
    })
    view = web.load_margin_state()
    spot_expected = round((64780.1 - 80807.0) * 1.20952525, 4)
    assert view['futures_unrealized_pnl'] == pytest.approx(-2809.47)
    assert view['spot_unrealized_pnl'] == pytest.approx(spot_expected, abs=0.02)
    assert view['unrealized_pnl'] == pytest.approx(-2809.47 + spot_expected, abs=0.02)
    assert view['spot_cost_basis'] == pytest.approx(1.20952525 * 80807.0, abs=0.05)
    assert view['spot_unrealized_pct'] == pytest.approx(
        spot_expected / (1.20952525 * 80807.0) * 100, abs=0.05
    )
    assert view['spot_breakeven_pct'] == pytest.approx((80807.0 / 64780.1 - 1) * 100, abs=0.05)
    assert view['spot_pnl_btc_equiv'] == pytest.approx(spot_expected / 64780.1, abs=1e-6)
    spot_row = next(item for item in view['attribution'] if item['name'] == 'spot')
    assert spot_row['unrealized_pnl'] == pytest.approx(spot_expected, abs=0.02)
    assert spot_row['pnl_pct_basis'] == 'cost'
    assert spot_row['pnl_equity_pct'] == pytest.approx(view['spot_unrealized_pct'], abs=0.02)


def test_load_margin_state_stale_when_old(tmp_path, monkeypatch):
    _write_state(tmp_path, monkeypatch,
                 state_ts=time.time() - 900,
                 heartbeat_ts=(datetime.now(timezone.utc) - timedelta(seconds=900)).isoformat())
    view = web.load_margin_state()
    assert view['available'] is True
    assert view['stale'] is True
    assert view['status_label'].startswith('关注')


def test_load_margin_state_corrupt_file(tmp_path, monkeypatch):
    _write_state(tmp_path, monkeypatch, raw='{not json')
    view = web.load_margin_state()
    assert view['available'] is False


def test_margin_status_api_requires_login(client):
    response = client.get('/api/margin_status')
    assert response.status_code in (302, 401)


def test_margin_status_api_returns_state(client, tmp_path, monkeypatch):
    _write_state(tmp_path, monkeypatch)
    _login(client)
    response = client.get('/api/margin_status')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['available'] is True
    assert payload['status'] == 'watch'
    assert payload['equity_beta'] == pytest.approx(1.404)


def test_index_contains_margin_section(client, tmp_path, monkeypatch):
    _write_state(tmp_path, monkeypatch)
    _login(client)
    html = client.get('/').get_data(as_text=True)
    assert '仓位健康' in html
    assert '/api/margin_status' in html
    assert '持仓 PnL' in html
    assert 'Alpha规则V2' not in html
    assert '现货 BTC' in html and '左浮亏 / 右市值' in html
    assert 'grouped: false' in html
    assert '净 BTC 持仓' in html
    assert '浮亏折算' in html
    assert 'id="rc-hero-chips"' in html
    assert 'id="rc-asset-chart-wrap"' in html
    assert 'rcAssetValueLabels' in html
    assert 'id="rcAssetChart"' in html
    assert '资产 / 仓位结构' in html
    assert 'id="rc-pnl-conv"' not in html
    assert 'id="rc-exposure-track"' not in html
    assert 'id="rc-summary"' not in html
    assert '含稳定币正/负余额' in html
    assert 'USDT' in html and 'USDC' in html
    assert '负资产' in html
    assert 'AHR(BTCUSD1)' not in html
    assert 'margin-stress-ahr-body' not in html
    assert 'AHR999 剩余全部加仓后的压力表' not in html
    # 2026-11-17：仓位健康改为“头部入口 + 抽屉”，不得再作为主看板栅格项；
    # 旧实现 grid-row: 5 会挤压策略面板（1280 宽时 lead 仅 31px）。
    assert 'id="risk-drawer"' in html
    # 2026-12-09：顶部右侧风控按钮移除；入口改为首页风险总览 + 明细按钮
    assert 'id="risk-chip"' not in html
    assert 'risk-drawer-panel' in html
    assert '#margin-section { order: 6; }' not in html
    assert 'grid-row: 5' not in html
    # 首页风险驾驶舱 + 保留抽屉明细
    assert 'id="risk-overview"' in html
    assert 'id="rcGauge"' in html
    assert 'id="rcTrend"' in html
    assert 'id="risk-overview-detail"' in html
    assert '/api/margin_history' in html


def test_load_margin_state_uses_tiered_mm_when_available(tmp_path, monkeypatch):
    report = json.loads(json.dumps(REPORT))
    report['metrics'].update({'mm_source': 'tiered',
                              'maintenance_margin': 115.75,
                              'maintenance_margin_tiered': 118.2})
    _write_state(tmp_path, monkeypatch, report)
    view = web.load_margin_state()
    assert view['maintenance_margin'] == pytest.approx(118.2)
    assert view['maintenance_margin_account'] == pytest.approx(115.75)
    assert view['maintenance_margin_tiered'] == pytest.approx(118.2)


def test_load_margin_state_tolerates_list_attribution(tmp_path, monkeypatch):
    report = json.loads(json.dumps(REPORT))
    report['attribution'] = [{'name': 'ahr999', 'notional': 1000}]
    _write_state(tmp_path, monkeypatch, report)
    view = web.load_margin_state()
    assert view['available'] is True
    assert view['attribution'][0]['name'] == 'ahr999'


def test_index_stale_badge_is_gray(client, tmp_path, monkeypatch):
    _write_state(tmp_path, monkeypatch,
                 state_ts=time.time() - 900,
                 heartbeat_ts=(datetime.now(timezone.utc) - timedelta(seconds=900)).isoformat())
    _login(client)
    html = client.get('/').get_data(as_text=True)
    assert 'bg-gray-200 text-gray-600' in html
    assert '数据过期' in html


def _write_history(tmp_path, monkeypatch, rows):
    path = tmp_path / 'margin_history.jsonl'
    path.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
    monkeypatch.setattr(web, 'MARGIN_HISTORY_FILE', str(path))
    return path


def test_load_margin_history_filters_and_downsamples(tmp_path, monkeypatch):
    now = time.time()
    rows = [
        {'ts_epoch': now - 8 * 86400, 'equity': 60000, 'equity_beta': 1.0},
        {'ts_epoch': now - 2 * 86400, 'equity': 70000, 'equity_beta': 1.2,
         'margin_ratio_pct': 0.2, 'liquidation_distance_pct': 60},
        {'ts_epoch': now - 3600, 'equity': 71000, 'equity_beta': 1.4,
         'margin_ratio_pct': 0.3, 'liquidation_distance_pct': 55,
         'drawdown_pct': 4.0},
    ]
    _write_history(tmp_path, monkeypatch, rows)
    view = web.load_margin_history(days=7)
    assert view['available'] is True
    assert view['days'] == 7
    assert view['count'] == 2
    assert view['points'][0]['equity'] == pytest.approx(70000)
    assert view['points'][-1]['equity_beta'] == pytest.approx(1.4)
    assert view['points'][-1]['drawdown_pct'] == pytest.approx(4.0)


def test_load_margin_history_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'MARGIN_HISTORY_FILE', str(tmp_path / 'missing.jsonl'))
    view = web.load_margin_history(days=7)
    assert view['available'] is False
    assert view['points'] == []


def test_margin_history_api_requires_login(client):
    response = client.get('/api/margin_history')
    assert response.status_code in (302, 401)


def test_margin_history_api_returns_points(client, tmp_path, monkeypatch):
    now = time.time()
    _write_history(tmp_path, monkeypatch, [
        {'ts_epoch': now - 3600, 'equity': 71000, 'equity_beta': 1.4},
    ])
    _login(client)
    response = client.get('/api/margin_history?days=7')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['available'] is True
    assert payload['count'] == 1


def test_load_margin_state_risk_ladder_up_down_current_and_liquidation(tmp_path, monkeypatch):
    report = json.loads(json.dumps(REPORT))
    stress_template = {'is_current': False, 'margin_ratio_pct': 0.2,
                       'liquidation_distance_pct': 50.0, 'position_pnl': {}}
    levels = [(80000.0, 90000.0), (75000.0, 85000.0), (70000.0, 78000.0), (65000.0, 71500.0),
              (64780.1, 70928.0), (50000.0, 52000.0), (45000.0, 41000.0),
              (40000.0, 32000.0), (35000.0, 22000.0), (30000.0, 12000.0)]
    report['stress'] = [dict(stress_template, price=p, equity=e, is_current=(abs(p - 64780.1) < 0.01))
                        for p, e in levels]
    _write_state(tmp_path, monkeypatch, report)
    view = web.load_margin_state()
    ladder = view['risk_ladder']
    prices = [row['price'] for row in ladder]
    # 上行情景(最多4) → 现价(居中) → 下行情景(最多4) → 爆仓价(最底)，整体降序
    assert prices == sorted(prices, reverse=True)
    current_idx = next(i for i, row in enumerate(ladder) if row['is_current'])
    assert 0 < current_idx < len(ladder) - 1
    assert ladder[current_idx]['price'] == pytest.approx(view['btc_price'])
    assert ladder[current_idx]['equity'] == pytest.approx(view['equity'])
    assert ladder[current_idx]['drop_pct'] == pytest.approx(0.0)
    assert ladder[0]['price'] == pytest.approx(80000.0)
    assert ladder[0]['drop_pct'] > 0
    assert ladder[0]['is_current'] is False
    assert prices.count(80000.0) == 1 and 85000.0 not in prices
    assert ladder[current_idx + 1]['price'] == pytest.approx(50000.0)
    assert ladder[current_idx + 1]['drop_pct'] < 0
    assert ladder[-1]['is_liquidation'] is True
    assert ladder[-1]['price'] == pytest.approx(view['liquidation_price'])
    assert ladder[-1]['equity'] is None
    assert ladder[-1]['drop_pct'] == pytest.approx(-71.16, abs=0.2)
    assert all(row['is_liquidation'] is False for row in ladder[:-1])
    assert all(row['price'] > ladder[-1]['price'] for row in ladder[:-1])
    assert all(row['equity'] is not None and row['equity'] > 0 for row in ladder[:-1])


def test_risk_cockpit_simplified_layout_and_ladder_label(tmp_path, monkeypatch, client):
    _write_state(tmp_path, monkeypatch)
    _login(client)
    html = client.get('/').get_data(as_text=True)
    assert '仓位风险（价格阶梯）' in html
    assert '较现价 / 权益' in html
    assert '权益 / 保证金率' not in html
    assert 'id="rc-margin"' not in html
    assert 'renderRcStress' in html
    assert 'risk_ladder' in html
    assert 'is-liq' in html
    assert 'is-current' in html
