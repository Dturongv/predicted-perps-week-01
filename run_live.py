r"""Foreground Predicted paper-perpetual runner (Python 3.13, standard library).

    python -B .\run_live.py --check   # finite, no trading mutations
    python -B .\run_live.py           # foreground; Ctrl+C requests flattening

The sandbox entrypoint remains main.py. Live tags use the submitted SHA receipt
in ignored .local/submitted_commit.json, verified against the checked-out HEAD.
Stops limit intended risk; gaps, outages and execution costs can exceed it.
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import email.utils
import http.client
import json
import math
import os
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
API, INFO = 'https://api.predicted.gg', 'https://api.hyperliquid.xyz/info'
HANDLE, AGENT_ID = 'kestrel-perps-z2s5', 'agt_t776kgyw4erax5ss62mky4mfxm'
LEGACY_COMMIT = '10aede98'
BIND_ID = 'mf1:w5cmhquibqdtnkzw2zpbjrzodcj4g5uxwk5cfnke'
COINS = ('BTC', 'ETH', 'SOL')
SYMBOLS = tuple(f'{c}-PERP.HYPERLIQUID' for c in COINS)
RACE_FROM, RACE_TO = '2026-12-26T23:48:00Z', '2027-01-02T23:48:00Z'
ZERO, ONE = Decimal('0'), Decimal('1')
ORDER_CAP, LEVERAGE_CAP = Decimal('.245'), Decimal('.85')
MAX_TRADE_RISK = Decimal('.005')
TAKER_FEE, SLIPPAGE = Decimal('.00045'), Decimal('.00030')
OPEN = frozenset(('accepted', 'partially_filled'))
FINAL = frozenset(('filled', 'cancelled', 'canceled', 'rejected', 'expired'))
TAG = re.compile(r'^mf1.([0-9a-f]{8}).([1-9][0-9]*)$')
ORDER_FIELDS = ('client_order_id', 'symbol', 'asset_class', 'side', 'qty', 'type',
                'time_in_force', 'position_effect', 'stop_price', 'limit_price')


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def stamp(value: str) -> float:
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp needs a timezone')
    return parsed.timestamp()


RACE_START, RACE_END = stamp(RACE_FROM), stamp(RACE_TO)


def dec(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError('nonfinite decimal')
    return result


def ds(value: Decimal) -> str:
    return format(value, 'f')


def log(event: str, **fields: Any) -> None:
    print(utcnow().isoformat(timespec='seconds').replace('+00:00', 'Z'), event,
          json.dumps(fields, default=str, separators=(',', ':'), allow_nan=False), flush=True)


class SafetyError(RuntimeError):
    pass


class Deferred(RuntimeError):
    pass


class Deadline(Deferred):
    pass


class ApiError(RuntimeError):
    def __init__(self, status=0, code='network', retry_after=0.0, ambiguous=False):
        self.status, self.code = status, code
        self.retry_after, self.ambiguous = retry_after, ambiguous
        super().__init__(f'HTTP {status} {code}')


def remaining(deadline: float) -> float:
    value = deadline - time.monotonic()
    if value <= 0:
        raise Deadline('HTTP operation deadline exhausted')
    return value


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmpdir = ROOT / '.local' if path.parent == ROOT else path.parent
    tmpdir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='order-state-', suffix='.tmp', dir=tmpdir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, sort_keys=True, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load_env(path: Path = ROOT / '.env') -> dict[str, str]:
    result = {}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip().removeprefix('export ')
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in (chr(34), chr(39)):
                value = value[1:-1]
            result[key.strip()] = value
    if not result.get('CT_API_KEY'):
        raise SafetyError('CT_API_KEY missing from local .env')
    for key, expected in (('PREDICTED_AGENT_HANDLE', HANDLE), ('PREDICTED_AGENT_ID', AGENT_ID)):
        if result.get(key) != expected:
            raise SafetyError(f'{key} does not match this agent')
    if result.get('PREDICTED_API_URL', API).rstrip('/') != API:
        raise SafetyError('unapproved Predicted host')
    return result


def submitted_commit(env: dict, check_only: bool) -> str:
    head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True,
                          text=True, check=True, timeout=5).stdout.strip()
    if not re.fullmatch('[0-9a-f]{40}', head):
        raise SafetyError('invalid git HEAD')
    receipt_path = ROOT / '.local/submitted_commit.json'
    if receipt_path.exists():
        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
        if receipt.get('commit_sha') != head or not receipt.get('submission_id'):
            if not check_only:
                raise SafetyError('submitted receipt and HEAD differ')
        elif not check_only and env.get('RACE_COMMIT8') != head[:8]:
            raise SafetyError('local RACE_COMMIT8 disagrees with submitted receipt')
    elif not check_only:
        raise SafetyError('missing .local/submitted_commit.json; submit before trading')
    if not check_only:
        dirty = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'],
                               cwd=ROOT, capture_output=True, text=True, check=True, timeout=5).stdout
        if dirty.strip():
            raise SafetyError('tracked strategy differs from submitted commit')
    return head[:8]


class InstanceLock:
    def __init__(self, path: Path = ROOT / '.local/run_live.lock'):
        self.path, self.stream = path, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open('a+b')
        self.stream.seek(0)
        if not self.stream.read(1):
            self.stream.write(b'0')
            self.stream.flush()
        self.stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.stream.close()
            raise SafetyError('another runner holds the local instance lock') from None
        return self

    def __exit__(self, *_):
        if self.stream:
            self.stream.close()


def retry_seconds(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError):
            return 0.0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method: str, url: str, body: dict | None = None, key: str | None = None,
                deadline: float | None = None, attempts: int = 2,
                before_send: Callable[[], None] | None = None) -> Any:
        deadline = deadline if deadline is not None else time.monotonic() + 12
        data = None if body is None else json.dumps(body, sort_keys=True,
                    separators=(',', ':'), allow_nan=False).encode('utf-8')
        headers = {'User-Agent': 'KestrelPerps/2.0', 'Accept': 'application/json', 'Cache-Control': 'no-cache'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        if key:
            if not url.startswith(API + '/'):
                raise SafetyError('refusing to send the key to another host')
            headers['Authorization'] = 'Bearer ' + key
        mutation = key is not None and method != 'GET'
        if mutation:
            attempts = 1  # each mutation attempt must be separately journaled
        for attempt in range(attempts):
            timeout = min(4.0, remaining(deadline))
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            sent = False
            try:
                if before_send:
                    before_send()
                remaining(deadline)
                sent = True
                with self.opener.open(req, timeout=timeout) as response:
                    chunks, size = [], 0
                    while True:
                        budget = min(4.0, remaining(deadline))
                        raw_socket = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
                        if raw_socket is not None:
                            raw_socket.settimeout(budget)
                        chunk = response.read1(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        size += len(chunk)
                        if size > 16 * 1024 * 1024:
                            raise ValueError('oversized API response')
                    remaining(deadline)
                    return json.loads(b''.join(chunks))
            except urllib.error.HTTPError as exc:
                pause, status = retry_seconds(exc.headers.get('Retry-After')), exc.code
                exc.close()
                failure = ApiError(status, 'http_error', pause,
                                   mutation and status not in (400, 401, 403, 404, 422, 429))
                if status not in (408, 425, 429, 500, 502, 503, 504):
                    raise failure from None
            except Deadline:
                if mutation and sent:
                    raise ApiError(code='deadline_after_send', ambiguous=True) from None
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError,
                    http.client.HTTPException, ValueError, UnicodeError):
                failure = ApiError(ambiguous=mutation and sent)
            if attempt + 1 >= attempts:
                raise failure from None
            delay = max(failure.retry_after, float(2 ** attempt))
            if delay + .1 >= remaining(deadline):
                raise failure from None
            log('HTTP_RETRY', method=method, status=failure.status, seconds=delay)
            time.sleep(delay)
        raise AssertionError('unreachable')


class Predicted:
    def __init__(self, key: str, live=False, http: Http | None = None):
        self.key, self.live, self.http = key, live, http or Http()

    def get(self, path: str, deadline: float | None = None, **params) -> Any:
        query = '?' + urllib.parse.urlencode(params) if params else ''
        return self.http.request('GET', API + path + query, key=self.key, deadline=deadline)

    def mutate(self, method: str, path: str, body=None, deadline=None, before_send=None):
        if not self.live:
            raise SafetyError('trading mutations disabled in --check mode')
        if not (method == 'POST' and path == '/v1/orders' or method == 'DELETE' and
                re.fullmatch(r'/v1/orders/[A-Za-z0-9_-]+', path)):
            raise SafetyError('unapproved execution endpoint')
        return self.http.request(method, API + path, body, self.key, deadline, 1, before_send)

    def pages(self, path: str, deadline: float, **params) -> list[dict]:
        items, cursor, seen = {}, 0, set()
        for _ in range(100):
            remaining(deadline)
            page = self.get(path, deadline=deadline, after=cursor, limit=200, **params)
            for item in page['items']:
                items[item['id']] = item
            if not page.get('has_more'):
                return list(items.values())
            cursor = page.get('next_cursor')
            if cursor is None or str(cursor) in seen:
                raise SafetyError('nonadvancing API pagination')
            seen.add(str(cursor))
        raise SafetyError('API pagination exceeded finite safety budget')

    def orders(self, deadline: float) -> list[dict]:
        return self.pages('/v1/orders', deadline, status='all')

    def fills(self, deadline: float) -> list[dict]:
        return self.pages('/v1/fills', deadline)

    def window(self, deadline: float):
        return self.get(f'/v1/agents/{HANDLE}/window', deadline=deadline,
                        **{'from': RACE_FROM, 'to': RACE_TO, 'class': 'crypto', 'instrument_type': 'perp'})


class State:
    def __init__(self, path: Path = ROOT / '.order_seq.json', commit8: str = LEGACY_COMMIT):
        self.path, self.commit8 = path, commit8
        if not re.fullmatch('[0-9a-f]{8}', commit8):
            raise SafetyError('invalid submitted commit tag')
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise SafetyError('unreadable state; never reset the counter') from exc
            if self.data.get('version') not in (1, 2) or self.data.get('handle') != HANDLE:
                raise SafetyError('unsupported state identity/version')
        else:
            self.data = {'version': 2, 'handle': HANDLE, 'last_n': 0}
        d = self.data
        old = d.get('commit8', LEGACY_COMMIT)
        if not re.fullmatch('[0-9a-f]{8}', old):
            raise SafetyError('invalid prior state commit')
        d['managed_commits'] = sorted(set(d.get('managed_commits', [])) | {old, LEGACY_COMMIT, commit8})
        if any(not re.fullmatch('[0-9a-f]{8}', c) for c in d['managed_commits']):
            raise SafetyError('invalid managed commit list')
        for key, default in {'pending': [], 'orders': {}, 'positions': {}, 'plans': {},
                'daily': {}, 'cooldown': {}, 'round_trips': 0, 'fills': {},
                'send_times': [], 'blocked_until': 0, 'halt': '', 'peak_equity': '0'}.items():
            d.setdefault(key, default)
        if isinstance(d['pending'], str):
            d['pending'] = [d['pending']]
        if not isinstance(d['last_n'], int) or d['last_n'] < 0 or not isinstance(d['pending'], list):
            raise SafetyError('invalid persistent counter or pending journal')
        if any(c not in d['orders'] for c in d['pending']):
            raise SafetyError('pending submission has no exact persisted body')
        if d['version'] == 1:
            for day in d['daily'].values():
                day.update(anchor_version=1, tier=0)
                for key in ('protect', 'halt', 'peak_equity'):
                    day.pop(key, None)
            for client, entry in d['orders'].items():
                if entry.get('order_id') and client not in d['pending']:
                    entry['uncertain'] = False
        d.update(version=2, commit8=commit8)
        self.sync_counter([], 0)

    @property
    def prefix(self):
        return f'mf1.{self.commit8}.'

    def managed(self, client: str) -> bool:
        match = TAG.fullmatch(client)
        return bool(match and match[1] in self.data['managed_commits'])

    def save(self):
        atomic_json(self.path, self.data)

    def sync_counter(self, orders: list[dict], accepted=0):
        clients = [o.get('client_order_id', '') for o in orders] + list(self.data['orders'])
        suffixes = [int(m[2]) for c in clients if (m := TAG.fullmatch(c))]
        self.data['last_n'] = max([self.data['last_n'], len(orders), int(accepted)] + suffixes)

    def reserve(self, body: dict, purpose: str, now: float) -> dict:
        if purpose == 'entry' and self.data['pending']:
            raise Deferred('an earlier submission is unresolved')
        if any(self.data['orders'][c]['purpose'] == purpose and
               self.data['orders'][c]['body']['symbol'] == body['symbol'] for c in self.data['pending']):
            raise Deferred('same-symbol submission remains unresolved')
        self.data['last_n'] += 1
        body = dict(body, client_order_id=self.prefix + str(self.data['last_n']))
        entry = {'body': body, 'purpose': purpose, 'created': now, 'utc_day':
                 dt.datetime.fromtimestamp(now, dt.timezone.utc).date().isoformat(),
                 'uncertain': False, 'attempted': False, 'order_id': None,
                 'status': 'reserved', 'seen_qty': '0'}
        self.data['orders'][body['client_order_id']] = entry
        self.data['pending'].append(body['client_order_id'])
        self.save()
        return entry

    def not_sent(self, entry: dict, reason: str):
        if entry.get('attempted') or entry.get('uncertain'):
            return
        entry.update(status='not_sent', uncertain=False, reason=reason)
        client = entry['body']['client_order_id']
        if client in self.data['pending']:
            self.data['pending'].remove(client)
        self.save()


def floor_step(value: Decimal, step: Decimal) -> Decimal:
    if value < 0 or step <= 0:
        raise SafetyError('invalid quantity/step')
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def rounded_price(value: Decimal, tick: Decimal, up: bool) -> Decimal:
    if value <= 0 or tick <= 0:
        raise SafetyError('invalid price/tick')
    quantum = Decimal(10) ** (value.adjusted() - 4) if value < 10000 else ONE
    unit = Decimal(10) ** min(tick.as_tuple().exponent, quantum.as_tuple().exponent)
    step = dec(math.lcm(int(tick / unit), int(quantum / unit))) * unit
    result = (value / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * step
    if not valid_price(result, tick):
        return rounded_price(result, tick, up)
    return result


def valid_price(value: Decimal, tick: Decimal) -> bool:
    return value > 0 and tick > 0 and value % tick == 0 and (
        value == value.to_integral_value() or len(value.normalize().as_tuple().digits) <= 5)


def validate_instrument(meta: dict, symbol: str):
    if symbol not in SYMBOLS or (meta.get('symbol'), meta.get('asset_class'),
            meta.get('instrument_type'), meta.get('quote_currency'),
            str(meta.get('venue', '')).upper()) != (symbol, 'crypto', 'perp', 'USD', 'HYPERLIQUID'):
        raise SafetyError(f'unapproved USD crypto perpetual: {symbol}')
    if any(dec(meta[k]) <= 0 for k in ('multiplier', 'min_qty', 'qty_increment', 'price_increment')):
        raise SafetyError('invalid venue increments/multiplier')


def binding_order(order: dict) -> bool:
    return (order.get('client_order_id') == BIND_ID and order.get('symbol') == 'BTC-USD' and
            order.get('side') == 'buy' and order.get('type') == 'limit' and
            dec(order.get('qty', '0')) == dec('.0001') and
            dec(order.get('limit_price', '0')) == ONE and dec(order.get('filled_qty', '0')) == ZERO)


def stop_covers(order: dict, pos: dict, meta: dict, managed: Callable[[str], bool],
                desired: Decimal | None = None) -> bool:
    """The single definition of server protection, shared by every execution path."""
    try:
        symbol, qty = pos['symbol'], dec(pos['qty'])
        validate_instrument(meta, symbol)
        trigger = dec(order.get('stop_price', '0'))
        residual = dec(order.get('qty', '0')) - dec(order.get('filled_qty', '0'))
        direction = 1 if qty > 0 else -1
        mark = dec(pos.get('mark_price', pos['avg_cost']))
        return bool(qty and pos.get('asset_class') == 'crypto' and
            pos.get('instrument_type', 'perp') == 'perp' and
            order.get('agent_id') == AGENT_ID and order.get('symbol') == symbol and
            order.get('asset_class') == 'crypto' and order.get('type') == 'stop' and
            order.get('side') == ('sell' if qty > 0 else 'buy') and
            order.get('position_effect') == 'close' and order.get('time_in_force') == 'gtc' and
            order.get('status') in OPEN and not order.get('cancel_requested', False) and
            managed(order.get('client_order_id', '')) and residual >= abs(qty) and
            valid_price(trigger, dec(meta['price_increment'])) and
            dec(direction) * (mark - trigger) > 0 and
            (desired is None or dec(direction) * (trigger - desired) >= 0))
    except (ValueError, KeyError, TypeError, ArithmeticError, SafetyError):
        return False


def fill_ledger(fills: list[dict]) -> tuple[dict[str, dict], int]:
    """Replay immutable signed fills; count a round trip only at actual flat."""
    ledger, completed = {}, 0
    for f in sorted(fills, key=lambda x: (int(x['seq']), x['id'])):
        symbol = f['symbol']
        if symbol not in SYMBOLS or f.get('asset_class') != 'crypto' or f.get('liquidation'):
            raise SafetyError('out-of-class or liquidation fill detected')
        amount, price = dec(f['qty']), dec(f['price'])
        if amount <= 0 or price <= 0 or f['side'] not in ('buy', 'sell'):
            raise SafetyError('invalid fill record')
        record = ledger.setdefault(symbol, {'qty': '0', 'entry': '0', 'opened': None})
        before = dec(record['qty'])
        delta = amount if f['side'] == 'buy' else -amount
        after = before + delta
        if before == 0:
            record.update(entry=ds(price), opened=stamp(f['filled_at']))
        elif before * delta > 0:
            record['entry'] = ds((abs(before) * dec(record['entry']) + amount * price) / abs(after))
        if before and (after == 0 or before * after < 0):
            if RACE_START <= stamp(f['filled_at']) <= RACE_END:
                completed += 1
            record.update(opened=None if after == 0 else stamp(f['filled_at']),
                          entry='0' if after == 0 else ds(price))
        record['qty'] = ds(after)
    return ledger, completed


def apply_anchor(data: dict, day: str, equity: Decimal, source: str) -> bool:
    if equity <= 0:
        raise SafetyError('nonpositive daily opening equity')
    daily = data['daily'].setdefault(day, {})
    revised = dec(daily.get('open_equity', '0')) != equity
    if revised or 'anchor_version' not in daily:
        daily.update(open_equity=ds(equity), anchor_version=int(daily.get('anchor_version', 0)) + 1,
                     tier=0, source=source)
        for key in ('peak_net', 'floor_equity', 'halt', 'protect', 'peak_equity'):
            daily.pop(key, None)
    return revised


def update_day(data: dict, net: Decimal, day: str) -> dict:
    daily = data['daily'].get(day, {})
    if dec(daily.get('open_equity', '0')) <= 0:
        return {'return': None, 'tier': 0, 'scale': ONE, 'floor': None,
                'halt': 'waiting for authoritative UTC opening equity'}
    anchor = dec(daily['open_equity'])
    peak = max(net, dec(daily.get('peak_net', net)))
    daily['peak_net'] = ds(peak)
    change, peak_return = net / anchor - ONE, peak / anchor - ONE
    tier = max(int(daily.get('tier', 0)), sum(peak_return >= dec(x) for x in ('.0025', '.0075', '.015')))
    daily['tier'] = tier
    scale, floor = (ONE, None)
    if tier:
        scale = (dec('.65'), dec('.45'), dec('.30'))[tier - 1]
        base = (dec('.0005'), dec('.0035'), dec('.0100'))[tier - 1]
        giveback = (dec('.0015'), dec('.0030'), dec('.0035'))[tier - 1]
        floor = max(dec(daily.get('floor_equity', '0')), anchor * (ONE + base), peak - anchor * giveback)
        daily['floor_equity'] = ds(floor)
    halt = 'daily net loss reached 0.75%' if change <= dec('-.0075') else ''
    if floor is not None and net <= floor:
        halt = 'daily net profit floor reached; flatten and protect this UTC split'
    if halt:
        daily['halt'] = halt
    halt = daily.get('halt', '')  # valid only for this version of the day's anchor
    return {'return': change, 'tier': tier, 'scale': scale, 'floor': floor, 'halt': halt}


def utc_day(now: float) -> str:
    return dt.datetime.fromtimestamp(now, dt.timezone.utc).date().isoformat()


def seconds_to_midnight(now: float) -> float:
    return 86400 - now % 86400


def opening_time_guard(planned_day: str, now: float):
    if utc_day(now) != planned_day:
        raise Deferred('UTC date changed after the entry was planned')
    if not RACE_START <= now < RACE_END - 600 or seconds_to_midnight(now) <= 600:
        raise Deferred('opening orders disabled within ten minutes of UTC/race cutoff')


@dataclass(frozen=True)
class Market:
    symbol: str
    bid: Decimal
    ask: Decimal
    atr: Decimal
    raw_trend_direction: int
    entry_direction: int
    entry_allowed: bool
    score: float
    funding: Decimal
    imbalance: float
    spread: Decimal
    edge: Decimal
    volatility: Decimal
    samples: int
    cost: Decimal
    depth_qty: Decimal
    observed: float
    book_time: float
    reason: str

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


def sign(value) -> int:
    return 1 if value > 0 else -1 if value < 0 else 0


def trend_series(rows: list[dict]) -> list[tuple[Decimal, Decimal, Decimal]]:
    result, ranges = [], []
    fast = slow = previous = dec(rows[0]['c'])
    for row in rows:
        price = dec(row['c'])
        ranges.append(max(dec(row['h']) - dec(row['l']), abs(dec(row['h']) - previous),
                          abs(dec(row['l']) - previous)))
        fast += dec('.2') * (price - fast)
        slow += dec(2) / 27 * (price - slow)
        atr = sum(ranges[-14:], ZERO) / dec(min(len(ranges), 14))
        result.append(((fast - slow) / atr if atr else ZERO, atr, fast))
        previous = price
    return result


def calibrated_edge(candles: dict, direction: int, cost: Decimal) -> tuple[Decimal, Decimal, int]:
    """Fixed-rule, nonoverlapping walk-forward outcomes; no fitted thresholds.

    Indicators use only bars closed by the historical entry. Same-bar stop and
    target ambiguity is resolved at the adverse price. Book filters earn no
    unmeasured alpha credit. This is an estimate, not proof of future expectancy.
    """
    rows = candles['5m']
    series = {k: trend_series(v) for k, v in candles.items()}
    closes_at = {k: [int(x['t']) + MarketData.INTERVALS[k] * 1000 for x in v]
                 for k, v in candles.items()}
    outcomes, i = [], 100
    while i + 12 < len(rows):
        at = closes_at['5m'][i]
        indices = {k: bisect.bisect_right(ts, at) - 1 for k, ts in closes_at.items()}
        if min(indices.values()) < 30:
            i += 1
            continue
        trends = [series[k][indices[k]][0] for k in ('5m', '15m', '1h')]
        if not direction or any(sign(x) != direction or abs(x) < dec('.10') for x in trends):
            i += 1
            continue
        entry, atr = dec(rows[i]['c']), series['5m'][i][1]
        distance = max(atr * dec('1.5'), entry * dec('.0025'))
        stop, target = entry - direction * distance, entry + direction * distance * dec('1.8')
        exit_price = dec(rows[i + 12]['c'])
        for row in rows[i + 1:i + 13]:
            adverse = dec(row['l'] if direction > 0 else row['h'])
            favorable = dec(row['h'] if direction > 0 else row['l'])
            if direction * (adverse - stop) <= 0:
                # Include a gap beyond the planned stop.
                opening = dec(row['o'])
                exit_price = min(stop, opening) if direction > 0 else max(stop, opening)
                break
            if direction * (favorable - target) >= 0:
                exit_price = target
                break
        outcomes.append(float(dec(direction) * (exit_price / entry - ONE)))
        i += 12
    if len(outcomes) < 8:
        return -cost, ZERO, len(outcomes)
    mean, deviation = statistics.mean(outcomes), statistics.stdev(outcomes)
    lower = dec(mean - .75 * deviation / math.sqrt(len(outcomes))) - cost
    return lower, dec(deviation), len(outcomes)


class MarketData:
    INTERVALS = {'5m': 300, '15m': 900, '1h': 3600}
    COUNTS = {'5m': 1440, '15m': 600, '1h': 180}

    def __init__(self, http=None):
        self.http, self.cache = http or Http(), {}

    def info(self, body, deadline):
        return self.http.request('POST', INFO, body, deadline=deadline)

    def candles(self, coin, interval, now, deadline):
        key, duration = (coin, interval), self.INTERVALS[interval]
        boundary = int(now // duration)
        if key not in self.cache or self.cache[key][0] != boundary:
            rows = self.info({'type': 'candleSnapshot', 'req': {'coin': coin, 'interval': interval,
                 'startTime': int((now - self.COUNTS[interval] * duration) * 1000),
                 'endTime': int(now * 1000)}}, deadline)
            rows = sorted({int(r['t']): r for r in rows if int(r['t']) + duration * 1000 <= now * 1000}.values(),
                          key=lambda r: int(r['t']))
            if len(rows) < 65:
                raise SafetyError('insufficient closed history')
            for i, row in enumerate(rows):
                o, h, l, c, v = (dec(row[k]) for k in ('o', 'h', 'l', 'c', 'v'))
                if min(o, h, l, c) <= 0 or v < 0 or h < max(o, c, l) or l > min(o, c, h):
                    raise SafetyError('malformed historical candle')
                if i and int(row['t']) - int(rows[i - 1]['t']) != duration * 1000:
                    raise SafetyError('gapped historical candles')
            self.cache[key] = (boundary, rows)
        rows = self.cache[key][1]
        if now - (int(rows[-1]['t']) / 1000 + duration) > duration * 1.5:
            raise SafetyError('stale historical candles')
        return rows

    def snapshot(self, coin: str, deadline: float) -> Market:
        now = time.time()
        candles = {k: self.candles(coin, k, now, deadline) for k in self.INTERVALS}
        if 'contexts' not in self.cache or now - self.cache['contexts'][0] > 25:
            raw = self.info({'type': 'metaAndAssetCtxs'}, deadline)
            self.cache['contexts'] = (time.time(), {x['name']: raw[1][i] for i, x in enumerate(raw[0]['universe'])})
        ctx = self.cache['contexts'][1][coin]
        book = self.info({'type': 'l2Book', 'coin': coin}, deadline)
        observed, book_time = time.time(), int(book['time']) / 1000
        if not -5 <= observed - book_time <= 10:
            raise SafetyError('stale book')
        bids, asks = book['levels']
        bid, ask = dec(bids[0]['px']), dec(asks[0]['px'])
        mid, spread = (bid + ask) / 2, (ask - bid) / ((bid + ask) / 2)
        if bid <= 0 or ask <= bid or abs(dec(ctx['markPx']) / mid - ONE) > dec('.004'):
            raise SafetyError('inconsistent mark/book')
        bid_depth = sum((dec(x['sz']) for x in bids if dec(x['px']) >= mid * dec('.999')), ZERO)
        ask_depth = sum((dec(x['sz']) for x in asks if dec(x['px']) <= mid * dec('1.001')), ZERO)
        if min(bid_depth, ask_depth) <= 0:
            raise SafetyError('no executable depth')
        imbalance = float((bid_depth - ask_depth) / (bid_depth + ask_depth))
        m5, atr, fast = trend_series(candles['5m'])[-1]
        m15 = trend_series(candles['15m'])[-1][0]
        m60 = trend_series(candles['1h'])[-1][0]
        raw_direction = sign(m15 * dec('.6') + m60 * dec('.4'))
        direction = sign(m15) if sign(m5) == sign(m15) == sign(m60) else 0
        funding = dec(ctx['funding'])
        # Charge two funding boundaries for a possible 60m hold plus delayed exit.
        cost = 2 * TAKER_FEE + spread + 2 * SLIPPAGE + max(ZERO, dec(direction) * funding * 2)
        edge_key = (coin, 'edge', int(now // 300), direction, ds(cost.quantize(dec('.00001'))))
        if edge_key not in self.cache:
            self.cache[edge_key] = calibrated_edge(candles, direction, cost)
        edge, deviation, samples = self.cache[edge_key]
        score = float(edge - dec(5) * dec('.23') * deviation ** 2)
        allowed, reason = True, 'positive estimated net expectancy; aligned momentum'
        if not direction or min(abs(m5), abs(m15), abs(m60)) < dec('.10'):
            allowed, reason = False, 'timeframes disagree or trend is weak'
        elif spread > dec('.0006') or not dec('.0006') <= atr / mid <= dec('.012'):
            allowed, reason = False, 'spread or ATR exceeds execution bounds'
        elif samples < 8 or edge <= dec('.00010'):
            allowed, reason = False, 'walk-forward net edge lacks sufficient observations/margin'
        elif direction * imbalance < -.60 or abs(mid - fast) > 3 * atr:
            allowed, reason = False, 'book opposes entry or price is extended'
        return Market(f'{coin}-PERP.HYPERLIQUID', bid, ask, atr, raw_direction, direction, allowed,
                      score, funding, imbalance, spread, edge, deviation, samples, cost,
                      min(bid_depth, ask_depth), observed, book_time, reason)


def entry_qty(meta, equity, gross, price, distance, depth, fraction, scale=ONE, risk_budget=None):
    multiplier, step = dec(meta['multiplier']), dec(meta['qty_increment'])
    fraction = min(dec('.23'), max(dec('.18'), fraction)) * scale
    risk_budget = min(equity * MAX_TRADE_RISK * scale,
                      equity * MAX_TRADE_RISK if risk_budget is None else max(ZERO, risk_budget))
    # Stop distance plus both fees, spread/slippage/gap reserve in the loss budget.
    unit_loss = (distance + price * (2 * TAKER_FEE + 2 * SLIPPAGE + dec('.001'))) * multiplier
    qty = min(equity * fraction / (price * multiplier), risk_budget / unit_loss,
              max(ZERO, equity * LEVERAGE_CAP - gross) / (price * multiplier),
              depth * dec('.05'), equity * ORDER_CAP / (price * multiplier))
    return floor_step(max(ZERO, qty), step)


class Runner:
    def __init__(self, api: Predicted, state: State, feed: MarketData):
        self.api, self.state, self.feed = api, state, feed
        self.s = state.data
        self.orders, self.positions, self.account = [], [], {}
        self.metas, self.markets, self.ledger, self.gates = {}, {}, {}, {}
        self.last_meta, self.last_window, self.last_status = 0.0, 0.0, 0.0
        self.orders_at, self.positions_at, self.snapshot_at = 0.0, 0.0, 0.0
        self.coherent, self.acted, self.stopping = False, False, False
        self.risk_errors = []
        self.day = {'return': None, 'tier': 0, 'scale': ONE, 'floor': None, 'halt': 'anchor unavailable'}
        self.net_equity = ZERO

    def instruments(self, deadline: float, symbols=SYMBOLS):
        for symbol in symbols:
            try:
                meta = self.api.get('/v1/instruments/' + urllib.parse.quote(symbol, safe=''), deadline=deadline)
                validate_instrument(meta, symbol)
                self.metas[symbol] = meta
            except (ApiError, Deferred, SafetyError, ValueError, KeyError) as exc:
                log('INSTRUMENT_UNAVAILABLE', symbol=symbol, reason=str(exc))
        if all(s in self.metas for s in SYMBOLS):
            self.last_meta = time.time()

    def observe(self, order: dict):
        client = order.get('client_order_id', '')
        if not self.state.managed(client):
            return
        symbol = order['symbol']
        if symbol not in SYMBOLS or order.get('asset_class') != 'crypto' or order.get('agent_id') != AGENT_ID:
            raise SafetyError('managed order identity/class mismatch')
        entry = self.s['orders'].get(client)
        if entry is None:
            entry = {'body': {k: order[k] for k in ORDER_FIELDS if k in order},
                     'purpose': 'stop' if order['type'] == 'stop' else
                     'exit' if order.get('position_effect') == 'close' else 'entry',
                     'created': stamp(order['accepted_at']), 'seen_qty': '0'}
            self.s['orders'][client] = entry
        for key, value in entry['body'].items():
            if key in order:
                same = dec(value) == dec(order[key]) if key in ('qty', 'stop_price', 'limit_price') else value == order[key]
                if not same:
                    raise SafetyError(f'journal/server conflict in {key}')
        filled, previous = dec(order['filled_qty']), dec(entry.get('seen_qty', '0'))
        if filled < previous:
            raise SafetyError('server cumulative fill quantity went backwards')
        if filled > previous or order['status'] != entry.get('status'):
            log('ORDER_FILL', symbol=symbol, client_order_id=client, order_id=order['id'],
                status=order['status'], delta_qty=filled - previous, filled_qty=filled,
                avg_price=order.get('avg_fill_price'), fees=order.get('fees'))
            self.acted = True
        entry.update(order_id=order['id'], status=order['status'], seen_qty=ds(filled),
                     uncertain=False, attempted=True, updated=time.time())
        if client in self.s['pending']:
            self.s['pending'].remove(client)

    def snapshot(self, deadline: float):
        """Risk data only. A failed endpoint cannot skip other position protection.

        Bracket the full orders/fills/positions read with account sequence reads.
        Destructive stop cleanup and entries require a stable sequence AND exact
        signed-fill/position agreement; apparent flat alone is never sufficient.
        """
        self.coherent = False
        errors, before, fills_ok, positions_ok, orders_ok = [], None, False, False, False
        jobs = ('before', 'orders', 'fills', 'positions', 'account')
        for job in jobs:
            try:
                remaining(deadline)
                if job == 'before':
                    before = self.api.get('/v1/account', deadline=deadline)
                elif job == 'orders':
                    orders = self.api.orders(deadline)
                    for order in orders:
                        self.observe(order)
                    self.orders, self.orders_at, orders_ok = orders, time.time(), True
                    self.state.sync_counter(orders, self.gates.get('orders_accepted', 0))
                elif job == 'fills':
                    rows = self.api.fills(deadline)
                    for f in rows:
                        old = self.s['fills'].get(f['id'])
                        if old and any(old.get(k) != f.get(k) for k in
                            ('symbol', 'side', 'qty', 'price', 'seq', 'filled_at', 'order_id')):
                            raise SafetyError('immutable fill changed')
                        if not old:
                            log('FILL_RECONCILED', fill_id=f['id'], symbol=f['symbol'], side=f['side'],
                                qty=f['qty'], price=f['price'], fees=f['fees'], filled_at=f['filled_at'])
                        self.s['fills'][f['id']] = f
                    self.ledger, completed = fill_ledger(list(self.s['fills'].values()))
                    if completed > self.s['round_trips']:
                        log('ROUND_TRIP', completed=completed, fill_count=len(self.s['fills']))
                        self.acted = True
                    self.s['round_trips'], fills_ok = completed, True
                elif job == 'positions':
                    response = self.api.get('/v1/positions', deadline=deadline)
                    if not -5 <= time.time() - stamp(response['as_of']) <= 20:
                        raise SafetyError('stale positions response')
                    self.positions = [p for p in response['items'] if dec(p['qty'])]
                    self.positions_at, positions_ok = time.time(), True
                else:
                    account = self.api.get('/v1/account', deadline=deadline)
                    if account.get('agent_id') != AGENT_ID or account.get('currency') != 'USD':
                        raise SafetyError('account identity mismatch')
                    if not -5 <= time.time() - stamp(account['as_of']) <= 20:
                        raise SafetyError('stale account response')
                    self.account = account
            except (ApiError, Deferred, SafetyError, ValueError, KeyError, TypeError) as exc:
                errors.append(f'{job}: {exc}')
                if isinstance(exc, SafetyError) and ('identity' in str(exc) or 'immutable' in str(exc)):
                    self.s['halt'] = str(exc)
                log('SNAPSHOT_PARTIAL', endpoint=job, reason=str(exc))
        live = {p['symbol']: dec(p['qty']) for p in self.positions}
        ledger = {s: dec(r['qty']) for s, r in self.ledger.items() if dec(r['qty'])}
        self.coherent = bool(not errors and fills_ok and positions_ok and orders_ok and before and
                             before['seq'] == self.account['seq'] and live == ledger)
        self.snapshot_at = time.time()
        if not self.coherent:
            log('SNAPSHOT_UNCERTAIN', errors=errors, fills_match_positions=live == ledger,
                action='protect observed holdings; block entries and stop cleanup')
        for order in self.orders:
            if order['status'] in OPEN and not binding_order(order) and not self.state.managed(order.get('client_order_id', '')):
                self.s['halt'] = 'unmanaged open order; manual reconciliation required'
        self.state.save()

    def possible_openings(self, symbol: str | None = None) -> bool:
        active = any(o['status'] in OPEN and o.get('position_effect') != 'close' and
                     not binding_order(o) and (symbol is None or o['symbol'] == symbol) for o in self.orders)
        pending = any(self.s['orders'][c]['purpose'] == 'entry' and
                      (symbol is None or self.s['orders'][c]['body']['symbol'] == symbol) for c in self.s['pending'])
        return active or pending

    def covers(self, pos: dict, desired: Decimal | None = None, exclude: str | None = None) -> list[dict]:
        if time.time() - self.orders_at > 15 or time.time() - self.positions_at > 15:
            return []
        return [o for o in self.orders if o['id'] != exclude and
                stop_covers(o, pos, self.metas.get(pos['symbol'], {}), self.state.managed, desired)]

    def reconcile_positions(self):
        live_symbols = {p['symbol'] for p in self.positions}
        for symbol, prior in list(self.s['positions'].items()):
            if (symbol not in live_symbols and self.coherent and not self.possible_openings(symbol) and
                    dec(self.ledger.get(symbol, {}).get('qty', '0')) == 0):
                self.s['positions'].pop(symbol)
                self.s['plans'].pop(symbol, None)
                self.s['cooldown'][symbol] = time.time() + 180
        for pos in self.positions:
            symbol = pos['symbol']
            try:
                meta = self.metas[symbol]
                validate_instrument(meta, symbol)
                if pos.get('asset_class') != 'crypto' or pos.get('instrument_type', 'perp') != 'perp':
                    raise SafetyError('nonperpetual holding')
                qty, avg = dec(pos['qty']), dec(pos['avg_cost'])
                direction = sign(qty)
                prior = self.s['positions'].get(symbol)
                episode = self.ledger.get(symbol, {})
                # No fallback to observation time: unknown exposure age is conservative.
                candidates = [x for x in (episode.get('opened'),
                    stamp(pos['opened_at']) if pos.get('opened_at') else None,
                    prior.get('opened') if prior else None) if x is not None]
                opened = min(candidates) if candidates else RACE_START
                if prior and prior['direction'] != direction:
                    self.s['halt'] = 'unexpected exposure reversal; flatten safely'
                    prior = None
                if prior is None:
                    plan = self.s['plans'].get(symbol, {})
                    risk = dec(plan.get('risk', ds(avg * dec('.005'))))
                    prior = {'direction': direction, 'entry': ds(avg), 'qty': ds(qty),
                        'risk': ds(risk), 'atr': plan.get('atr', ds(risk / dec('1.5'))),
                        'best': ds(avg), 'stop': ds(avg - direction * risk),
                        'opened': opened, 'last_stop_update': 0, 'exit_reason': ''}
                    self.s['positions'][symbol] = prior
                    log('POSITION_ADOPTED', symbol=symbol, qty=qty, avg_cost=avg, opened=opened)
                # Authoritative average cost changes on partial fills; never reset stop/best.
                prior.update(qty=ds(qty), entry=ds(avg), opened=opened)
                stops = self.covers(pos)
                if stops:
                    tight = max(stops, key=lambda o: direction * dec(o['stop_price']))
                    prior['stop'] = ds(max(dec(prior['stop']), dec(tight['stop_price'])) if qty > 0
                                       else min(dec(prior['stop']), dec(tight['stop_price'])))
                if not stops:
                    prior['unprotected_since'] = min(opened, prior.get('unprotected_since', opened))
                else:
                    prior.pop('unprotected_since', None)
            except (SafetyError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
                self.risk_errors.append(symbol)
                log('POSITION_RECONCILE_ERROR', symbol=symbol, reason=str(exc))
        self.state.save()

    def window(self, deadline: float):
        data = self.api.window(deadline)
        if data.get('agent', {}).get('id') != AGENT_ID or data.get('asset_class') != 'crypto' or data.get('instrument_type') != 'perp':
            raise SafetyError('window identity/filter mismatch')
        self.gates = data['gates']
        for split in data['splits']:
            if apply_anchor(self.s, split['day'], dec(split['open_equity']), data['as_of']):
                log('DAILY_ANCHOR_REVISION', day=split['day'],
                    version=self.s['daily'][split['day']]['anchor_version'], open_equity=split['open_equity'])
        accepted, tagged = int(self.gates['orders_accepted']), int(self.gates['tagged_orders'])
        current_tagged = sum(self.state.managed(o.get('client_order_id', '')) and
                             o.get('client_order_id', '').startswith(self.state.prefix) and
                             RACE_START <= stamp(o['accepted_at']) <= RACE_END
                             for o in self.orders if not binding_order(o))
        log('GATES', route=f'/v1/agents/{HANDLE}/window?class=crypto&instrument_type=perp',
            **self.gates, tag_gate=None if accepted == 0 else tagged * 5 >= accepted * 4,
            tagged_share=None if accepted == 0 else tagged / accepted,
            fill_gate=int(self.gates['window_fills']) >= 10, round_trips=self.s['round_trips'],
            current_commit8=self.state.commit8, current_prefix_tagged=current_tagged,
            current_prefix_gate=None if accepted == 0 else current_tagged * 5 >= accepted * 4,
            additional_current_prefix_accepts_needed=max(0, 4 * accepted - 5 * current_tagged),
            note='final scoring may require the newly submitted prefix across historical orders')
        if any(int(self.gates[k]) for k in ('pre_window_fills', 'out_of_class_fills', 'liquidations')):
            self.s['halt'] = 'zero-tolerance race gate is nonzero'
        self.last_window = min(time.time(), stamp(data['as_of']))
        self.state.sync_counter(self.orders, accepted)
        self.state.save()

    def fee_rate(self, symbol: str) -> Decimal:
        rates = [TAKER_FEE]
        mult = dec(self.metas.get(symbol, {}).get('multiplier', '1'))
        for f in self.s['fills'].values():
            if f['symbol'] == symbol and f.get('liquidity') == 'taker':
                rates.append(max(ZERO, dec(f['fees'])) / (dec(f['qty']) * dec(f['price']) * mult))
        return max(rates)

    def exit_costs(self) -> Decimal:
        total = ZERO
        for pos in self.positions:
            meta = self.metas.get(pos['symbol'], {})
            price = dec(pos.get('mark_price', pos['avg_cost']))
            market = self.markets.get(pos['symbol'])
            spread = market.spread / 2 if market and time.time() - market.observed <= 30 else dec('.0003')
            carry = max(ZERO, sign(dec(pos['qty'])) * market.funding) if market else dec('.0001')
            # Position marks already use the closing touch; extra spread is a buffer.
            total += abs(dec(pos['qty'])) * price * dec(meta.get('multiplier', '1')) * (
                self.fee_rate(pos['symbol']) + SLIPPAGE + spread + carry)
        return total

    def daily(self):
        if not self.account:
            return
        equity = dec(self.account['equity'])
        self.net_equity = equity - self.exit_costs()
        self.day = update_day(self.s, self.net_equity, utc_day(time.time()))
        peak = max(equity, dec(self.s['peak_equity']))
        self.s['peak_equity'] = ds(peak)
        if equity <= 0 or equity <= peak * dec('.98'):
            self.s['halt'] = '2% equity drawdown circuit breaker'
        self.state.save()

    def gross(self) -> Decimal:
        result, seen = ZERO, set()
        for pos in self.positions:
            meta = self.metas[pos['symbol']]
            validate_instrument(meta, pos['symbol'])
            market = self.markets.get(pos['symbol'])
            price = max(dec(pos.get('mark_price', pos['avg_cost'])), dec(pos['avg_cost']), market.ask if market else ZERO)
            result += abs(dec(pos['qty'])) * price * dec(meta['multiplier'])
        for order in self.orders:
            seen.add(order.get('client_order_id'))
            if order['status'] not in OPEN or order.get('position_effect') == 'close' or binding_order(order):
                continue
            result += self.open_notional(order, max(ZERO, dec(order['qty']) - dec(order['filled_qty'])))
        for client in self.s['pending']:
            entry = self.s['orders'][client]
            if entry['purpose'] == 'entry' and client not in seen:
                result += self.open_notional(entry['body'], dec(entry['body']['qty']))
        return result

    def open_notional(self, order, qty):
        symbol = order['symbol']
        validate_instrument(self.metas.get(symbol, {}), symbol)
        market = self.markets.get(symbol)
        price = max(dec(order.get('limit_price', '0')), market.ask if market else ZERO)
        if price <= 0:
            raise SafetyError('cannot value outstanding opening order')
        return qty * price * dec(self.metas[symbol]['multiplier'])

    def open_stop_risk(self):
        risk = ZERO
        for pos in self.positions:
            stops = self.covers(pos)
            if not stops:
                return dec(self.account['equity'])  # no new exposure without full protection
            direction, qty = sign(dec(pos['qty'])), abs(dec(pos['qty']))
            tight = max(stops, key=lambda o: direction * dec(o['stop_price']))
            distance = max(ZERO, direction * (dec(pos.get('mark_price', pos['avg_cost'])) - dec(tight['stop_price'])))
            risk += qty * distance * dec(self.metas[pos['symbol']]['multiplier'])
        return risk

    def rate_ready(self, purpose: str):
        now = time.time()
        self.s['send_times'] = [t for t in self.s['send_times'] if now - t < 61]
        if now < self.s['blocked_until']:
            raise Deferred('server Retry-After is active')
        used = len(self.s['send_times'])
        if used >= 3 or purpose == 'entry' and used > 0:
            raise Deferred('three POSTs/minute budget; reserve capacity for protection')
        if purpose == 'trail' and used > 0:
            raise Deferred('optional trailing update waits for a fresh execution budget')

    def guard(self, entry: dict):
        body, purpose = entry['body'], entry['purpose']
        now, symbol = time.time(), body['symbol']
        meta = self.metas.get(symbol, {})
        validate_instrument(meta, symbol)
        if set(body) - set(ORDER_FIELDS) or body.get('asset_class') != 'crypto' or body.get('time_in_force') != 'gtc':
            raise SafetyError('unapproved order fields/class/TIF')
        if not TAG.fullmatch(body.get('client_order_id', '')) or not body['client_order_id'].startswith(self.state.prefix):
            raise SafetyError('order must carry the exact submitted commit prefix')
        if body.get('side') not in ('buy', 'sell') or body.get('type') not in ('limit', 'market', 'stop'):
            raise SafetyError('invalid order side/type')
        if not self.account or self.account.get('agent_id') != AGENT_ID or self.account.get('currency') != 'USD':
            raise SafetyError('execution account identity mismatch')
        if not -5 <= now - stamp(self.account['as_of']) <= 20 or now - self.positions_at > 15:
            raise Deferred('stale execution risk snapshot')
        equity, qty = dec(self.account['equity']), dec(body['qty'])
        if equity <= 0 or not isinstance(body['qty'], str) or qty <= 0:
            raise SafetyError('invalid equity/quantity')
        held = next((dec(p['qty']) for p in self.positions if p['symbol'] == symbol), ZERO)
        market = self.markets.get(symbol)
        pos = next((p for p in self.positions if p['symbol'] == symbol), None)
        price = max(dec(body.get('limit_price', '0')), market.ask if market else ZERO,
                    dec(pos.get('mark_price', pos['avg_cost'])) if pos else ZERO) * dec('1.005')
        if price <= 0 or qty * price * dec(meta['multiplier']) > equity * dec('.25'):
            raise SafetyError('single-order notional exceeds 25% equity cap')
        closing = body.get('position_effect') == 'close'
        if qty % dec(meta['qty_increment']) and not (closing and qty == abs(held)):
            raise SafetyError('quantity is off the venue step')
        if qty < dec(meta['min_qty']) and not (closing and qty == abs(held)):
            raise SafetyError('quantity is below venue minimum')
        for key in ('limit_price', 'stop_price'):
            if key in body and (not isinstance(body[key], str) or not valid_price(dec(body[key]), dec(meta['price_increment']))):
                raise SafetyError('invalid tick/significant-figure precision')
        if body['type'] == 'stop' and 'stop_price' not in body or body['type'] == 'limit' and 'limit_price' not in body:
            raise SafetyError('missing trigger/limit')
        if closing:
            if not held or (body['side'] == 'sell') != (held > 0) or qty > abs(held):
                raise Deferred('position changed; closing order is stale')
            if body['type'] == 'stop':
                mark = dec(pos.get('mark_price', pos['avg_cost']))
                if sign(held) * (mark - dec(body['stop_price'])) <= 0:
                    raise Deferred('protective trigger is already crossed')
                record = self.s['positions'].get(symbol)
                if record and sign(held) * (dec(body['stop_price']) - dec(record['stop'])) < 0:
                    raise SafetyError('new stop would loosen intended protection')
        else:
            opening_time_guard(entry['utc_day'], now)
            if self.stopping or purpose != 'entry' or body.get('position_effect') != 'open' or body['type'] != 'limit':
                raise Deferred('opening execution is disabled')
            if not self.coherent or held or any(o['symbol'] == symbol and o['status'] in OPEN for o in self.orders):
                raise Deferred('entry needs a coherent flat symbol with no working orders')
            if any(c != body['client_order_id'] for c in self.s['pending']):
                raise Deferred('another submission is unresolved')
            self.daily()
            if self.s['halt'] or self.day['halt'] or self.risk_errors or time.time() - self.last_window > 240:
                raise Deferred('account/daily/race risk gate blocks entry')
            if any(not self.covers(p) for p in self.positions):
                raise Deferred('existing exposure lacks full server stop coverage')
            if self.account.get('at_cost') or not meta.get('tradable') or meta.get('close_only') or meta.get('status') != 'active':
                raise Deferred('entry requires live marks and an active instrument')
            if body['side'] == 'sell' and meta.get('shortable') is False:
                raise SafetyError('instrument is not shortable')
            if not market or not market.entry_allowed or not -5 <= now - market.book_time <= 12 or now - market.observed > 12:
                raise Deferred('entry signal/book is stale or disallowed')
            if (body['side'] == 'buy') != (market.entry_direction > 0):
                raise Deferred('entry direction changed')
            if abs(dec(body['limit_price']) / market.mid - ONE) > dec('.0015'):
                raise SafetyError('limit is outside its execution collar')
            # Exclude this unsent reservation from gross, which otherwise counts pending.
            reserved = self.open_notional(body, qty) if body['client_order_id'] in self.s['pending'] else ZERO
            if self.gross() - reserved + qty * price * dec(meta['multiplier']) > equity * LEVERAGE_CAP:
                raise SafetyError('gross exposure would exceed 0.85x equity')
            plan = self.s['plans'].get(symbol, {})
            loss = qty * (dec(plan.get('risk', '0')) + price *
                   (2 * self.fee_rate(symbol) + 2 * SLIPPAGE + dec('.001'))) * dec(meta['multiplier'])
            if dec(plan.get('risk', '0')) <= 0 or loss > equity * MAX_TRADE_RISK * self.day['scale']:
                raise SafetyError('entry exceeds its stop/fee/gap risk budget')
            if self.day['floor'] is not None and loss + self.open_stop_risk() > self.net_equity - self.day['floor']:
                raise Deferred('daily net profit cushion cannot fund this entry risk')
            extra_fees = max(ZERO, 2 * (self.fee_rate(symbol) - TAKER_FEE))
            if market.edge <= extra_fees + dec('.00010'):
                raise Deferred('net estimated expectancy no longer covers observed fees')

    def transmit(self, entry: dict, deadline: float):
        client = entry['body']['client_order_id']
        if client not in self.s['pending'] or entry.get('attempted'):
            raise SafetyError('transmit needs a fresh, never-attempted journal entry')
        crossed = False

        def before_send():
            nonlocal crossed
            remaining(deadline)
            self.rate_ready(entry['purpose'])
            self.guard(entry)
            entry.update(attempted=True, uncertain=True, status='submitting')
            self.s['send_times'].append(time.time())
            self.state.save()
            # This check follows disk IO and runs immediately before every opening POST.
            if entry['purpose'] == 'entry':
                opening_time_guard(entry['utc_day'], time.time())
            crossed = True

        try:
            self.guard(entry)
            response = self.api.mutate('POST', '/v1/orders', entry['body'], deadline=deadline, before_send=before_send)
            order = response['order']
            if order.get('client_order_id') != client:
                raise ApiError(code='bad_order_ack', ambiguous=True)
            self.observe(order)
            self.orders = [o for o in self.orders if o['id'] != order['id']] + [order]
            self.acted = True
            log('SUBMIT_ACK', purpose=entry['purpose'], client_order_id=client, status=order['status'])
            self.state.save()
            return order
        except (SafetyError, Deferred) as exc:
            if not crossed:
                entry.update(attempted=False, uncertain=False)
                self.state.not_sent(entry, str(exc))
            log('LOCAL_ORDER_REJECTION', client_order_id=client, status=entry['status'], reason=str(exc))
            raise
        except (ApiError, KeyError, TypeError, ValueError) as exc:
            ambiguous = not isinstance(exc, ApiError) or exc.ambiguous
            if not crossed:
                entry.update(attempted=False, uncertain=False)
                self.state.not_sent(entry, 'transport rejected before send')
            elif not ambiguous and isinstance(exc, ApiError) and exc.status in (400, 401, 403, 404, 422, 429):
                entry.update(status='refused', uncertain=False)
                if client in self.s['pending']:
                    self.s['pending'].remove(client)
            else:
                entry.update(status='uncertain', uncertain=True)
            if isinstance(exc, ApiError):
                self.s['blocked_until'] = max(self.s['blocked_until'], time.time() + max(exc.retry_after, 2))
                if exc.status in (401, 403, 409):
                    self.s['halt'] = 'authentication/idempotency failure'
            self.state.save()
            log('SUBMISSION_UNRESOLVED' if entry['uncertain'] else 'SUBMISSION_REFUSED',
                client_order_id=client, reason=str(exc), pending=client in self.s['pending'])
            return None

    def submit(self, body: dict, purpose: str, deadline: float):
        self.rate_ready(purpose)
        self.snapshot(deadline)
        self.reconcile_positions()
        self.daily()
        if body.get('position_effect') == 'close':
            pos = next((p for p in self.positions if p['symbol'] == body['symbol']), None)
            if not pos or (body['side'] == 'sell') != (dec(pos['qty']) > 0):
                return None
            qty = min(dec(body['qty']), abs(dec(pos['qty'])))
            # A stop may never silently cover only a capped fraction. Use a close instead.
            if body['type'] == 'stop' and qty != abs(dec(pos['qty'])):
                raise Deferred('exposure grew; recompute full stop coverage')
            body = dict(body, qty=ds(qty))
        entry = self.state.reserve(body, purpose, time.time())
        return self.transmit(entry, deadline)

    def recover_pending(self, deadline: float):
        for client in list(self.s['pending']):
            entry = self.s['orders'][client]
            try:
                found = self.api.get('/v1/orders', deadline=deadline, client_order_id=client, status='all', limit=200)['items']
                if found:
                    self.observe(found[0])
                    self.orders = [o for o in self.orders if o['id'] != found[0]['id']] + [found[0]]
                elif not entry.get('attempted') and not entry.get('uncertain'):
                    self.state.not_sent(entry, 'reserved before crash; no send was attempted')
                else:
                    # An absent lookup cannot prove an in-flight POST will never arrive.
                    # Never replay an old opening into a new UTC split or submitted tag.
                    log('PENDING_LOOKUP_ONLY', client_order_id=client, purpose=entry['purpose'],
                        age_seconds=round(time.time() - entry['created']), action='block fresh entries; continue risk protection')
            except (ApiError, Deferred, SafetyError, KeyError, ValueError) as exc:
                log('PENDING_LOOKUP_FAILED', client_order_id=client, reason=str(exc))
        self.state.save()

    def _cancel_network(self, order: dict, deadline: float, stop_proven=False):
        if not self.state.managed(order.get('client_order_id', '')):
            raise SafetyError('refusing to cancel binding/unmanaged order')
        if order['type'] == 'stop' and not stop_proven:
            raise SafetyError('protective cancellation lacks fresh coverage/flat proof')
        try:
            self.api.mutate('DELETE', '/v1/orders/' + order['id'], deadline=deadline)
        except ApiError as exc:
            if exc.status not in (404, 409):
                raise
        # A cancel acknowledgement is not terminal proof; read the actual order.
        current = self.api.get('/v1/orders/' + order['id'], deadline=deadline)
        self.observe(current)
        self.orders = [o for o in self.orders if o['id'] != current['id']] + [current]
        self.state.save()
        log('CANCEL_STATUS', order_id=order['id'], status=current['status'], filled_qty=current['filled_qty'])
        return current['status'] in FINAL

    def safe_cancel_stop(self, old: dict, deadline: float) -> bool:
        self.snapshot(deadline)
        self.reconcile_positions()
        if not self.coherent:
            return False
        current = next((o for o in self.orders if o['id'] == old['id']), None)
        if not current or current['status'] not in OPEN:
            return bool(current and current['status'] in FINAL)
        pos = next((p for p in self.positions if p['symbol'] == current['symbol']), None)
        if pos is None:
            proven = (not self.possible_openings(current['symbol']) and
                dec(self.ledger.get(current['symbol'], {}).get('qty', '0')) == ZERO)
        else:
            proven = bool(self.covers(pos, desired=dec(current['stop_price']), exclude=current['id']))
            proven = proven and not self.possible_openings(current['symbol'])
        if not proven:
            log('STOP_PRESERVED', order_id=current['id'], reason='no complete active replacement or proven flat')
            return False
        return self._cancel_network(current, deadline, stop_proven=True)

    def cleanup_orders(self, deadline: float):
        for order in list(self.orders):
            if order['status'] not in OPEN or not self.state.managed(order.get('client_order_id', '')):
                continue
            try:
                if order.get('position_effect') != 'close':
                    if self.stopping or time.time() - stamp(order['accepted_at']) >= 8:
                        self._cancel_network(order, deadline)
                elif order['type'] == 'stop':
                    if not any(p['symbol'] == order['symbol'] for p in self.positions):
                        self.safe_cancel_stop(order, deadline)
            except (ApiError, Deferred, SafetyError, KeyError, ValueError) as exc:
                log('CLEANUP_DEFERRED', order_id=order['id'], reason=str(exc))

    def close(self, pos: dict, reason: str, deadline: float):
        symbol, qty = pos['symbol'], abs(dec(pos['qty']))
        if any(o['symbol'] == symbol and o['status'] in OPEN and o.get('position_effect') == 'close' and
               o['type'] != 'stop' for o in self.orders):
            return
        if any(self.s['orders'][c]['body']['symbol'] == symbol and self.s['orders'][c]['purpose'] == 'exit' for c in self.s['pending']):
            return
        meta = self.metas[symbol]
        price = max(dec(pos.get('mark_price', pos['avg_cost'])), dec(pos['avg_cost'])) * dec('1.01')
        cap = floor_step(dec(self.account['equity']) * ORDER_CAP / (price * dec(meta['multiplier'])), dec(meta['qty_increment']))
        qty = min(qty, cap)
        if qty <= 0:
            raise SafetyError('equity cannot fund a capped protective close')
        self.s['positions'][symbol]['exit_reason'] = reason
        self.state.save()
        log('EXIT_PLAN', symbol=symbol, qty=qty, reason=reason)
        self.submit({'symbol': symbol, 'asset_class': 'crypto', 'side': 'sell' if dec(pos['qty']) > 0 else 'buy',
                     'qty': ds(qty), 'type': 'market', 'time_in_force': 'gtc', 'position_effect': 'close'}, 'exit', deadline)

    def forced_exit(self) -> str:
        now = time.time()
        reason = self.s['halt'] or (self.day['halt'] if self.day['return'] is not None else '')
        if self.stopping:
            return 'foreground runner stopping'
        if now >= RACE_END - 300:
            return reason or 'race cutoff in five minutes'
        if seconds_to_midnight(now) <= 180:
            return reason or 'flatten three minutes before UTC daily split'
        try:
            if self.account and self.gross() > dec(self.account['equity']) * LEVERAGE_CAP:
                return reason or 'gross exposure exceeded 0.85x equity'
            for pos in self.positions:
                if 'liquidation_price' in pos and 'mark_price' in pos:
                    mark, liquidation = dec(pos['mark_price']), dec(pos['liquidation_price'])
                    if mark > 0 and abs(mark - liquidation) / mark < dec('.25'):
                        return reason or 'liquidation price is within 25% of mark'
            maintenance = dec(self.account.get('maintenance_requirement', '0'))
            if maintenance > 0 and dec(self.account['equity']) < maintenance * 4:
                return reason or 'equity below four times maintenance requirement'
        except (KeyError, ValueError, SafetyError):
            return reason or 'exposure valuation unavailable'
        return reason

    def protect_one(self, pos: dict, force: str, deadline: float):
        symbol, held = pos['symbol'], dec(pos['qty'])
        meta, record = self.metas[symbol], self.s['positions'][symbol]
        validate_instrument(meta, symbol)
        direction, qty = sign(held), abs(held)
        market = self.markets.get(symbol)
        fresh = market is not None and -5 <= time.time() - market.book_time <= 20
        mark = (market.bid if held > 0 else market.ask) if fresh else dec(pos.get('mark_price', pos['avg_cost']))
        entry, risk = dec(record['entry']), dec(record['risk'])
        atr = dec(record['atr'])
        if fresh:
            atr = max(atr * dec('.65'), min(atr * dec('1.5'), market.atr))
        best = max(dec(record['best']), mark) if held > 0 else min(dec(record['best']), mark)
        record['best'] = ds(best)
        gain, desired = direction * (mark - entry), dec(record['stop'])
        tier = self.day['tier']

        def tighten(candidate):
            nonlocal desired
            desired = max(desired, candidate) if held > 0 else min(desired, candidate)

        # Reconcile changed average cost without moving an existing trigger away.
        equity_risk_distance = max(ZERO, dec(self.account['equity']) * MAX_TRADE_RISK /
                                   (qty * dec(meta['multiplier'])) - mark * dec('.0025'))
        tighten(entry - direction * min(risk, equity_risk_distance))
        if fresh and (gain >= risk or tier):
            trail = (dec('1.5'), dec('1.10'), dec('.85'), dec('.65'))[tier]
            tighten(best - direction * trail * atr)
        if gain >= risk * dec('.9'):
            # Cover actual observed fees and execution reserves at breakeven.
            tighten(entry * (ONE + direction * (2 * self.fee_rate(symbol) + 2 * SLIPPAGE)))
        if self.day['floor'] is not None:
            gross = max(self.gross(), ONE)
            weight = qty * mark * dec(meta['multiplier']) / gross
            available = max(ZERO, self.net_equity - self.day['floor']) * dec('.80')
            distance = available * weight / (qty * dec(meta['multiplier']))
            tighten(mark - direction * distance)
        stop = rounded_price(desired, dec(meta['price_increment']), up=held > 0)
        record['stop'] = ds(stop)
        stops = self.covers(pos)
        age = time.time() - record['opened']
        reason = force or record.get('exit_reason', '')
        if not stops:
            record['unprotected_since'] = min(record['opened'], record.get('unprotected_since', record['opened']))
            if time.time() - record['unprotected_since'] >= 30:
                reason = reason or 'exposure has lacked a confirmed server stop for >=30s from its true fill'
        else:
            record.pop('unprotected_since', None)
        if direction * (mark - stop) <= 0:
            reason = reason or 'ATR/trailing/daily floor trigger crossed'
        if gain >= risk * dec('1.8'):
            reason = reason or '1.8R profit target'
        if fresh and age >= 8 * 60 and market.raw_trend_direction == -direction:
            reason = reason or 'raw multi-timeframe trend reversed'
        if age >= 60 * 60:
            reason = reason or '60-minute maximum holding horizon'
        if reason:
            self.close(pos, reason, deadline)
            return
        old = max(stops, key=lambda o: direction * dec(o['stop_price'])) if stops else None
        improvement = direction * (stop - dec(old['stop_price'])) if old else risk
        needs = old is None or improvement > 0 and (tier > record.get('stop_tier', 0) or
                   improvement >= atr * dec('.30') and time.time() - record['last_stop_update'] >= 180)
        if needs:
            if old:
                self.rate_ready('trail')
            before_ids = [o['id'] for o in self.orders if o['symbol'] == symbol and o['type'] == 'stop' and
                          o['status'] in OPEN and self.state.managed(o.get('client_order_id', ''))]
            replacement = self.submit({'symbol': symbol, 'asset_class': 'crypto', 'side': 'sell' if held > 0 else 'buy',
                'qty': ds(qty), 'type': 'stop', 'stop_price': ds(stop), 'time_in_force': 'gtc',
                'position_effect': 'close'}, 'stop', deadline)
            # Even a filled/canceled replacement needs a complete new fill/position read.
            # A positive filled_qty is NEVER evidence of coverage for a residual holding.
            self.snapshot(deadline)
            self.reconcile_positions()
            live = next((p for p in self.positions if p['symbol'] == symbol), None)
            accepted_cover = (replacement and live and any(o['id'] == replacement['id']
                               for o in self.covers(live, desired=stop)))
            proven_flat = self.coherent and live is None and not self.possible_openings(symbol)
            if accepted_cover or proven_flat:
                record['last_stop_update'], record['stop_tier'] = time.time(), tier
                for order_id in before_ids:
                    old_order = next((o for o in self.orders if o['id'] == order_id), None)
                    if old_order and (not replacement or old_order['id'] != replacement['id']):
                        self.safe_cancel_stop(old_order, deadline)
            elif replacement:
                log('STOP_REPLACEMENT_NOT_PROVEN', symbol=symbol, status=replacement['status'],
                    filled_qty=replacement['filled_qty'], action='preserve old stops and reconcile again')
        elif old:
            for extra in list(stops):
                if extra['id'] != old['id']:
                    self.safe_cancel_stop(extra, deadline)

    def protect_positions(self, force='', deadline=None):
        deadline = deadline if deadline is not None else time.monotonic() + 20
        positions = sorted(self.positions, key=lambda p: bool(self.covers(p)))
        for pos in positions:
            try:
                self.protect_one(pos, force, deadline)
            except (ApiError, Deferred, SafetyError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
                self.risk_errors.append(pos['symbol'])
                log('POSITION_RISK_DEFERRED', symbol=pos['symbol'], reason=str(exc),
                    protected=bool(self.covers(pos)), action='preserve existing stops; retry risk before history')
        self.state.save()

    def risk_pass(self, deadline: float, force=''):
        self.snapshot(deadline)
        missing = tuple(p['symbol'] for p in self.positions if p['symbol'] not in self.metas)
        if missing:
            self.instruments(deadline, missing)
        self.reconcile_positions()
        self.daily()
        self.protect_positions(force or self.forced_exit(), deadline)

    def load_markets(self):
        self.markets = {}
        for coin in COINS:
            try:
                market = self.feed.snapshot(coin, time.monotonic() + 12)
                self.markets[market.symbol] = market
                log('SIGNAL', symbol=market.symbol, raw_trend=market.raw_trend_direction,
                    entry_allowed=market.entry_allowed, entry_direction=market.entry_direction,
                    edge_net_lower_estimate=market.edge, cost=market.cost, samples=market.samples,
                    funding_hourly=market.funding, reason=market.reason)
            except (ApiError, Deferred, SafetyError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
                log('MARKET_DATA_UNAVAILABLE', coin=coin, reason=str(exc))
            # Historical data can be slow; never spend three cold fetches without risk work.
            self.risk_pass(time.monotonic() + 20)

    def enter(self, deadline: float):
        now = time.time()
        if (self.stopping or not self.coherent or self.s['halt'] or self.day['halt'] or
                self.s['pending'] or self.risk_errors or self.possible_openings() or len(self.positions) >= 3):
            return
        try:
            opening_time_guard(utc_day(now), now)
            self.rate_ready('entry')
        except Deferred:
            return
        for candidate in sorted(self.markets.values(), key=lambda m: m.score, reverse=True):
            symbol = candidate.symbol
            if (not candidate.entry_allowed or now < self.s['cooldown'].get(symbol, 0) or
                    any(p['symbol'] == symbol for p in self.positions) or
                    any(o['symbol'] == symbol and o['status'] in OPEN for o in self.orders)):
                continue
            # Refresh only this cached-history book immediately before sizing.
            market = self.feed.snapshot(symbol.split('-')[0], deadline)
            self.markets[symbol] = market
            if not market.entry_allowed:
                continue
            self.risk_pass(deadline)
            if self.forced_exit() or self.risk_errors or not self.coherent:
                return
            meta, equity = self.metas[symbol], dec(self.account['equity'])
            direction = market.entry_direction
            limit = rounded_price(market.ask * dec('1.0004') if direction > 0 else market.bid * dec('.9996'),
                                  dec(meta['price_increment']), up=direction > 0)
            reference = max(limit, market.ask) * dec('1.01')
            distance = max(market.atr * dec('1.5'), reference * dec('.0025'))
            if distance / reference > dec('.02'):
                continue
            fraction = dec('.18') + min(dec('.05'), max(ZERO, market.edge) * 10)
            risk_budget = None
            if self.day['floor'] is not None:
                risk_budget = max(ZERO, self.net_equity - self.day['floor'] - self.open_stop_risk()) * dec('.5')
            qty = entry_qty(meta, equity, self.gross(), reference, distance, market.depth_qty,
                            fraction, self.day['scale'], risk_budget)
            if qty < dec(meta['min_qty']):
                continue
            self.s['plans'][symbol] = {'atr': ds(market.atr), 'risk': ds(distance), 'created': time.time()}
            self.state.save()
            log('ENTRY_PLAN', symbol=symbol, qty=qty, limit=limit, stop_distance=distance,
                notional_fraction=qty * reference * dec(meta['multiplier']) / equity,
                daily_tier=self.day['tier'], cost=market.cost, estimated_net_edge=market.edge)
            self.submit({'symbol': symbol, 'asset_class': 'crypto', 'side': 'buy' if direction > 0 else 'sell',
                'qty': ds(qty), 'type': 'limit', 'limit_price': ds(limit), 'time_in_force': 'gtc',
                'position_effect': 'open'}, 'entry', deadline)
            self.risk_pass(deadline)
            return

    def status(self):
        if not self.account or time.time() - self.last_status < 60:
            return
        try:
            gross = self.gross()
        except (SafetyError, KeyError, ValueError):
            gross = None
        equity = dec(self.account['equity'])
        anchor = self.s['daily'].get(utc_day(time.time()), {}).get('open_equity')
        log('ACCOUNT', equity=equity, net_equity=self.net_equity, estimated_exit_costs=self.exit_costs(),
            utc_day=utc_day(time.time()), daily_pnl=None if anchor is None else self.net_equity - dec(anchor),
            daily_return=self.day['return'], daily_tier=self.day['tier'], floor=self.day['floor'],
            gross_notional=gross, gross_leverage=None if gross is None or equity <= 0 else gross / equity,
            coherent=self.coherent, round_trips=self.s['round_trips'], fill_count=len(self.s['fills']),
            target_round_trips=15, pending=self.s['pending'], halted=self.s['halt'] or self.day['halt'],
            next_client_order_id=self.state.prefix + str(self.s['last_n'] + 1))
        self.last_status = time.time()

    def cycle(self):
        self.acted, self.risk_errors = False, []
        # FIRST: fills/positions/protection. No historical data or entry recovery before this.
        self.risk_pass(time.monotonic() + 25)
        try:
            self.recover_pending(time.monotonic() + 8)
            self.cleanup_orders(time.monotonic() + 10)
        finally:
            self.risk_pass(time.monotonic() + 20)
        if time.time() - self.last_window > 150 or utc_day(time.time()) not in self.s['daily']:
            try:
                self.window(time.monotonic() + 8)
            except (ApiError, Deferred, SafetyError, ValueError, KeyError) as exc:
                log('WINDOW_UNAVAILABLE', reason=str(exc))
        self.daily()
        self.protect_positions(self.forced_exit(), time.monotonic() + 20)
        if time.time() - self.last_meta > 1800:
            self.instruments(time.monotonic() + 12)
        if not self.forced_exit() and not any(not self.covers(p) for p in self.positions):
            self.load_markets()
            self.enter(time.monotonic() + 20)
        self.status()
        return self.acted

    def shutdown(self, seconds=60.0) -> bool:
        self.stopping = True
        deadline, flat_reads = time.monotonic() + seconds, 0
        log('SHUTDOWN', action='resolve opening submissions, cancel entries, flatten reduce-only', deadline_seconds=seconds)
        while time.monotonic() < deadline:
            try:
                self.risk_pass(deadline, 'foreground runner stopping')
                self.recover_pending(deadline)
                self.cleanup_orders(deadline)
                self.snapshot(deadline)
                done = self.coherent and not self.positions and not self.possible_openings() and not self.s['pending']
                flat_reads = flat_reads + 1 if done else 0
                if flat_reads >= 2:
                    log('STOPPED_FLAT', pending=[], last_n=self.s['last_n'], verified_flat_reads=flat_reads)
                    return True
                time.sleep(min(.5, remaining(deadline)))
            except KeyboardInterrupt:
                break
            except (ApiError, Deferred, SafetyError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
                log('SHUTDOWN_RETRY', reason=str(exc), pending=self.s['pending'])
                if time.monotonic() < deadline:
                    time.sleep(min(.5, max(0, deadline - time.monotonic())))
        log('SHUTDOWN_INCOMPLETE', pending=self.s['pending'], positions=[
            {'symbol': p['symbol'], 'qty': p['qty']} for p in self.positions],
            action='manual account check required; existing GTC stops preserved; exit status 2')
        return False


def check(runner: Runner, skip_market_data=False):
    runner.snapshot(time.monotonic() + 20)
    runner.instruments(time.monotonic() + 15)
    runner.reconcile_positions()
    runner.window(time.monotonic() + 10)
    runner.daily()
    if not skip_market_data:
        for coin in COINS:
            try:
                market = runner.feed.snapshot(coin, time.monotonic() + 15)
                runner.markets[market.symbol] = market
                log('CHECK_SIGNAL', symbol=market.symbol, entry_allowed=market.entry_allowed,
                    raw_trend=market.raw_trend_direction, edge=market.edge, samples=market.samples, reason=market.reason)
            except (ApiError, Deferred, SafetyError, ValueError, KeyError) as exc:
                log('CHECK_DATA_UNAVAILABLE', coin=coin, reason=str(exc))
    runner.snapshot(time.monotonic() + 20)
    runner.reconcile_positions()
    runner.daily()
    runner.status()
    log('CHECK_COMPLETE', mutations=False, coherent=runner.coherent, commit8=runner.state.commit8,
        positions=[{'symbol': p['symbol'], 'qty': p['qty'], 'stop_covered': bool(runner.covers(p))} for p in runner.positions],
        next_client_order_id=runner.state.prefix + str(runner.s['last_n'] + 1))
    if not runner.coherent or any(s not in runner.metas for s in SYMBOLS):
        raise SafetyError('preflight lacks coherent risk data or validated instruments')
    if any(not runner.covers(p) for p in runner.positions):
        raise SafetyError('preflight found exposure without full server stop coverage')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true', help='finite GET-only trading API preflight')
    parser.add_argument('--skip-market-data', action='store_true', help='skip optional public market reads in --check')
    parser.add_argument('--interval', type=float, default=10, help='foreground poll seconds, minimum 5')
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval < 5:
        parser.error('--interval must be finite and >=5')
    with InstanceLock():
        env = load_env()
        commit8 = submitted_commit(env, args.check)
        runner = Runner(Predicted(env['CT_API_KEY'], live=not args.check), State(commit8=commit8), MarketData())
        if args.check:
            check(runner, args.skip_market_data)
            return 0
        log('START', agent=HANDLE, commit8=commit8, race_end=RACE_TO, mode='foreground paper perps',
            leverage_cap=LEVERAGE_CAP, target_order_fraction='0.18-0.23', maximum_trade_risk=MAX_TRADE_RISK)
        try:
            while time.time() < RACE_END:
                try:
                    acted = runner.cycle()
                    time.sleep(2 if acted else args.interval)
                except (ApiError, Deferred) as exc:
                    log('CYCLE_RETRY', reason=str(exc))
                    time.sleep(args.interval)
        except KeyboardInterrupt:
            pass
        finally:
            complete = runner.shutdown()
        return 0 if complete else 2


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (SafetyError, OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as exc:
        log('STOPPED_BY_GUARD', reason=str(exc)[:200])
        raise SystemExit(1) from None
