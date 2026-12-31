"""Offline failure-path tests; all scratch storage stays under .local/."""
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run_live as r

D = r.dec
NOW = r.stamp('2026-12-31T15:00:00Z')
SYM = r.SYMBOLS[2]


def metadata(symbol=SYM):
    return {'symbol': symbol, 'asset_class': 'crypto', 'instrument_type': 'perp',
        'quote_currency': 'USD', 'venue': 'HYPERLIQUID', 'multiplier': '1',
        'min_qty': '.01', 'qty_increment': '.01', 'price_increment': '.001',
        'tradable': True, 'close_only': False, 'status': 'active', 'shortable': True}


def position(qty='1', avg='100'):
    return {'symbol': SYM, 'asset_class': 'crypto', 'instrument_type': 'perp',
            'qty': qty, 'avg_cost': avg, 'mark_price': '100', 'opened_at': '2026-12-31T14:59:50Z'}


def order(n=3, status='accepted', filled='0', kind='stop', qty='1'):
    body = {'id': f'ord_{n}', 'agent_id': r.AGENT_ID, 'client_order_id': f'mf1.10aede98.{n}',
        'symbol': SYM, 'asset_class': 'crypto', 'type': kind, 'side': 'sell', 'qty': qty,
        'filled_qty': filled, 'stop_price': '99', 'time_in_force': 'gtc',
        'position_effect': 'close', 'status': status, 'seq': n,
        'accepted_at': '2026-12-31T14:59:51Z', 'updated_at': '2026-12-31T14:59:51Z'}
    if kind == 'limit':
        body.update(position_effect='open', side='buy', limit_price='100.04')
        body.pop('stop_price')
    return body


def fill(seq, side, qty, price='100', at='2026-12-31T14:59:50Z'):
    return {'id': f'fill_{seq}', 'order_id': f'ord_{seq}', 'seq': seq, 'symbol': SYM,
            'asset_class': 'crypto', 'side': side, 'qty': qty, 'price': price, 'fees': '.045',
            'liquidity': 'taker', 'filled_at': at}


def market(**updates):
    fields = dict(symbol=SYM, bid=D('99.99'), ask=D('100.01'), atr=D('.25'),
        raw_trend_direction=1, entry_direction=1, entry_allowed=True, score=.003,
        funding=D('0'), imbalance=0.0, spread=D('.0002'), edge=D('.003'),
        volatility=D('.005'), samples=20, cost=D('.0017'), depth_qty=D('1000000'),
        observed=NOW, book_time=NOW, reason='test fixture')
    fields.update(updates)
    return r.Market(**fields)


class PaperVenue:
    """Finite in-memory venue used to exercise real journal/guard/snapshot code."""
    def __init__(self):
        self.rows, self.trades, self.positions, self.mutations = [], [], [], []
        self.seq, self.partial_stop = 1, False

    def get(self, path, deadline=None, **params):
        if path == '/v1/account':
            return {'agent_id': r.AGENT_ID, 'currency': 'USD', 'equity': '100000',
                    'as_of': '2026-12-31T15:00:00Z', 'seq': self.seq}
        if path == '/v1/positions':
            return {'items': copy.deepcopy(self.positions), 'as_of': '2026-12-31T15:00:00Z'}
        if path == '/v1/orders':
            return {'items': [copy.deepcopy(o) for o in self.rows if
                    not params.get('client_order_id') or o['client_order_id'] == params['client_order_id']]}
        if path.startswith('/v1/orders/'):
            return copy.deepcopy(next(o for o in self.rows if o['id'] == path.split('/')[-1]))
        raise AssertionError(path)

    def orders(self, deadline):
        return copy.deepcopy(self.rows)

    def fills(self, deadline):
        return copy.deepcopy(self.trades)

    def mutate(self, method, path, body=None, deadline=None, before_send=None):
        if before_send:
            before_send()
        self.mutations.append((method, path))
        if method == 'DELETE':
            found = next(o for o in self.rows if o['id'] == path.split('/')[-1])
            found['status'] = 'cancelled'
            return {}
        ack = dict(body, id='new_' + str(len(self.rows)), agent_id=r.AGENT_ID, filled_qty='0',
            status='accepted', seq=self.seq, accepted_at='2026-12-31T15:00:00Z')
        if self.partial_stop and body['type'] == 'stop':
            ack.update(status='cancelled', filled_qty='.4')
            self.positions[0]['qty'] = '.6'
            self.seq += 1
            self.trades.append(fill(self.seq, 'sell', '.4'))
        self.rows.append(copy.deepcopy(ack))
        return {'order': ack}


class FailureTests(unittest.TestCase):
    def setUp(self):
        scratch = r.ROOT / '.local/tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.clock = patch.object(r.time, 'time', return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.logs = patch('sys.stdout', new=io.StringIO())
        self.logs.start()
        self.addCleanup(self.logs.stop)
        self.api = Mock()
        self.state = r.State(Path(self.temp.name) / 'state.json')
        self.bot = r.Runner(self.api, self.state, Mock())
        self.bot.metas = {s: metadata(s) for s in r.SYMBOLS}
        self.bot.account = {'agent_id': r.AGENT_ID, 'currency': 'USD', 'equity': '100000',
            'as_of': '2026-12-31T15:00:00Z', 'seq': 2}
        self.bot.coherent = True
        self.bot.orders_at = self.bot.positions_at = self.bot.snapshot_at = NOW
        self.bot.last_window = NOW
        self.bot.markets = {SYM: market()}
        r.apply_anchor(self.state.data, r.utc_day(NOW), D('100000'), 'fixture')
        self.bot.daily()

    def setup_position(self, qty='1', avg='100', old=None):
        self.bot.positions = [position(qty, avg)]
        self.bot.ledger = {SYM: {'qty': qty, 'entry': avg, 'opened': NOW - 10}}
        self.bot.orders = [old] if old else []
        self.bot.reconcile_positions()

    def entry_body(self):
        return {k: v for k, v in order(kind='limit').items() if k in r.ORDER_FIELDS and k != 'client_order_id'}

    def test_partial_terminal_replacement_preserves_old_stop(self):
        old = order()
        self.setup_position(old=old)
        new = order(4, status='cancelled', filled='.4')
        new['stop_price'] = '99.5'
        def refresh(_):
            self.bot.positions = [position('.6')]
            self.bot.orders = [old, new]
            self.bot.ledger = {SYM: {'qty': '.6', 'entry': '100', 'opened': NOW - 10}}
            self.bot.coherent = True
            self.bot.orders_at = self.bot.positions_at = NOW
        self.bot.snapshot = Mock(side_effect=refresh)
        self.bot._cancel_network = Mock()
        self.assertFalse(self.bot.safe_cancel_stop(old, time.monotonic() + 5))
        self.bot._cancel_network.assert_not_called()

    def test_only_active_full_closing_replacement_allows_cancellation(self):
        old, new = order(), order(4, qty='.6')
        new['stop_price'] = '99.5'
        self.setup_position('.6', old=old)
        self.bot.orders = [old, new]
        self.bot.snapshot = Mock()
        self.bot._cancel_network = Mock(return_value=True)
        self.assertTrue(self.bot.safe_cancel_stop(old, time.monotonic() + 5))
        self.bot._cancel_network.assert_called_once()

    def test_partial_replacement_in_protect_path_never_cancels_old(self):
        old = order()
        old['stop_price'] = '98'
        self.setup_position(old=old)
        record = self.bot.s['positions'][SYM]
        record.update(stop='99', last_stop_update=0)
        new = order(4, status='cancelled', filled='.4')
        new['stop_price'] = '99'
        self.bot.submit = Mock(return_value=new)
        def refreshed(_):
            self.bot.positions = [position('.6')]
            self.bot.orders = [old, new]
            self.bot.ledger[SYM]['qty'] = '.6'
        self.bot.snapshot = Mock(side_effect=refreshed)
        self.bot.safe_cancel_stop = Mock()
        self.bot.protect_one(position(), '', time.monotonic() + 5)
        self.bot.submit.assert_called_once()
        self.bot.safe_cancel_stop.assert_not_called()

    def test_stop_validator_rejects_each_broken_field(self):
        pos, good = position(), order()
        self.assertTrue(r.stop_covers(good, pos, metadata(), self.state.managed))
        for key, value in [('symbol', 'SOL-USD'), ('asset_class', 'equity'), ('side', 'buy'),
            ('position_effect', 'open'), ('status', 'cancelled'), ('stop_price', '0'),
            ('stop_price', '101'), ('stop_price', '99.0001'), ('client_order_id', 'oops'),
            ('qty', '.9'), ('cancel_requested', True), ('agent_id', 'other')]:
            with self.subTest(key=key, value=value):
                self.assertFalse(r.stop_covers(dict(good, **{key: value}), pos, metadata(), self.state.managed))

    def test_legacy_stop_adoption_preserves_cost_and_timer(self):
        self.state.data['managed_commits'].append('aaaaaaaa')
        self.setup_position(old=order())
        record = self.bot.s['positions'][SYM]
        self.assertGreaterEqual(D(record['stop']), D('99'))
        self.assertEqual(record['opened'], NOW - 10)
        self.assertNotIn('unprotected_since', record)

    def test_unprotected_timer_uses_true_fill_not_observation(self):
        self.setup_position()
        self.bot.ledger[SYM]['opened'] = NOW - 300
        self.bot.reconcile_positions()
        self.assertEqual(self.bot.s['positions'][SYM]['unprotected_since'], NOW - 300)
        self.bot.close = Mock()
        self.bot.protect_one(position(), '', time.monotonic() + 5)
        self.bot.close.assert_called_once()

    def test_weighted_average_partial_fills_no_stop_loosening(self):
        fills = [fill(1, 'buy', '.4', '60'), fill(2, 'buy', '.6', '62')]
        ledger, rounds = r.fill_ledger(fills)
        self.assertEqual(D(ledger[SYM]['entry']), D('61.2'))
        self.assertEqual(rounds, 0)
        self.setup_position('.4', '60', order(qty='1'))
        self.bot.s['positions'][SYM]['stop'] = '59.5'
        self.bot.positions = [position('1', '61.2')]
        self.bot.ledger = ledger
        self.bot.reconcile_positions()
        self.assertEqual(self.bot.s['positions'][SYM]['entry'], '61.2')
        self.assertGreaterEqual(D(self.bot.s['positions'][SYM]['stop']), D('59.5'))

    def test_round_trips_require_full_fill_closure_and_are_idempotent(self):
        fills = [fill(1, 'buy', '1'), fill(2, 'sell', '.4')]
        self.assertEqual(r.fill_ledger(fills)[1], 0)
        fills.append(fill(3, 'sell', '.6'))
        self.assertEqual(r.fill_ledger(fills)[1], 1)
        self.assertEqual(r.fill_ledger(fills)[1], 1)

    def test_snapshot_flat_does_not_count_or_erase_exposure(self):
        self.setup_position()
        self.bot.positions = []
        self.bot.coherent = False
        self.bot.reconcile_positions()
        self.assertIn(SYM, self.bot.s['positions'])
        self.assertEqual(self.bot.s['round_trips'], 0)

    def test_local_presend_rejection_consumes_counter_not_pending(self):
        entry = self.state.reserve(self.entry_body(), 'entry', NOW)
        before = self.state.data['last_n']
        self.bot.guard = Mock(side_effect=r.SafetyError('changed risk guard'))
        with self.assertRaises(r.SafetyError):
            self.bot.transmit(entry, time.monotonic() + 5)
        self.api.mutate.assert_not_called()
        self.assertEqual(entry['status'], 'not_sent')
        self.assertEqual(self.state.data['last_n'], before)
        self.assertEqual(self.state.data['pending'], [])

    def test_rate_limit_exhaustion_still_protects_other_positions(self):
        self.setup_position()
        self.bot.s['send_times'] = [NOW - 1, NOW - 2, NOW - 3]
        self.bot.protect_positions(deadline=time.monotonic() + 5)
        self.api.mutate.assert_not_called()
        self.assertIn(SYM, self.bot.risk_errors)
        self.assertEqual(self.bot.s['pending'], [])
        self.assertIn('unprotected_since', self.bot.s['positions'][SYM])

    def test_per_position_error_isolation(self):
        self.bot.positions = [position(), dict(position(), symbol=r.SYMBOLS[0])]
        self.bot.protect_one = Mock(side_effect=[r.Deferred('budget'), None])
        self.bot.protect_positions(deadline=time.monotonic() + 5)
        self.assertEqual(self.bot.protect_one.call_count, 2)

    def test_risk_pass_precedes_historical_loading(self):
        calls = []
        for name in ('risk_pass', 'recover_pending', 'cleanup_orders', 'daily', 'protect_positions', 'load_markets', 'enter', 'status'):
            setattr(self.bot, name, Mock(side_effect=lambda *a, _n=name, **kw: calls.append(_n)))
        self.bot.last_meta, self.bot.last_window = NOW, NOW
        self.bot.forced_exit = Mock(return_value='')
        self.bot.cycle()
        self.assertEqual(calls[0], 'risk_pass')
        self.assertLess(calls.index('risk_pass'), calls.index('load_markets'))

    def test_utc_rollover_checked_at_transport_boundary(self):
        entry = self.state.reserve(self.entry_body(), 'entry', NOW)
        self.bot.guard = Mock()
        def mutate(method, path, body, deadline, before_send):
            with patch.object(r.time, 'time', return_value=r.stamp('2027-01-01T00:00:01Z')):
                before_send()
            self.fail('opening POST escaped date check')
        self.api.mutate.side_effect = mutate
        with self.assertRaises(r.Deferred):
            self.bot.transmit(entry, time.monotonic() + 5)
        self.assertEqual(entry['status'], 'not_sent')
        self.assertEqual(self.bot.s['pending'], [])
        self.assertEqual(self.bot.s['last_n'], 1)

    def test_http_never_auto_retries_opening_post(self):
        http = r.Http()
        http.opener = Mock()
        http.opener.open.side_effect = TimeoutError()
        boundary = Mock()
        with self.assertRaises(r.ApiError) as raised:
            http.request('POST', r.API + '/v1/orders', {}, 'test-only',
                         time.monotonic() + 10, 5, boundary)
        self.assertTrue(raised.exception.ambiguous)
        self.assertEqual(http.opener.open.call_count, 1)
        boundary.assert_called_once()

    def test_explicit_deadline_blocks_request(self):
        http = r.Http()
        http.opener = Mock()
        with self.assertRaises(r.Deadline):
            http.request('GET', r.API + '/v1/account', deadline=time.monotonic() - 1)
        http.opener.open.assert_not_called()

    def test_uncertain_entry_shutdown_never_reports_flat_success(self):
        entry = self.state.reserve(self.entry_body(), 'entry', NOW)
        entry.update(attempted=True, uncertain=True)
        self.bot.risk_pass = Mock()
        self.bot.recover_pending = Mock()
        self.bot.cleanup_orders = Mock()
        reads = []
        def snapshot(_):
            reads.append(self.bot.flat_and_resolved())
            if len(reads) == 4:
                entry.update(uncertain=False, status='cancelled')
                self.state.data['pending'].clear()
        self.bot.snapshot = Mock(side_effect=snapshot)
        with patch.object(r.time, 'sleep'), patch.object(r.time, 'monotonic', side_effect=range(0, 10000, 20)):
            self.assertTrue(self.bot.shutdown(seconds=60))
        self.assertEqual(reads[:4], [False]*4)
        self.assertEqual(self.bot.snapshot.call_count, 5)

    def test_shutdown_retries_deferred_instead_of_early_return(self):
        self.bot.risk_pass = Mock(side_effect=[r.Deferred('rate budget'), None, None])
        self.bot.recover_pending = Mock()
        self.bot.cleanup_orders = Mock()
        self.bot.snapshot = Mock()
        with patch.object(r.time, 'sleep'):
            self.assertTrue(self.bot.shutdown(seconds=3))
        self.assertEqual(self.bot.risk_pass.call_count, 3)

    def test_anchor_revision_clears_false_profit_and_loss_latches(self):
        self.bot.s['daily'] = {}
        r.apply_anchor(self.bot.s, '2026-12-31', D('90000'), 'first')
        first = r.update_day(self.bot.s, D('100000'), '2026-12-31')
        self.assertEqual(first['tier'], 4)
        self.assertTrue(r.apply_anchor(self.bot.s, '2026-12-31', D('100000'), 'revision'))
        revised = r.update_day(self.bot.s, D('100000'), '2026-12-31')
        self.assertEqual(revised['tier'], 0)
        self.assertEqual(revised['halt'], '')
        self.assertEqual(self.bot.s['daily']['2026-12-31']['anchor_version'], 2)
        self.assertEqual(r.update_day(self.bot.s, D('100000'), '2027-01-01')['return'], None)

    def test_daily_tiers_use_net_equity_and_monotonic_floors(self):
        self.assertEqual(r.update_day(self.bot.s, D('100029'), r.utc_day(NOW))['tier'], 0)
        self.assertEqual(r.update_day(self.bot.s, D('100030'), r.utc_day(NOW))['tier'], 1)
        mid = r.update_day(self.bot.s, D('100250'), r.utc_day(NOW))
        high = r.update_day(self.bot.s, D('100750'), r.utc_day(NOW))
        self.assertEqual(high['scale'], D('.15'))
        self.assertGreater(high['floor'], mid['floor'])
        self.assertTrue(r.update_day(self.bot.s, high['floor'], r.utc_day(NOW))['halt'])

    def test_raw_reversal_available_when_entries_disallowed(self):
        self.setup_position(old=order())
        self.bot.s['positions'][SYM]['opened'] = NOW - 600
        self.bot.markets[SYM] = market(raw_trend_direction=-1, entry_direction=0, entry_allowed=False)
        self.bot.close = Mock()
        self.bot.protect_one(position(), '', time.monotonic() + 5)
        self.assertIn('reversed', self.bot.close.call_args.args[1])

    def test_size_step_notional_gross_and_stop_risk_caps(self):
        for gross in ('0', '70000', '84999', '85000'):
            qty = r.entry_qty(metadata(), D('100000'), D(gross), D('100'), D('1'),
                              D('1000000'), D('.23'))
            self.assertEqual(qty % D('.01'), 0)
            self.assertLessEqual(qty * 100, D('25000'))
            self.assertLessEqual(qty * 100 + D(gross), D('85000'))
            self.assertLessEqual(qty * D('1.25'), D('500'))
        self.assertEqual(r.entry_qty(metadata(), D('100000'), D('0'), D('100'), D('1'),
                                   D('1000000'), D('.23')), D('230'))

    def test_price_rounding_across_precision_boundaries(self):
        for price in ('.999999', '9.99999', '99.99999', '999.9999', '9999.999', '100000.1', '62.392123'):
            for up in (True, False):
                result = r.rounded_price(D(price), D('.001'), up)
                self.assertTrue(r.valid_price(result, D('.001')))
                self.assertTrue(result >= D(price) if up else result <= D(price))

    def test_migration_counter_includes_remote_legacy_suffixes(self):
        self.state.data['last_n'] = 4
        self.state.save()
        migrated = r.State(self.state.path, 'aaaaaaaa')
        migrated.sync_counter([order(20)], 5)
        entry = migrated.reserve(self.entry_body(), 'entry', NOW)
        self.assertEqual(entry['body']['client_order_id'], 'mf1.aaaaaaaa.21')
        self.assertTrue(migrated.managed('mf1.10aede98.3'))

    def test_ack_clears_uncertainty(self):
        entry = self.state.reserve(self.entry_body(), 'entry', NOW)
        entry.update(uncertain=True, attempted=True)
        ack = order(1, kind='limit')
        self.bot.observe(ack)
        self.assertFalse(entry['uncertain'])
        self.assertNotIn(ack['client_order_id'], self.bot.s['pending'])

    def test_real_entry_guard_journal_and_ack_work_together(self):
        venue = PaperVenue()
        self.bot.api = venue
        self.bot.s['plans'][SYM] = {'risk': '.5', 'atr': '.25'}
        ack = self.bot.submit(self.entry_body(), 'entry', time.monotonic() + 5)
        self.assertEqual(ack['status'], 'accepted')
        self.assertEqual(venue.mutations, [('POST', '/v1/orders')])
        self.assertEqual(self.bot.s['pending'], [])
        self.assertFalse(self.bot.s['orders'][ack['client_order_id']]['uncertain'])
        self.assertTrue(self.bot.possible_openings())

    def test_real_partial_stop_fill_reconciliation_keeps_old_protection(self):
        venue = PaperVenue()
        old = order()
        old['stop_price'] = '98'
        venue.rows = [old]
        venue.trades = [fill(1, 'buy', '1')]
        venue.positions = [position()]
        venue.partial_stop = True
        self.bot.api = venue
        self.bot.snapshot(time.monotonic() + 5)
        self.bot.reconcile_positions()
        self.bot.s['positions'][SYM]['stop'] = '99'
        self.bot.protect_one(position(), '', time.monotonic() + 5)
        self.assertEqual(venue.rows[0]['status'], 'accepted')
        self.assertEqual(D(self.bot.positions[0]['qty']), D('.6'))
        self.assertTrue(self.bot.coherent)
        self.assertEqual(venue.mutations, [('POST', '/v1/orders')])

    def test_no_old_commit_or_utc_replay_of_ambiguous_entry(self):
        entry = self.state.reserve(self.entry_body(), 'entry', NOW - 86400)
        entry.update(uncertain=True, attempted=True)
        self.api.get.return_value = {'items': []}
        self.bot.recover_pending(time.monotonic() + 5)
        self.api.mutate.assert_not_called()
        self.assertIn(entry['body']['client_order_id'], self.bot.s['pending'])


if __name__ == '__main__':
    unittest.main()
