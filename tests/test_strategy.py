"""Offline regressions for consolidation, protection, costs and honest signals."""
import copy
import io
import time
import unittest
from unittest.mock import Mock, patch

import test_run_live as fixtures
from test_run_live import D, NOW, SYM, PaperVenue, fill, market, metadata, order, position, r


def setup_bars(direction=1):
    candles, series = {}, {}
    for tf, duration in r.MarketData.INTERVALS.items():
        rows = []
        for i in range(80):
            rows.append({'t':int((NOW-(80-i)*duration)*1000),'o':'100.08','h':'100.20',
                         'l':'99.94','c':'100.0','v':'100','tf':tf})
        rows[-1].update(o='100.02',c='100.10',h='100.15',l='99.99')
        if direction<0:
            for bar in rows:
                bar.update(o=str(200-D(bar['o'])),c=str(200-D(bar['c'])),
                           h=str(200-D(bar['l'])),l=str(200-D(bar['h'])))
        candles[tf] = rows
        trend = D('.30') if tf=='5m' else D('1.10')
        series[tf] = [(direction*trend,D('.25'),D('100'))]*len(rows)
    return candles,series


def book_at(now=NOW):
    return {'time':int(now*1000),'levels':[
        [{'px':'100.09','sz':'10'},{'px':'100.08','sz':'100000'}],
        [{'px':'100.11','sz':'10'},{'px':'100.12','sz':'100000'}]]}


class UpgradeTests(unittest.TestCase):
    setUp = fixtures.FailureTests.setUp
    setup_position = fixtures.FailureTests.setup_position
    entry_body = fixtures.FailureTests.entry_body

    def test_tags_require_both_literal_dots(self):
        self.assertTrue(r.TAG.fullmatch('mf1.aec7a2df.11'))
        for tag in ('mf1Xa ec7a2df.11','mf1xaec7a2df.11','mf1.aec7a2dfx11','mf1.aec7a2df.0'):
            self.assertIsNone(r.TAG.fullmatch(tag))

    def test_full_residual_large_reduce_only_stop_passes_opening_cap(self):
        self.setup_position('500',old=order(qty='500'))
        body = {k:v for k,v in order(8,qty='500').items() if k in r.ORDER_FIELDS}
        body['client_order_id'] = self.state.prefix+'8'
        body['stop_price'] = '99.6'
        self.bot.guard({'body':body,'purpose':'stop'})
        body.update(position_effect='open',type='limit',side='buy',limit_price='100.04')
        body.pop('stop_price')
        with self.assertRaisesRegex(r.SafetyError,'notional'):
            self.bot.guard({'body':body,'purpose':'entry','utc_day':r.utc_day(NOW)})

    def test_large_reduce_only_market_close_uses_full_quantity(self):
        self.setup_position('500',old=order(qty='500'))
        self.bot.submit = Mock()
        self.bot.close(self.bot.positions[0],'forced',time.monotonic()+5)
        self.assertEqual(D(self.bot.submit.call_args.args[0]['qty']),D('500'))

    def test_uncertain_journal_outside_pending_blocks_flat_and_openings(self):
        entry = self.state.reserve(self.entry_body(),'entry',NOW)
        self.state.data['pending'].clear()
        entry.update(attempted=True,uncertain=True,status='uncertain')
        self.assertTrue(self.bot.possible_openings())
        self.assertFalse(self.bot.flat_and_resolved())
        self.api.get.return_value = {'items':[]}
        self.bot.recover_pending(time.monotonic()+5)
        self.assertIn(entry['body']['client_order_id'],self.state.data['pending'])
        self.api.mutate.assert_not_called()

    def test_orphan_closing_order_prevents_shutdown_until_canceled(self):
        orphan = order(8,kind='market')
        self.bot.orders = [orphan]
        self.assertFalse(self.bot.flat_and_resolved())
        self.bot.risk_pass = Mock()
        self.bot.recover_pending = Mock()
        self.bot.snapshot = Mock()
        states = []
        def cleanup(_):
            states.append(self.bot.flat_and_resolved())
            if len(states)==3:
                orphan['status']='cancelled'
        self.bot.cleanup_orders = Mock(side_effect=cleanup)
        with patch.object(r.time,'sleep'),patch.object(r.time,'monotonic',side_effect=range(0,10000,30)):
            self.assertTrue(self.bot.shutdown())
        self.assertEqual(states[:3],[False]*3)
        self.assertEqual(len(states),4)

    def test_cleanup_actually_cancels_flat_orphan_closing_limit(self):
        orphan = order(7,kind='market')
        self.bot.orders = [orphan]
        self.bot._cancel_network = Mock()
        self.bot.cleanup_orders(time.monotonic()+5)
        self.bot._cancel_network.assert_called_once_with(orphan,unittest.mock.ANY)

    def test_cleanup_preserves_orphan_if_opening_ambiguous(self):
        self.state.reserve(self.entry_body(),'entry',NOW)
        self.bot.orders = [order(7,kind='market')]
        self.bot._cancel_network = Mock()
        self.bot.cleanup_orders(time.monotonic()+5)
        self.bot._cancel_network.assert_not_called()

    def test_flat_requires_fresh_coherence_ledger_and_zero_working_orders(self):
        self.assertTrue(self.bot.flat_and_resolved())
        self.bot.ledger = {SYM:{'qty':'1'}}
        self.assertFalse(self.bot.flat_and_resolved())
        self.bot.ledger = {}
        self.bot.coherent = False
        self.assertFalse(self.bot.flat_and_resolved())
        self.bot.coherent = True
        self.bot.snapshot_at = NOW-16
        self.assertFalse(self.bot.flat_and_resolved())

    def test_daily_table_thresholds_floors_scales_and_trails(self):
        for idx,tier in enumerate(r.DAILY_TIERS,1):
            with self.subTest(tier=idx):
                data = {'daily':{}}
                r.apply_anchor(data,'2026-12-31',D('100000'),'fixture')
                peak = D('100000')*(1+tier.peak)
                below = r.update_day(data,peak-D('.001'),'2026-12-31')
                self.assertEqual(below['tier'],idx-1)
                actual = r.update_day(data,peak,'2026-12-31')
                self.assertEqual(actual['tier'],idx)
                self.assertEqual(actual['scale'],tier.scale)
                self.assertEqual(actual['trail_atr'],tier.trail_atr)
                self.assertEqual(actual['floor'],max(below['floor'] or D('0'),
                    D('100000')*(1+tier.floor),peak-D('100000')*tier.giveback))
                self.assertTrue(r.update_day(data,actual['floor'],'2026-12-31')['halt'])

    def test_policy_migration_does_not_reinterpret_old_tier(self):
        daily = self.bot.s['daily'][r.utc_day(NOW)]
        daily.update(tier=3,policy_version=2,peak_net='100035',floor_equity='100020')
        result = r.update_day(self.bot.s,D('100034'),r.utc_day(NOW))
        self.assertEqual(result['tier'],1)
        self.assertGreaterEqual(result['floor'],D('100020'))
        self.assertEqual(daily['policy_version'],r.DAILY_POLICY_VERSION)

    def test_early_tier_existing_tighter_stop_is_acknowledged(self):
        old = order()
        old['stop_price']='99.98'
        self.setup_position(old=old)
        self.bot.day.update(tier=1,trail_atr=D('1.1'))
        self.bot.s['positions'][SYM]['stop']=old['stop_price']
        self.bot.protect_one(self.bot.positions[0],'',time.monotonic()+5)
        self.assertEqual(self.bot.s['positions'][SYM]['stop_tier'],1)
        self.assertFalse(self.bot.protection_pending())

    def test_breakeven_arm_tightens_without_blind_cancellation(self):
        self.setup_position(old=order())
        rec = self.bot.s['positions'][SYM]
        rec.update(risk='1',atr='.25')
        mark = (D('100')*(1+r.TAKER_FEE)+r.BREAKEVEN_R)/(1-r.TAKER_FEE)
        self.bot.positions[0]['mark_price']=str(mark)
        self.bot.markets[SYM]=market(bid=mark,ask=mark+D('.02'))
        self.bot.submit=Mock(return_value=None)
        self.bot.snapshot=Mock()
        self.bot.safe_cancel_stop=Mock()
        self.bot.protect_one(self.bot.positions[0],'',time.monotonic()+5)
        self.assertEqual(rec['profit_lock_level'],1)
        stop = D(self.bot.submit.call_args.args[0]['stop_price'])
        self.assertGreaterEqual(stop-D('100')-r.TAKER_FEE*(D('100')+stop),D('100')*r.BREAKEVEN_BUFFER)
        self.bot.safe_cancel_stop.assert_not_called()

    def test_one_r_arms_point65_atr_trail(self):
        self.setup_position(old=order())
        rec = self.bot.s['positions'][SYM]
        rec.update(risk='1',atr='.25')
        self.bot.positions[0]['mark_price']='101.2'
        self.bot.markets[SYM]=market(bid=D('101.2'),ask=D('101.22'))
        self.bot.submit=Mock(return_value=None)
        self.bot.snapshot=Mock()
        self.bot.protect_one(self.bot.positions[0],'',time.monotonic()+5)
        self.assertEqual(rec['profit_lock_level'],2)
        self.assertGreaterEqual(D(self.bot.submit.call_args.args[0]['stop_price']),D('101.2')-D('.65')*D('.25'))

    def test_pending_protection_skips_all_optional_history(self):
        self.setup_position(old=order())
        self.bot.s['positions'][SYM].update(profit_lock_level=1,server_profit_lock_level=0)
        self.bot.risk_pass=Mock()
        self.bot.load_markets()
        self.bot.feed.snapshot.assert_not_called()
        self.assertTrue(self.bot.protection_pending())

    def test_aggregate_budget_below_loss_halt_includes_opening_ambiguity(self):
        self.assertEqual(self.bot.remaining_loss_budget(),D('725'))
        self.bot.s['plans'][SYM]={'risk':'.5'}
        entry=self.state.reserve(self.entry_body(),'entry',NOW)
        entry.update(uncertain=True,attempted=True)
        self.bot.s['pending'].clear()
        self.assertLess(self.bot.remaining_loss_budget(),D('725'))
        self.assertEqual(self.bot.remaining_loss_budget(entry['body']['client_order_id']),D('725'))

    def test_guard_rejects_combined_risk_even_if_each_trade_is_small(self):
        self.bot.net_equity=D('99300')
        self.bot.s['plans'][SYM]={'risk':'.5'}
        body=self.entry_body()
        body['qty']='100'
        entry=self.state.reserve(body,'entry',NOW)
        self.bot.daily=Mock()
        with self.assertRaisesRegex(r.Deferred,'aggregate stressed'):
            self.bot.guard(entry)

    def test_existing_stressed_exposure_exceeding_daily_budget_forces_exit(self):
        self.setup_position('200',old=order(qty='200'))
        self.bot.net_equity=D('99300')
        self.assertIn('aggregate stressed',self.bot.forced_exit())

    def test_positive_pullbacks_on_all_pairs_pass_actual_quantity_entry_guards(self):
        candles,series=setup_bars()
        feed=r.MarketData()
        self.bot.feed=feed
        feed.history=Mock(return_value={d:r.History(20,D('.004'),D('.002')) for d in (-1,1)})
        for coin,symbol in zip(r.COINS,r.SYMBOLS):
            feed.cache.update({(coin,k):(0,rows) for k,rows in candles.items()})
            feed.books[coin]=book_at()
            signal=market(symbol=symbol,bid=D('100.09'),ask=D('100.11'))
            with patch.object(r,'trend_series',side_effect=lambda rows:series[rows[0]['tf']]):
                signal=feed.assess(signal,D('100'),r.TAKER_FEE)
                self.assertTrue(signal.entry_allowed,signal.reason)
                self.bot.markets[symbol]=signal
                self.bot.s['plans'][symbol]={'risk':'.375','atr':'.25'}
                body=dict(self.entry_body(),symbol=symbol,qty='100',limit_price='100.15')
                entry=self.state.reserve(body,'entry',NOW)
                self.bot.guard(entry)
                self.state.not_sent(entry,'offline guard test; no transport invoked')
        self.api.mutate.assert_not_called()

    def test_exit_estimate_only_future_fee_no_inherited_entry_fee(self):
        self.setup_position(old=order())
        self.bot.feed=r.MarketData()
        book=book_at()
        book['levels'][0][0]['px']='100'
        self.bot.feed.books['SOL']=book
        self.assertEqual(self.bot.exit_cost_for(self.bot.positions[0]),D('100')*(r.TAKER_FEE+r.EXIT_EXECUTION_RESERVE))

    def test_repricing_does_not_double_charge_observed_fee_increment(self):
        self.bot.fee_rate=Mock(return_value=D('.0007'))
        priced=market(cost=D('.00185'),edge=D('.001'))
        self.assertEqual(self.bot.reprice(priced,D('1')).edge,priced.edge)


class SignalTests(unittest.TestCase):
    def test_depth_cost_increases_with_quantity_and_has_separate_reserves(self):
        m=market(bid=D('100.09'),ask=D('100.11'))
        book=book_at()
        small=r.quantity_cost(book,m,D('1'),1,r.TAKER_FEE)
        large=r.quantity_cost(book,m,D('100'),1,r.TAKER_FEE)
        self.assertGreater(large.total,small.total)
        self.assertGreater(large.entry_depth,0)
        self.assertGreater(large.exit_depth,0)
        self.assertEqual(small.entry_reserve,r.ENTRY_EXECUTION_RESERVE)
        self.assertEqual(small.exit_reserve,r.EXIT_EXECUTION_RESERVE)
        self.assertAlmostEqual(small.entry_fee+small.exit_fee,2*r.TAKER_FEE)

    def test_depth_exhaustion_and_unexecutable_limit_fail_closed(self):
        m=market(bid=D('100.09'),ask=D('100.11'))
        with self.assertRaises(r.SafetyError):
            r.quantity_cost(book_at(),m,D('1000000'),1,r.TAKER_FEE)
        with self.assertRaises(r.Deferred):
            r.quantity_cost(book_at(),m,D('100'),1,r.TAKER_FEE,D('100.11'))
        # VWAP fits, but the marginal level exceeds the collar.
        book=book_at()
        book['levels'][1][0]['sz']='99'
        with self.assertRaises(r.Deferred):
            r.quantity_cost(book,m,D('100'),1,r.TAKER_FEE,D('100.111'))

    def test_adverse_funding_charged_and_favorable_not_assumed(self):
        m=market(bid=D('100.09'),ask=D('100.11'),funding=D('.0001'))
        self.assertEqual(r.quantity_cost(book_at(),m,D('1'),1,r.TAKER_FEE).funding,D('.0002'))
        self.assertEqual(r.quantity_cost(book_at(),m,D('1'),-1,r.TAKER_FEE).funding,0)

    def test_contract_multiplier_converts_to_base_depth_units(self):
        m=market(bid=D('100.09'),ask=D('100.11'))
        base=r.quantity_cost(book_at(),m,D('100'),1,r.TAKER_FEE)
        contracts=r.quantity_cost(book_at(),m,D('1000'),1,r.TAKER_FEE,multiplier=D('.1'))
        self.assertEqual(base.total,contracts.total)
        meta=dict(metadata(),multiplier='.1')
        qty=r.entry_qty(meta,D('100000'),D('0'),D('100'),D('.5'),D('10'),D('.23'))
        self.assertEqual(qty*D('.1'),D('.5'))

    def test_real_pullback_reclaim_long_and_short_and_chase_rejected(self):
        for direction in (-1,1):
            candles,series=setup_bars(direction)
            indices={k:len(v)-1 for k,v in candles.items()}
            self.assertTrue(r.pullback_reclaim(candles,series,indices,direction))
            candles['5m'][-1]['c']=str(D('100')+direction*D('1.5'))
            self.assertFalse(r.pullback_reclaim(candles,series,indices,direction))

    def test_continuation_without_prior_opposing_pullback_is_rejected(self):
        candles,series=setup_bars()
        for row in candles['5m'][:-1]:
            row.update(o='99.99',c='100')
        self.assertFalse(r.pullback_reclaim(candles,series,{k:79 for k in candles},1))

    def test_negative_history_has_no_penalty_cap(self):
        history=r.History(80,D('-.01'),D('.004'))
        edge,_,diag=r.shrink_edge(history,[D('.3'),D('1.8'),D('1.8')],1,D('.004'),.5,D('.0013'))
        self.assertLess(edge,0)
        self.assertFalse(diag['historical_penalty_capped'])
        weight=D(80)/D(104)
        expected=weight*history.mean_gross+(1-weight)*(diag['directional_prior_net']+D('.0013'))
        self.assertEqual(edge,expected-D('.0013')-diag['uncertainty_reserve'])

    def assess_history(self,history):
        candles,series=setup_bars()
        feed=r.MarketData()
        feed.cache={( 'SOL',k):(0,v) for k,v in candles.items()}
        feed.books['SOL']=book_at()
        feed.history=Mock(return_value={1:history,-1:history})
        with patch.object(r,'trend_series',side_effect=lambda rows:series[rows[0]['tf']]):
            return feed.assess(market(bid=D('100.09'),ask=D('100.11')),D('1'),r.TAKER_FEE)

    def test_negative_empirical_mean_veto_even_with_positive_live_prior(self):
        assessed=self.assess_history(r.History(2,D('.0002'),D('.00001')))
        self.assertFalse(assessed.entry_allowed)
        self.assertIn('negative empirical',assessed.reason)

    def test_mature_lower_bound_veto_has_no_strong_regime_exemption(self):
        assessed=self.assess_history(r.History(60,D('.0015'),D('.02')))
        self.assertFalse(assessed.entry_allowed)
        self.assertIn('mature empirical',assessed.reason)

    def test_all_three_symbols_bootstrap_and_pass_positive_pullback_assessment(self):
        candles,series=setup_bars()
        for coin in r.COINS:
            with self.subTest(coin=coin),patch.object(r.time,'time',return_value=NOW),patch('sys.stdout',new=io.StringIO()):
                feed=r.MarketData()
                def info(body,deadline):
                    if body['type']=='candleSnapshot':
                        return copy.deepcopy(candles[body['req']['interval']])
                    if body['type']=='metaAndAssetCtxs':
                        return [{'universe':[{'name':c} for c in r.COINS]},[{'markPx':'100.10','funding':'0'}]*3]
                    book=book_at()
                    feed.books[coin]=book
                    return book
                feed.info=info
                feed.history=Mock(return_value={d:r.History(20,D('.004'),D('.002')) for d in (-1,1)})
                with patch.object(r,'trend_series',side_effect=lambda rows:series[rows[0]['tf']]):
                    feed.bootstrap_symbol(coin,time.monotonic()+5)
                    m=feed.snapshot(coin,time.monotonic()+5)
                self.assertEqual(m.samples,20)
                self.assertTrue(m.entry_allowed,m.reason)
                self.assertGreater(m.edge,r.NET_MARGIN)
                self.assertIn(coin,feed.bootstrapped)
                self.assertTrue(all(len(feed.cache[(coin,k)][1])==80 for k in feed.INTERVALS))


if __name__=='__main__':
    unittest.main()
