# -*- coding: utf-8 -*-
"""AHR999 + 网格合并统计口径（交易所 BTCUSDC 仓位）。"""
import os
import sys

WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

os.environ.setdefault('WEB_DISABLE_EVENTLET', '1')
os.environ.setdefault('WEB_SESSION_SECRET', 'test-session-secret')
os.environ.pop('WEB_API_TOKEN', None)

import pytest  # noqa: E402

import web  # noqa: E402


@pytest.fixture()
def client():
    web.app.config['TESTING'] = True
    with web.app.test_client() as test_client:
        yield test_client


def test_merge_ahr_grid_position_uses_exchange_values(monkeypatch):
    monkeypatch.setattr(web, 'load_grid_historical_cost', lambda: {
        'quantity': 0.174, 'avg_price': 72599.7620689655, 'realized_pnl': 221.4134})
    ahr = {
        'position_quantity': 0.237,
        'position_avg_price': 72291.5542,
        'position_symbol': 'BTCUSD1',
        'status': 'AHR999 已暂停',
    }
    position = {
        'symbol': 'BTCUSDC',
        'position_side': 'long',
        'position_quantity': 0.411,
        'position_avg_price': 56765.63928846,
        'mark_price': 47478.1,
        'unrealized_pnl': -3817.17864755,
        'updated_at': '2026-12-09 10:00:00',
    }
    monkeypatch.setattr(web, 'load_um_btcusdc_position', lambda: position)

    merged = web.merge_ahr_grid_position(ahr)

    assert merged['symbol'] == 'BTCUSDC'
    assert merged['position_quantity'] == 0.411
    assert merged['position_avg_price'] == pytest.approx(72422.03637469586)
    assert merged['unrealized_pnl'] == pytest.approx(-10251.95785, abs=1e-4)
    assert merged['status'] == '持有'
    assert 'breakdown' not in merged
    assert 'grid_quantity' not in merged


def test_merge_ahr_grid_position_fail_open(monkeypatch):
    ahr = {'position_quantity': 0.237, 'position_avg_price': 72291.55}
    monkeypatch.setattr(web, 'load_um_btcusdc_position', lambda: None)
    assert web.merge_ahr_grid_position(ahr) == ahr


def test_template_has_no_grid_module(client):
    response = client.get('/')
    html = response.get_data(as_text=True)
    assert 'id="grid-section"' not in html
    assert '/api/grid_status' not in html
    assert '网格策略</h3>' not in html
    # 统一当前持仓：摸顶/AHR 互斥，不再单独渲染 AHR 子块
    assert 'id="top-position-stats"' in html
    assert 'bottom-ahr999-block' not in html
    # 2026-12-10 改名：展示 Alpha 抄底定投，不再显示旧称
    assert 'Alpha 抄底定投' in html
    assert 'AHR999 定投' not in html


def test_grid_api_removed(client):
    assert client.get('/api/grid_status').status_code == 404


def test_get_all_data_merges_without_mutating_source(monkeypatch):
    source = {
        'top': {'status': '空仓'},
        'bottom': {'status': 'AHR999 已暂停',
                   'ahr999': {'position_quantity': 0.237, 'position_avg_price': 72291.55},
                   'trade_records': []},
    }
    previous = web.data_storage.bottom_top_data
    web.data_storage.bottom_top_data = source
    try:
        monkeypatch.setattr(web, 'load_um_btcusdc_position', lambda: {
            'position_quantity': 0.411, 'position_avg_price': 56765.64,
            'mark_price': 47478.1, 'unrealized_pnl': -3817.18,
            'updated_at': '2026-12-09 10:00:00',
        })
        data = web.data_storage.get_all_data()
        assert data['bottom']['ahr999']['position_quantity'] == 0.411
        assert data['bottom_top']['bottom']['ahr999']['position_quantity'] == 0.411
        # 原始内存数据不被改写
        assert source['bottom']['ahr999']['position_quantity'] == 0.237
    finally:
        web.data_storage.bottom_top_data = previous


def test_merge_uses_ahr_avg_when_summary_already_merged(monkeypatch):
    ahr = {'position_quantity': 0.411, 'position_avg_price': 72422.03637469586,
           'execution_mode_text': '实盘运行'}
    position = {'position_quantity': 0.411, 'position_avg_price': 56765.63928846,
                'mark_price': 47478.1, 'unrealized_pnl': -3817.18,
                'updated_at': '2026-12-09 20:00:00'}
    monkeypatch.setattr(web, 'load_um_btcusdc_position', lambda: position)
    monkeypatch.setattr(web, 'load_grid_historical_cost', lambda: {
        'quantity': 0.174, 'avg_price': 72599.7620689655, 'realized_pnl': 221.4134})
    merged = web.merge_ahr_grid_position(ahr)
    assert merged['position_avg_price'] == pytest.approx(72422.03637469586)
    assert merged['unrealized_pnl'] == pytest.approx((47478.1 - 72422.03637469586) * 0.411, abs=1e-4)
    assert merged['execution_mode_text'] == '实盘运行'
