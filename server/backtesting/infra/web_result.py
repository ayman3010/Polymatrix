"""Post-simulation presentation adapter. Never passed to strategy code."""
from bisect import bisect_left
from decimal import Decimal as D

DISPLAY_POINTS = 1600
try:
    from server._clients.pmdata_service import POST_MARKET_SECONDS
except ImportError:
    from _clients.pmdata_service import POST_MARKET_SECONDS


def _post_close_prices(market, start_ms, end_ms):
    try:
        from server._clients.pmdata_service import pmdata_service
    except ImportError:
        try:
            from _clients.pmdata_service import pmdata_service
        except ImportError:
            return [], []
    payload = {"slug": market.slug, "start_us": market.start_us, "end_us": market.end_us}
    def clip(rows):
        return [{"t": int(row["t"]), "price": row["price"]} for row in rows
                if start_ms <= row["t"] <= end_ms and row.get("price") is not None]
    try:
        return clip(pmdata_service.spot_for_market(payload)), clip(pmdata_service.twap60_for_market(payload))
    except Exception:
        return [], []


def _merge_price_rows(rows, extra):
    combined = {row["t"]: row for row in rows}
    for row in extra:
        combined[row["t"]] = row
    return [combined[stamp] for stamp in sorted(combined)]


def _venue_spot(market, chart_end_ms, venue="binance"):
    try:
        from server._clients.pmdata_service import pmdata_service
    except ImportError:
        try:
            from _clients.pmdata_service import pmdata_service
        except ImportError:
            return []
    payload = {"slug": market.slug, "start_us": market.start_us, "end_us": market.end_us}
    method = pmdata_service.coinbase_spot_for_market if venue == "coinbase" else pmdata_service.binance_spot_for_market
    try:
        rows = [{"t": int(row["t"]), "price": row["price"]} for row in method(payload)
                if row.get("price") is not None]
    except Exception:
        return []
    return _hold_price_through(rows, chart_end_ms)


def _binance_spot(market, chart_end_ms):
    return _venue_spot(market, chart_end_ms, "binance")


def _coinbase_spot(market, chart_end_ms):
    return _venue_spot(market, chart_end_ms, "coinbase")


def attach_venue_spot(replay):
    """Fill Binance and Coinbase spot on a saved chart that was written before the series existed."""
    market = replay.get("market") or {}
    slug, start_ms, end_ms = market.get("slug"), market.get("startMs"), market.get("endMs")
    missing = [venue for venue in ("binance", "coinbase") if venue not in replay]
    if not slug or start_ms is None or end_ms is None:
        for venue in missing:
            replay[venue] = []
        return
    from types import SimpleNamespace
    chart_end = market.get("chartEndMs") or end_ms
    shape = SimpleNamespace(slug=slug, start_us=int(float(start_ms) * 1000), end_us=int(float(end_ms) * 1000))
    for venue in missing:
        replay[venue] = _venue_spot(shape, chart_end, venue)



def _hold_price_through(rows, end_ms):
    last = next((row for row in reversed(rows) if row.get("price") is not None), None)
    if last is None:
        return rows
    held = [
        row for row in rows
        if row["t"] <= last["t"] or row.get("price") is not None
    ]
    if not held or held[-1]["t"] < end_ms:
        return held + [{**last, "t": end_ms}]
    return held


def display_sample(rows, value_of, keep_times=(), limit=DISPLAY_POINTS):
    """Keep extrema, missing-data edges, and fill neighbors for chart SVG work."""
    if len(rows) <= limit:
        return rows
    must = {0, len(rows) - 1}
    for index in range(1, len(rows)):
        if (value_of(rows[index - 1]) is None) != (value_of(rows[index]) is None):
            must.add(index - 1)
            must.add(index)
    times = [row["t"] for row in rows]
    for stamp in keep_times:
        index = bisect_left(times, stamp)
        if index < len(rows):
            must.add(index)
        if index > 0:
            must.add(index - 1)
    rest = [index for index in range(len(rows)) if index not in must]
    chosen = set(must)
    if rest:
        buckets = max(1, max(limit - len(must), 2) // 2)
        size = len(rest) / buckets
        for bucket in range(buckets):
            start = int(bucket * size)
            end = min(len(rest), int((bucket + 1) * size))
            if start >= end:
                continue
            min_index = max_index = rest[start]
            min_value = max_value = None
            for index in rest[start:end]:
                value = value_of(rows[index])
                if value is None:
                    continue
                if min_value is None or value < min_value:
                    min_value, min_index = value, index
                if max_value is None or value > max_value:
                    max_value, max_index = value, index
            if min_value is None:
                chosen.add(rest[start])
            else:
                chosen.add(min_index)
                chosen.add(max_index)
    return [rows[index] for index in sorted(chosen)]


def _local_settlement(market):
    try:
        from _clients.pmdata_service import pmdata_service
    except ImportError:
        from server._clients.pmdata_service import pmdata_service
    try:
        return pmdata_service.settlement_prices_for_market({
            "slug": market.slug,
            "start_us": market.start_us,
            "end_us": market.end_us,
        })
    except Exception:
        return None, None


def web_result(market, trace, fills, records, summary, labels):
    def quote(book, t):
        bid = book.get('bid'); ask = book.get('ask')
        return {'t':t/1000,'bestBid':float(bid) if bid is not None else None,
                'bestAsk':float(ask) if ask is not None else None,
                'mid':float((D(str(bid))+D(str(ask)))/2) if bid is not None and ask is not None else None,
                'spread':float(D(str(ask))-D(str(bid))) if bid is not None and ask is not None else None}
    def top(book):
        return {'bid':book['bids'][0][0] if book['bids'] else None,
                'ask':book['asks'][0][0] if book['asks'] else None}
    submits=[r for r in records if r['kind']=='order' and r['action']=='submit']
    # Associate by original submission order, not approximate timestamp matching.
    attempts={r['order_id']:a for r,a in zip(submits,trace.attempts)}
    books={};trades=[];pnl={'up':D(0),'down':D(0)};affected=set();flagged=[]
    winner=('up' if labels[0].winner_up else 'down') if labels else None
    keep_times=[]
    for index,f in enumerate(fills):
        a=attempts[f['order_id']];b=f['execution_book'];oid=f"{f['order_id']}:{index}"
        decision=a['decision_book'];books[oid]={'decision':decision,'execution':b,'decision_us':a['time_us'],'execution_us':f['time_us']}
        mismatch=bool(f['book_diagnostics']['mismatch'] or decision.get('mismatch'))
        out=f['outcome'].lower();q,p,fee,rebate=map(lambda k:D(str(f[k])),['size','price','fee','rebate_accrual'])
        sign=1 if f['side']=='BUY' else -1
        pnl[out]+=sign*q*((1 if winner==out else 0)-p)-fee+rebate
        if mismatch:affected.add(out);flagged.append(f)
        keep_times.append(f['time_us']/1000)
        trades.append({**quote(top(b),f['time_us']),'id':oid,'outcome':out,'side':f['side'],
                       'price':float(p),'size':float(q),'usdcSize':float(p*q),'liquidity':f['role'],
                       'mismatch':mismatch,'diagnostics':f['book_diagnostics']})
    statuses={r['order_id']:r['action'] for r in records if r['kind']=='order'}
    reasons={r['order_id']:r.get('detail') or r.get('reason') for r in records
             if r['kind']=='order' and (r.get('detail') or r.get('reason'))}
    diagnostic={'flagged_fills':len(flagged),'flagged_notional':sum(float(f['size'])*float(f['price']) for f in flagged),
                'affected_positions':sorted(affected),'affected_position_pnl':float(sum((pnl[o] for o in affected),D(0))) if winner else None,
                'mismatch_decisions':sum(bool(p['Up']['mismatch']) for p in trace.points)}
    quotes=[quote(p.get('reported_quote', {'bid':None,'ask':None}),p['time_us']) for p in trace.points]
    for row in quotes:
        if row['mid'] is None:
            row['mid'] = row['bestBid'] if row['bestBid'] is not None else row['bestAsk']
    refs={feed:[{'t':p['time_us']/1000,'price':float(p[feed]) if p[feed] is not None else None} for p in trace.points] for feed in ['spot','twap60']}
    quotes=display_sample(quotes, lambda row: row['mid'], keep_times)
    refs={feed: display_sample(rows, lambda row: row['price'], keep_times) for feed, rows in refs.items()}
    chart_end_ms=market.end_us/1000 + POST_MARKET_SECONDS * 1000
    def pad_end(rows):
        if rows and rows[-1]['t'] < chart_end_ms:
            return rows + [{**rows[-1], 't': chart_end_ms}]
        return rows
    quotes=pad_end(quotes)
    spot_tail, twap_tail = _post_close_prices(market, market.end_us/1000, chart_end_ms)
    refs["spot"]=_hold_price_through(_merge_price_rows(refs["spot"], spot_tail), chart_end_ms)
    refs["twap60"]=_hold_price_through(_merge_price_rows(refs["twap60"], twap_tail), chart_end_ms)
    opening=next((float(p['opening_twap']) for p in trace.points if p['opening_twap'] is not None),None)
    local_open, local_close = _local_settlement(market)
    if opening is None:
        opening = local_open
    return {'summary':summary,'diagnostics':diagnostic,'books':books,
            'attempts':[{k:v for k,v in a.items() if k!='decision_book'} | {'order_id':oid,'status':statuses.get(oid), 'reason':reasons.get(oid),
                         'filled_shares':sum(float(f['size']) for f in fills if f['order_id']==oid)} for oid,a in attempts.items()],
            'replay':{'market':{'slug':market.slug,'title':market.slug,'startMs':market.start_us/1000,'chartStartMs':market.start_us/1000-60_000,'endMs':market.end_us/1000,'chartEndMs':chart_end_ms,'openPrice':opening,'closePrice':local_close},
                      'quotes':quotes, 'spot':refs['spot'],'twap':refs['twap60'],'binance':_binance_spot(market, chart_end_ms),'coinbase':_coinbase_spot(market, chart_end_ms),
                      'trades':trades,'pnl':{**{o:float(v) for o,v in pnl.items()},'total':float(sum(pnl.values()))},
                      'source':'backtesting', 'preserveGaps':True}}
