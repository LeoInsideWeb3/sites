#!/usr/bin/env python3
"""Reproduction scripts for the e2e findings (UAT). Usage:  python e2e-repro.py <finding>
   findings: f01 f02 f03 f04 f05 f07 f11 f14   (f09 is documented only: it liquidates positions)
   pip install eth-account requests
Each run creates fresh random wallets, funds them from the UAT faucet and prints what it sees.
Nothing here touches existing accounts. Orders are placed on ETHXRP-PERP unless stated."""
import sys, time, json, secrets
from decimal import Decimal as D, ROUND_DOWN
import requests
from eth_account import Account
from eth_account.messages import encode_defunct

API = "https://api.uat.yellow.pro.neodax.app"
AUTH = "https://auth.uat.yellow.pro.neodax.app"
FAUCET = "https://faucet.uat.yellow.pro.neodax.app"
MKT = "ETHXRP-PERP"


class W:
    def __init__(self):
        self.acct = Account.create(secrets.token_hex(32))
        self.addr = self.acct.address            # EIP-55 checksum address
        self.tok = None

    def login(self):
        ch = requests.post(f"{AUTH}/auth/challenge", json={"wallet_address": self.addr}).json()["challenge"]
        sig = self.acct.sign_message(encode_defunct(text=ch)).signature.hex()
        sig = sig if sig.startswith("0x") else "0x" + sig
        r = requests.post(f"{AUTH}/auth/verify", json={"wallet_address": self.addr, "challenge": ch, "signature": sig})
        self.tok = r.json()["access_token"]
        return self

    def call(self, method, path, body=None):
        r = requests.request(method, API + path, json=body, headers={"Authorization": "Bearer " + self.tok})
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, r.text

    def spot(self, asset):
        _, accs = self.call("GET", "/spot/accounts")
        for a in accs:
            if a["app_session_id"].lower() == self.addr.lower():
                for b in a["balances"]:
                    if b["asset_symbol"] == asset:
                        return D(b["available_balance"])
        return D(0)

    def perp(self):
        _, accs = self.call("GET", "/perpetual/accounts")
        return accs[0]

    def fund(self, asset, amount, to_perp=True):
        r = requests.post(f"{FAUCET}/api/deposit", json={"app_session_id": self.addr, "asset": asset, "amount": str(amount)})
        assert r.status_code == 200, r.text
        for _ in range(30):
            if self.spot(asset) >= D(amount):
                break
            time.sleep(2)
        else:
            raise SystemExit(f"faucet deposit of {amount} {asset} did not arrive")
        if to_perp:
            self.call("POST", "/accounts/transfer", {"app_session_id": self.addr, "source_account_type": "spot",
                      "dest_account_type": "perps", "asset_symbol": asset, "amount": str(amount)})
            for _ in range(30):
                if D(self.perp()["total_account_balance"]) >= D(amount):
                    break
                time.sleep(2)

    def order(self, side, typ, amount, price=None, direction="both", tif=None, mode="ONE_WAY", reduce_only=False, market=MKT):
        body = {"app_session_id": self.addr, "market": market, "side": side, "direction": direction, "type": typ,
                "amount": str(amount), "leverage": "5", "position_mode": mode}
        if price is not None: body["price"] = str(price)
        if tif: body["time_in_force"] = tif
        if reduce_only: body["reduce_only"] = True
        return self.call("POST", "/perpetual/order", body)

    def setup_market(self, leverage="5", mode="ONE_WAY"):
        self.call("POST", "/perpetual/leverage", {"app_session_id": self.addr, "market": MKT, "leverage": leverage})
        self.call("POST", "/perpetual/position-mode", {"app_session_id": self.addr, "market": MKT, "position_mode": mode})

    def cancel_all(self):
        return self.call("DELETE", "/perpetual/orders", {"app_session_id": self.addr, "market": MKT})


def book(market=MKT):
    b = requests.get(f"{API}/orderbook", params={"symbol": market}).json()
    return b


def mark(market=MKT):
    rates = requests.get(f"{API}/perpetual/funding-rates/current").json()["funding_rates"]
    return D(next(x["mark_price"] for x in rates if x["market"] == market))


def spread_prices():
    """a price strictly inside the spread so only our own orders match; exits when the book is too thin"""
    b = book()
    if not b.get("bids") or not b.get("asks"):
        raise SystemExit("one-sided order book right now; retry in a few minutes")
    bid, ask = D(b["bids"][0][0]), D(b["asks"][0][0])
    if ask - bid < D("0.1"):
        raise SystemExit(f"spread {bid}-{ask} too tight to trade inside; retry later")
    return bid, ask, ((bid + ask) / 2).quantize(D("0.01"))


def ref_price():
    """mid of the spread when it is wide enough, else the mark price (enough for checks on account state)"""
    try:
        return spread_prices()[2]
    except SystemExit:
        return mark().quantize(D("0.01"))


def f01():
    print("F01 faucet drops deposits for lower-case addresses")
    for label, fix in (("lower-case", str.lower), ("checksum  ", lambda s: s)):
        w = W().login()
        r = requests.post(f"{FAUCET}/api/deposit", json={"app_session_id": fix(w.addr), "asset": "USDT", "amount": "1000"})
        print(f"  {label} deposit -> HTTP {r.status_code} {r.json().get('message')}")
        time.sleep(30)
        print(f"  {label} spot USDT after 30s = {w.spot('USDT')}   (expected 1000)")


def f02():
    print("F02 NVDAUSDT-PERP in the trading API")
    syms = [s["symbol"] for s in requests.get(f"{API}/perpetual/exchangeInfo").json()["symbols"]]
    print("  exchangeInfo markets:", len(syms), "NVDAUSDT-PERP listed:", "NVDAUSDT-PERP" in syms)
    r = requests.get(f"{API}/orderbook", params={"symbol": "NVDAUSDT-PERP"})
    print("  orderbook ->", r.status_code, r.text[:120])


def f04():
    print("F04 USDT perp markets reject orders")
    w = W().login(); w.fund("USDT", 1000)
    info = {s["symbol"]: s for s in requests.get(f"{API}/perpetual/exchangeInfo").json()["symbols"]}
    for m in [s for s in info if s.endswith("USDT-PERP")]:
        b = book(m)
        if not b.get("bids"):
            print(f"  {m:20s} no order book"); continue
        px = (D(b["bids"][0][0]) * D("0.7")).quantize(D(1).scaleb(-info[m]["price_precision"]))
        code, body = w.order("buy", "post_only", "1", px, direction="long", mode="HEDGE", market=m)
        print(f"  {m:20s} status={info[m]['status']:8s} order -> {code} {str(body)[:70]}")


def f05():
    print("F05 exchangeInfo fee rates vs the fee tier actually charged")
    s = next(x for x in requests.get(f"{API}/perpetual/exchangeInfo").json()["symbols"] if x["symbol"] == MKT)
    w = W().login()
    _, tier = w.call("GET", "/account/fee-tier")
    print(f"  exchangeInfo   maker={s['maker_fee_rate']} taker={s['taker_fee_rate']}")
    print(f"  /account/fee-tier tier0 maker={D(tier['perp_maker_bps'])/10000} taker={D(tier['perp_taker_bps'])/10000}")
    print("  (a tier-0 trade is charged the second pair; see F07/S06 runs)")


def f14():
    print("F14 insufficient-funds withdrawals are reported as 500 or as negative-balance (nothing valid is ever sent)")
    w = W().login()
    for label, body in (("no chain_id", {"asset_symbol": "USDT", "amount": "10"}),
                        ("zero amount", {"asset_symbol": "USDT", "amount": "0", "chain_id": 1}),
                        ("more than the balance", {"asset_symbol": "USDT", "amount": "1000000", "chain_id": 1}),
                        ("1 USDT, no balance", {"asset_symbol": "USDT", "amount": "1", "chain_id": 1}),
                        ("unknown asset", {"asset_symbol": "NOPE", "amount": "1", "chain_id": 1})):
        code, resp = w.call("POST", "/spot/withdrawal", dict(body, app_session_id=w.addr))
        print(f"  {label:22s} -> {code} {str(resp)[:90]}")
    print("  expected: 400 insufficient_balance / unsupported_asset; seen: 500 withdrawal_failed or 403 negative_balance_withdrawal_blocked ('the account has a negative balance', but the wallet is new)")


def f03():
    print("F03 order body 'leverage' is ignored; the per-market setting is used")
    w = W().login(); w.fund("XRP", 50000); w.setup_market(leverage="5", mode="HEDGE")
    px = (mark() * D("0.95")).quantize(D("0.01"))
    prev = D(0)
    for lev in ("2", "5", "10", "20"):
        body = {"app_session_id": w.addr, "market": MKT, "side": "buy", "direction": "long", "type": "post_only",
                "amount": "1", "price": str(px), "leverage": lev, "position_mode": "HEDGE"}
        code, _ = w.call("POST", "/perpetual/order", body)
        time.sleep(10)
        lock = D(w.perp()["total_locked_balance"])
        print(f"  body leverage={lev:>2}  status={code}  freeze added={lock - prev}   price/5={px/5:.3f}  price/leverage={px/D(lev):.3f}")
        prev = lock
    w.cancel_all()
    print("  expectation if the body were honoured: freeze = price/leverage for each line")


def f07():
    print("F07 ONE_WAY closing order leaves its margin locked")
    p = ref_price()
    a = W().login(); b = W().login()
    for w in (a, b):
        w.fund("XRP", 10000); w.setup_market()
    print(f"  trading at {p}; third parties may also match, which does not matter for this check")
    for step, (maker_side, taker_side) in enumerate((("sell", "buy"), ("buy", "sell")), 1):
        code, _ = b.order(maker_side, "post_only", "1", p)
        time.sleep(3)
        code2, _ = a.order(taker_side, "limit", "1", p, tif="ioc")
        print(f"  step {step}: B {maker_side} post_only 1 -> {code}; A {taker_side} limit ioc 1 -> {code2} (no reduce_only)")
        time.sleep(10)
        b.cancel_all(); a.cancel_all()
    time.sleep(20)
    for name, w in (("A", a), ("B", b)):
        acc = w.perp()
        _, pos = w.call("GET", f"/perpetual/positions?app_session_id={w.addr}")
        _, oo = w.call("GET", f"/perpetual/open_orders?market={MKT}&app_session_id={w.addr}")
        print(f"  {name}: positions={len(pos)} open_orders={len(oo.get('orders', []))} "
              f"total_locked_balance={acc['total_locked_balance']} allocated={acc['total_allocated_margin']}")
    print("  expected locked = 0 for both; a non-zero value with 0 positions and 0 open orders reproduces F07")
    print(f"  wallets: A={a.addr} B={b.addr}   (use them for the DB queries on the page)")


def f11():
    print("F11 realised PnL on a multi-price closing order")
    b0 = book()
    if b0.get("bids") and not b0.get("asks"):          # no asks: any bid above the best bid is ours alone
        p0 = D(b0["bids"][0][0]) + D("0.1")
    else:
        bid, ask, p0 = spread_prices()
        if ask - bid < D("0.8"):
            raise SystemExit(f"need a spread of at least 0.8 for the two bid levels, have {ask-bid}; retry later")
    a = W().login(); m1 = W().login(); m2 = W().login()
    for w in (a, m1, m2):
        w.fund("XRP", 10000); w.setup_market()
    start = D(a.perp()["total_account_balance"])
    m1.order("sell", "post_only", "1", p0); time.sleep(3)
    a.order("buy", "limit", "1", p0, tif="ioc"); time.sleep(8); m1.cancel_all()      # A long 1 at p0
    p_hi, p_lo = p0 + D("0.37"), p0 + D("0.35")
    m1.order("buy", "post_only", "0.218", p_hi); m2.order("buy", "post_only", "1.781", p_lo); time.sleep(4)
    a.order("sell", "limit", "2", p_lo, tif="ioc"); time.sleep(10)                    # fills 0.218@p_hi, 1.781@p_lo
    m1.cancel_all(); m2.cancel_all(); time.sleep(8)
    _, tr = a.call("GET", f"/perpetual/trades?market={MKT}&page_size=50&app_session_id={a.addr}")
    fills = sorted(tr["trades"], key=lambda t: int(t["id"]))
    _, tier = a.call("GET", "/account/fee-tier")
    mk, tk = D(tier["perp_maker_bps"]) / 10000, D(tier["perp_taker_bps"]) / 10000
    pos, avg, realised, fees = D(0), D(0), D(0), D(0)
    for f in fills:
        amt, px = D(f["amount"]), D(f["price"]); fees += amt * px * (mk if f["is_maker"] else tk)
        sgn = amt if f["is_buyer"] else -amt
        if pos == 0 or (pos > 0) == (sgn > 0):
            avg = (abs(pos) * avg + amt * px) / (abs(pos) + amt); pos += sgn
        else:
            close = min(abs(pos), amt); realised += (px - avg) * close * (1 if pos > 0 else -1)
            pos += sgn
            if amt > close: avg = px
    got = D(a.perp()["total_account_balance"])
    print("  A's fills:", [(f["amount"], f["price"]) for f in fills])
    print(f"  exact per-fill replay: realised={realised} fees={fees} -> expected balance {start + realised - fees}")
    print(f"  API balance: {got}   difference: {got - (start + realised - fees)}")
    print("  a difference around -0.004 (and an entry_price like ...5343643...) reproduces F11; third parties filling part of an order change the numbers, so retry if the fills differ")


if __name__ == "__main__":
    fn = globals().get(sys.argv[1] if len(sys.argv) > 1 else "")
    if not fn or not callable(fn) or sys.argv[1] not in ("f01", "f02", "f03", "f04", "f05", "f07", "f11", "f14"):
        raise SystemExit(__doc__)
    fn()
