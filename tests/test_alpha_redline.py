# -*- coding: utf-8 -*-
"""仓位健康 · Alpha 仓位红线进度（只读展示）测试：分档选择 / 实时比例 / 降级 / 接口与页面标记。"""
import copy
import json
import os
import sys
import time
from datetime import datetime, timezone

import pytest

WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

os.environ.setdefault('WEB_DISABLE_EVENTLET', '1')
os.environ.setdefault('WEB_SESSION_SECRET', 'test-session-secret')
os.environ.pop('WEB_API_TOKEN', None)

import web  # noqa: E402

CONFIG_PATH = os.path.join(WEB_DIR, '..', 'AutoDCA', 'alpha_rule_v2.json')

# 与 2026-12-26 13:40 服务器实测同量级（E≈62,865；N/E≈148.3%；C/E≈54.1%；稳定币≈10.95%）
LIVE_METRICS = {
    'btc_price': 48961.6,
    'btc_collateral': 1.20952115,
    'btc_collateral_value': 59220.09,
    'stable_net': 7279.60,
    'unrealized_pnl': -3634.80,
    'positions': [{
        'symbol': 'BTCUSDC', 'side': 'LONG', 'qty': 0.695,
        'notional': 34005.93, 'unrealized_pnl': -3634.80,
    }],
    'assets': [
        {'asset': 'BTC', 'wallet_balance': 1.20952115},
        {'asset': 'USDT', 'wallet_balance': 7894.32},
        {'asset': 'USDC', 'wallet_balance': -614.72},
    ],
}

# 同一组数据在两档下结论相反：α=0.15 三项全越线；α=0.05 档三项全部在线内
# E=960；N/E=158.33%；C/E=64.58%；稳定币=60/960=6.25%
EDGE_METRICS = {
    'btc_price': 100.0,
    'btc_collateral': 9.0,
    'btc_collateral_value': 900.0,
    'stable_net': 60.0,
    'unrealized_pnl': 0.0,
    'positions': [{
        'symbol': 'BTCUSDC', 'side': 'LONG', 'qty': 6.2,
        'notional': 620.0, 'unrealized_pnl': 0.0,
    }],
}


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


def _base_config():
    with open(CONFIG_PATH, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def _write_alpha_files(tmp_path, monkeypatch, *, alpha=0.15, config=None,
                       valuation_updated_at='2026-12-24T04:25:58.719272Z'):
    cfg_path = tmp_path / 'alpha_rule_v2.json'
    cfg = _base_config() if config is None else config
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding='utf-8')
    alpha_path = tmp_path / 'alpha_state.json'
    alpha_path.write_text(json.dumps({
        'valuation': {
            'current': alpha, 'label': '深度低估', 'confidence': 'medium',
            'data_coverage': 0.6111, 'updated_at': valuation_updated_at,
        },
    }, ensure_ascii=False), encoding='utf-8')
    autodca_path = tmp_path / 'autodca_state.json'
    autodca_path.write_text(json.dumps({
        'plans': {
            'alpha_rule_v2': {
                'rule_status': 'blocked',
                'rule_next_check_at': '2026-12-26T12:00:00Z',
                'rule_alpha_value': str(alpha),
                'rule_alpha_confidence': 'medium',
                'rule_data_coverage': 0.6111,
                'rule_last_decision': {'alpha_label': '深度低估',
                                       'updated_at': valuation_updated_at},
            },
        },
    }, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(web, 'ALPHA_RULE_V2_CONFIG_FILE', str(cfg_path))
    monkeypatch.setattr(web, 'ALPHA_ENGINE_STATE_FILE', str(alpha_path))
    monkeypatch.setattr(web, 'AUTODCA_STATE_FILE', str(autodca_path))
    return cfg_path


def _write_margin_state(tmp_path, monkeypatch, metrics):
    state = {
        'last_level': 'watch',
        'last_success_ts': time.time(),
        'last_report': {
            'ts': datetime.now(timezone.utc).isoformat(),
            'metrics': metrics,
            'risk': {'level': 'watch', 'drawdown_level': 'ok', 'reasons': []},
        },
    }
    path = tmp_path / 'margin_monitor.json'
    path.write_text(json.dumps(state), encoding='utf-8')
    heartbeat = tmp_path / 'margin_monitor.heartbeat'
    heartbeat.write_text(json.dumps({'ts': datetime.now(timezone.utc).isoformat(),
                                     'pid': 1, 'level': 'watch'}), encoding='utf-8')
    monkeypatch.setattr(web, 'MARGIN_STATE_FILE', str(path))
    monkeypatch.setattr(web, 'MARGIN_HEARTBEAT_FILE', str(heartbeat))


def test_alpha_redline_band_selection_matches_engine():
    cfg = _base_config()
    red = cfg['cycle_red_line']
    assert web._alpha_redline_band(red, 0.0)['stable_min_ratio'] == pytest.approx(0.05)
    assert web._alpha_redline_band(red, 0.05)['max_net_ratio'] == pytest.approx(1.6)
    assert web._alpha_redline_band(red, 0.0999)['alpha_max'] == pytest.approx(0.1)
    assert web._alpha_redline_band(red, 0.10)['max_net_ratio'] == pytest.approx(1.5)
    assert web._alpha_redline_band(red, 0.15)['max_contract_ratio'] == pytest.approx(0.55)
    assert web._alpha_redline_band(red, 0.20)['stable_min_ratio'] == pytest.approx(0.10)
    assert web._alpha_redline_band(red, 0.60)['max_net_ratio'] == pytest.approx(1.5)
    assert web._alpha_redline_band(red, None)['max_net_ratio'] == pytest.approx(1.5)
    assert web._alpha_redline_band({'enabled': True, 'max_net_ratio': 1.5}, 0.05) is None


def test_load_alpha_redline_computes_live_progress_and_within_lines(tmp_path, monkeypatch):
    _write_alpha_files(tmp_path, monkeypatch, alpha=0.15)
    r = web.load_alpha_redline(LIVE_METRICS)
    assert r['available'] is True
    assert r['band'] == {'alpha_min': 0.1, 'alpha_max': 0.2}
    assert r['alpha'] == pytest.approx(0.15)
    assert r['alpha_label'] == '深度低估'
    assert r['confidence'] == 'medium'
    assert r['hold_only'] is True
    assert r['rule_status'] == 'blocked'
    assert r['absolute_max_net_ratio'] == pytest.approx(1.6)
    met = r['metrics']
    assert met['equity'] == pytest.approx(62864.89, abs=0.05)
    assert met['net_ratio'] == pytest.approx(1.4833, abs=0.001)
    assert met['contract_ratio'] == pytest.approx(0.5409, abs=0.001)
    assert met['stable_ratio'] == pytest.approx(0.10947, abs=0.001)
    lines = {line['key']: line for line in r['lines']}
    assert set(lines) == {'net', 'contract', 'stable'}
    assert lines['net']['threshold_pct'] == pytest.approx(150.0)
    assert lines['net']['current_pct'] == pytest.approx(148.33, abs=0.1)
    assert lines['net']['progress_pct'] == pytest.approx(98.9, abs=0.1)
    assert lines['net']['headroom_usdt'] > 900
    assert lines['net']['ok'] is True
    assert lines['contract']['threshold_pct'] == pytest.approx(55.0)
    assert lines['contract']['progress_pct'] == pytest.approx(98.4, abs=0.1)
    assert lines['contract']['ok'] is True
    assert lines['stable']['threshold_pct'] == pytest.approx(10.0)
    assert lines['stable']['direction'] == 'min'
    assert lines['stable']['current_pct'] == pytest.approx(10.95, abs=0.1)
    assert lines['stable']['headroom_pp'] > 0
    assert lines['stable']['ok'] is True
    assert r['all_ok'] is True


def test_load_alpha_redline_reports_breaches_and_low_alpha_band(tmp_path, monkeypatch):
    _write_alpha_files(tmp_path, monkeypatch, alpha=0.15)
    strict = web.load_alpha_redline(EDGE_METRICS)
    met = strict['metrics']
    assert met['equity'] == pytest.approx(960.0)
    assert met['net_ratio'] == pytest.approx(1.58333, abs=1e-4)
    assert met['contract_ratio'] == pytest.approx(0.64583, abs=1e-4)
    assert met['stable_ratio'] == pytest.approx(0.0625, abs=1e-4)
    lines = {line['key']: line for line in strict['lines']}
    assert lines['net']['ok'] is False and lines['net']['headroom_pp'] < 0
    assert '越线' in lines['net']['sub']
    assert lines['contract']['ok'] is False
    assert lines['stable']['ok'] is False
    assert '低于下限' in lines['stable']['sub']
    assert strict['all_ok'] is False

    # α 落入 0–0.10 档（稳定币≥5%、N/E≤160%、C/E≤65%）→ 同一组数据全部在线内
    _write_alpha_files(tmp_path, monkeypatch, alpha=0.05)
    loose = web.load_alpha_redline(EDGE_METRICS)
    assert loose['band'] == {'alpha_min': 0.0, 'alpha_max': 0.1}
    lines = {line['key']: line for line in loose['lines']}
    assert lines['net']['threshold_pct'] == pytest.approx(160.0)
    assert lines['contract']['threshold_pct'] == pytest.approx(65.0)
    assert lines['stable']['threshold_pct'] == pytest.approx(5.0)
    assert all(line['ok'] for line in lines.values())
    assert loose['all_ok'] is True


def test_load_alpha_redline_legacy_config_without_bands(tmp_path, monkeypatch):
    cfg = copy.deepcopy(_base_config())
    red = cfg['cycle_red_line']
    red.pop('bands', None)
    red.update({'max_net_ratio': 1.5, 'max_contract_ratio': 0.55, 'max_spot_ratio': 0.94})
    cfg['stable_ratio']['hard_min'] = 0.10
    _write_alpha_files(tmp_path, monkeypatch, alpha=0.15, config=cfg)
    r = web.load_alpha_redline(EDGE_METRICS)
    assert r['available'] is True
    assert r['band'] is None
    lines = {line['key']: line for line in r['lines']}
    assert lines['net']['threshold_pct'] == pytest.approx(150.0)
    assert lines['contract']['threshold_pct'] == pytest.approx(55.0)
    assert lines['stable']['threshold_pct'] == pytest.approx(10.0)
    assert r['all_ok'] is False


def test_load_alpha_redline_degrades_gracefully(tmp_path, monkeypatch):
    # 配置缺失
    monkeypatch.setattr(web, 'ALPHA_RULE_V2_CONFIG_FILE', str(tmp_path / 'missing_cfg.json'))
    r = web.load_alpha_redline(LIVE_METRICS)
    assert r['available'] is False and r['reason'] == '红线配置缺失'
    # 保证金字段不足
    _write_alpha_files(tmp_path, monkeypatch, alpha=0.15)
    r2 = web.load_alpha_redline({'positions': []})
    assert r2['available'] is False
    # 红线禁用
    cfg = copy.deepcopy(_base_config())
    cfg['cycle_red_line']['enabled'] = False
    _write_alpha_files(tmp_path, monkeypatch, alpha=0.15, config=cfg)
    r3 = web.load_alpha_redline(LIVE_METRICS)
    assert r3['available'] is False and r3['reason'] == '红线未启用'


def test_margin_state_and_api_expose_alpha_redline(tmp_path, monkeypatch, client):
    _write_alpha_files(tmp_path, monkeypatch, alpha=0.15)
    _write_margin_state(tmp_path, monkeypatch, LIVE_METRICS)
    view = web.load_margin_state()
    assert view['alpha_redline']['available'] is True
    assert view['alpha_redline']['all_ok'] is True
    assert len(view['alpha_redline']['lines']) == 3
    assert view['alpha_redline']['rule_next_check_at'] == '2026-12-26T12:00:00Z'

    _login(client)
    response = client.get('/api/margin_status')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['alpha_redline']['available'] is True
    assert payload['alpha_redline']['band'] == {'alpha_min': 0.1, 'alpha_max': 0.2}
    html = client.get('/').get_data(as_text=True)
    assert '仓位红线进度' in html
    assert 'id="rc-alpha-card"' in html
    assert 'id="rc-alpha-lines"' in html
    assert 'function renderAlphaRedline' in html
    assert "renderAlphaRedline(m)" in html
    assert 'rc-alpha-fill' in html


def test_margin_state_missing_has_alpha_redline_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'MARGIN_STATE_FILE', str(tmp_path / 'missing.json'))
    view = web.load_margin_state()
    assert view['available'] is False
    assert view['alpha_redline']['available'] is False
    assert view['alpha_redline']['lines'] == []
