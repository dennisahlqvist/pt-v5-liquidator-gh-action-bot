#!/usr/bin/env python3
"""Pull this liquidator relayer's history, or live gas when it has none.

No API keys and no third-party packages. Run one chain at a time.
Tenderly returns 429 if two history scans run together.

  python3 find_liquidations.py history base
  python3 find_liquidations.py live scroll
  python3 find_liquidations.py history gnosis --price 1
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

# Public relayer. Confirm it still matches the Actions log line
# "setting recipient to relayer address" before trusting a new fork.
RELAYER = "0xebF14BFEcBa9647e7B365DBf6DF30FC3a5F4BaAc"
RELAYER_L = RELAYER.lower()

# swapExactAmountOut(address,address,uint256,uint256,uint256)
# flashSwapExactAmountOut(address,address,uint256,uint256)
LIQUIDATIONS = {
    "1820b47f": "swapExactAmountOut",
    "4a520ac8": "flashSwapExactAmountOut",
}
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
# getL1Fee(bytes) on the OP-stack gas oracle.
GET_L1_FEE = "0x49948e0e"
ORACLE = "0x420000000000000000000000000000000000000F"
# Real Optimism liquidation calldata, used only to size an L1 fee quote.
SAMPLE_TX = "0x5fcd77417000d4993e8fcae7d7d2d3fc385dfad5a07d46217dfc9dee18351919"
SAMPLE_RPC = "https://mainnet.optimism.io"

# Archive nonce lookups that worked without a key in Dec 2026.
# PublicNode archive and Blockscout/Etherscan on these chains did not.
CHAINS = {
    "optimism": {
        "rpc": "https://mainnet.optimism.io",
        "wrapped": "0x4200000000000000000000000000000000000006",
        "native": "ETH",
        "coingecko": "ethereum",
        "l1_oracle": True,
        "parts": 40,
    },
    "base": {
        "rpc": "https://base.gateway.tenderly.co",
        "wrapped": "0x4200000000000000000000000000000000000006",
        "native": "ETH",
        "coingecko": "ethereum",
        "l1_oracle": True,
        "parts": 40,
    },
    "arbitrum": {
        "rpc": "https://arbitrum.gateway.tenderly.co",
        "wrapped": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
        "native": "ETH",
        "coingecko": "ethereum",
        "l1_oracle": False,
        "parts": 40,
    },
    "gnosis": {
        "rpc": "https://rpc.gnosischain.com",
        "wrapped": "0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d",
        "native": "XDAI",
        "coingecko": "xdai",
        "l1_oracle": False,
        "parts": 30,
    },
    "ethereum": {
        "rpc": "https://ethereum.publicnode.com",
        "wrapped": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        "native": "ETH",
        "coingecko": "ethereum",
        "l1_oracle": False,
        "parts": 40,
    },
    "scroll": {
        "rpc": "https://rpc.scroll.io",
        "wrapped": "0x5300000000000000000000000000000000000004",
        "native": "ETH",
        "coingecko": "ethereum",
        "l1_oracle": True,
        "parts": 40,
    },
    "world": {
        "rpc": "https://worldchain-mainnet.g.alchemy.com/public",
        "wrapped": "0x4200000000000000000000000000000000000006",
        "native": "ETH",
        "coingecko": "ethereum",
        "l1_oracle": True,
        "parts": 40,
    },
}


def post(url, payload, timeout=60, retries=8):
    data = json.dumps(payload).encode()
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers={"content-type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.load(response)
        except Exception as exc:  # noqa: BLE001 - retry any transport or HTTP error
            last = exc
            time.sleep(min(15, 0.6 * (2**i)))
    raise RuntimeError(f"{url} failed: {last}")


def rpc(url, method, params, timeout=60):
    body = post(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout)
    if "error" in body:
        raise RuntimeError(body["error"])
    return body["result"]


def batch_counts(url, blocks, batch=20):
    out = {}
    ordered = list(dict.fromkeys(blocks))
    for start in range(0, len(ordered), batch):
        chunk = ordered[start : start + batch]
        payload = [
            {
                "jsonrpc": "2.0",
                "id": block,
                "method": "eth_getTransactionCount",
                "params": [RELAYER, hex(block)],
            }
            for block in chunk
        ]
        result = post(url, payload)
        if isinstance(result, dict):
            raise RuntimeError(result.get("error") or result)
        for item in result:
            if "error" in item:
                raise RuntimeError(item["error"])
            out[item["id"]] = int(item["result"], 16)
        time.sleep(0.25)
    return out


def price_usd(coingecko_id):
    url = (
        "https://api.coingecko.com/api/v3/simple/price?ids="
        + coingecko_id
        + "&vs_currencies=usd"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as response:
        body = json.load(response)
    return float(body[coingecko_id]["usd"])


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((len(ordered) - 1) * p)))
    return ordered[index]


def coarse_samples(url, parts):
    latest = int(rpc(url, "eth_blockNumber", []), 16)
    nonce = int(rpc(url, "eth_getTransactionCount", [RELAYER, "latest"]), 16)
    print(f"latest block {latest} nonce {nonce}")
    if nonce == 0:
        return latest, nonce, []
    step = max(latest // parts, 1)
    blocks = list(range(0, latest, step)) + [latest]
    counts = batch_counts(url, blocks)
    samples = sorted((block, counts[block]) for block in blocks)
    print("coarse nonce samples (block, nonce, delta):")
    previous = None
    for block, count in samples:
        delta = None if previous is None else count - previous
        if previous is None or delta:
            print(f"  {block:>12} {count:>6} {delta}")
        previous = count
    return latest, nonce, samples


def find_tx_blocks(url, samples, final_nonce):
    bounds = {}
    for nonce in range(final_nonce):
        low = samples[0][0]
        high = samples[-1][0]
        for block, count in samples:
            if count <= nonce:
                low = block
            if count > nonce:
                high = block
                break
        bounds[nonce] = [low, high]
    guard = 0
    while True:
        pending = [nonce for nonce, (low, high) in bounds.items() if low < high]
        if not pending:
            break
        guard += 1
        if guard > 48:
            raise RuntimeError("nonce binary search did not converge")
        mids = {nonce: (bounds[nonce][0] + bounds[nonce][1]) // 2 for nonce in pending}
        counts = batch_counts(url, list(mids.values()))
        for nonce, mid in mids.items():
            if counts[mid] > nonce:
                bounds[nonce][1] = mid
            else:
                bounds[nonce][0] = mid + 1
        print(f"  binary search round {guard} unresolved {len(pending)}")
    return {nonce: bounds[nonce][0] for nonce in range(final_nonce)}


def fetch_relayer_txs(url, blocks):
    numbers = sorted(set(blocks))
    found = []
    print(f"fetching {len(numbers)} blocks")
    for start in range(0, len(numbers), 4):
        chunk = numbers[start : start + 4]
        payload = [
            {
                "jsonrpc": "2.0",
                "id": block,
                "method": "eth_getBlockByNumber",
                "params": [hex(block), True],
            }
            for block in chunk
        ]
        result = post(url, payload, timeout=90)
        for item in result:
            block = item.get("result")
            if not block:
                print("  missing block", item.get("id"), item.get("error"))
                continue
            timestamp = int(block["timestamp"], 16)
            for tx in block["transactions"]:
                if (tx.get("from") or "").lower() != RELAYER_L:
                    continue
                data = tx.get("input") or "0x"
                selector = data[2:10] if len(data) >= 10 else ""
                found.append(
                    {
                        "hash": tx["hash"],
                        "nonce": int(tx["nonce"], 16),
                        "block": int(block["number"], 16),
                        "timestamp": timestamp,
                        "to": tx.get("to") or "",
                        "selector": selector,
                        "method": LIQUIDATIONS.get(selector, selector or "unknown"),
                    }
                )
        time.sleep(0.2)
    return found


def fetch_receipts(url, hashes):
    out = {}
    for start in range(0, len(hashes), 15):
        chunk = hashes[start : start + 15]
        payload = [
            {"jsonrpc": "2.0", "id": tx_hash, "method": "eth_getTransactionReceipt", "params": [tx_hash]}
            for tx_hash in chunk
        ]
        result = post(url, payload, timeout=90)
        for item in result:
            receipt = item.get("result")
            if not receipt:
                continue
            gas_used = int(receipt["gasUsed"], 16)
            price = int(receipt.get("effectiveGasPrice") or "0x0", 16)
            l1 = receipt.get("l1Fee")
            l1_wei = int(l1, 16) if isinstance(l1, str) and l1 not in ("0x", "0x0") else 0
            out[item["id"]] = {
                "status": int(receipt["status"], 16),
                "gasUsed": gas_used,
                "l2Fee": gas_used * price,
                "l1Fee": l1_wei,
                "logs": receipt.get("logs") or [],
            }
        time.sleep(0.2)
    return out


def wrapped_net(logs, wrapped):
    net = 0
    others = Counter()
    wrapped_l = wrapped.lower()
    for log in logs:
        topics = log.get("topics") or []
        if not topics or topics[0] != TRANSFER or len(topics) < 3:
            continue
        token = (log.get("address") or "").lower()
        sender = "0x" + topics[1][-40:]
        receiver = "0x" + topics[2][-40:]
        amount = int(log["data"], 16) if log.get("data") not in (None, "0x") else 0
        sign = 1 if receiver.lower() == RELAYER_L else -1 if sender.lower() == RELAYER_L else 0
        if sign == 0:
            continue
        if token == wrapped_l:
            net += sign * amount
        else:
            others[token] += sign
    other_tokens = sum(1 for value in others.values() if value)
    return net, other_tokens


def report_history(chain, txs, receipts, wrapped, usd):
    methods = Counter(tx["method"] for tx in txs)
    print("methods", methods.most_common(12))
    rows = []
    for tx in txs:
        receipt = receipts.get(tx["hash"])
        if not receipt or receipt["status"] != 1:
            continue
        if tx["method"] not in LIQUIDATIONS.values():
            continue
        fee = receipt["l2Fee"] + receipt["l1Fee"]
        net, other_tokens = wrapped_net(receipt["logs"], wrapped)
        rows.append({**tx, "fee": fee, "l2": receipt["l2Fee"], "l1": receipt["l1Fee"], "net": net, "others": other_tokens, "gasUsed": receipt["gasUsed"]})
    print(f"successful liquidations {len(rows)} of {len(txs)} outgoing txs")
    if not rows:
        print("no successful swapExactAmountOut or flashSwapExactAmountOut; use live gas")
        return
    def usd_of(wei_values):
        return [wei / 1e18 * usd for wei in wei_values]
    fees = usd_of([row["fee"] for row in rows])
    l1s = usd_of([row["l1"] for row in rows])
    print(
        f"full fee USD n={len(fees)} min {min(fees):.6f} p50 {percentile(fees, 0.5):.6f} "
        f"p90 {percentile(fees, 0.9):.6f} p99 {percentile(fees, 0.99):.6f} max {max(fees):.6f}"
    )
    print(
        f"L1-only USD p50 {percentile(l1s, 0.5):.6f} p90 {percentile(l1s, 0.9):.6f} max {max(l1s):.6f} "
        "(0 means the receipt had no l1Fee; Arbitrum folds L1 into gas)"
    )
    pure = [row for row in rows if row["net"] > 0 and row["others"] == 0]
    profits = [(row["net"] - row["fee"]) / 1e18 * usd for row in pure]
    print(f"pure wrapped-native profits {len(pure)}")
    if profits:
        print(
            f"profit USD min {min(profits):.4f} p50 {percentile(profits, 0.5):.4f} "
            f"p90 {percentile(profits, 0.9):.4f} max {max(profits):.4f}"
        )
    print(f"chain {chain} price ${usd}")


def sample_calldata():
    tx = rpc(SAMPLE_RPC, "eth_getTransactionByHash", [SAMPLE_TX])
    return tx["input"]


def encode_get_l1_fee(calldata):
    raw = calldata[2:]
    length = len(raw) // 2
    pad = (64 - (len(raw) % 64)) % 64
    arg = hex(0x20)[2:].zfill(64) + hex(length)[2:].zfill(64) + raw + ("0" * pad)
    return GET_L1_FEE + arg


def quote_l1(url, calldata):
    try:
        result = rpc(url, "eth_call", [{"to": ORACLE, "data": encode_get_l1_fee(calldata)}, "latest"])
    except Exception as exc:  # noqa: BLE001
        print("getL1Fee error", exc)
        return None
    if not isinstance(result, str) or result in ("0x", "0x0"):
        print("getL1Fee returned empty; fall back to recent receipts")
        return None
    return int(result, 16)


def recent_l1_from_others(url, usd, lookback=60):
    latest = int(rpc(url, "eth_blockNumber", []), 16)
    samples = []
    for block_number in range(latest, max(0, latest - lookback), -1):
        block = rpc(url, "eth_getBlockByNumber", [hex(block_number), True])
        for tx in block.get("transactions") or []:
            if not tx.get("to"):
                continue
            receipt = rpc(url, "eth_getTransactionReceipt", [tx["hash"]])
            l1 = receipt.get("l1Fee")
            if not isinstance(l1, str) or l1 in ("0x", "0x0"):
                continue
            gas = int(receipt["gasUsed"], 16)
            price = int(receipt.get("effectiveGasPrice") or "0x0", 16)
            l1_wei = int(l1, 16)
            samples.append((gas, gas * price, l1_wei))
            if len(samples) >= 8:
                break
        if len(samples) >= 8:
            break
    print(f"recent other-user receipts with l1Fee: {len(samples)} (not this relayer)")
    for gas, l2, l1 in samples:
        print(f"  gas {gas} l2 ${l2 / 1e18 * usd:.5f} l1 ${l1 / 1e18 * usd:.5f}")


def report_live(chain, cfg, usd):
    url = cfg["rpc"]
    gas_price = int(rpc(url, "eth_gasPrice", []), 16)
    print(f"{chain} gasPrice {gas_price} wei ({gas_price / 1e9:.6f} gwei) native ${usd}")
    window = 1024
    try:
        history = rpc(url, "eth_feeHistory", [window, "latest", [50, 99]])
    except Exception as exc:  # noqa: BLE001
        print("feeHistory 1024 failed, trying 100:", exc)
        history = rpc(url, "eth_feeHistory", [100, "latest", [50, 99]])
    rewards = history.get("reward") or []
    bases = [int(value, 16) for value in history.get("baseFeePerGas") or []]
    if rewards and len(rewards[0]) >= 2:
        bases = bases[: len(rewards)]
        typical = sorted(b + int(r[0], 16) for b, r in zip(bases, rewards))
        high = sorted(b + int(r[1], 16) for b, r in zip(bases, rewards))
        print(f"feeHistory blocks {len(rewards)}")
        for gas in (350_000, 500_000, 800_000, 1_200_000):
            print(
                f"  {gas} gas typical ${typical[len(typical) // 2] * gas / 1e18 * usd:.4f} "
                f"p99 ${high[len(high) // 2] * gas / 1e18 * usd:.4f} "
                f"worst ${high[-1] * gas / 1e18 * usd:.4f}"
            )
    l1 = None
    if cfg["l1_oracle"]:
        l1 = quote_l1(url, sample_calldata())
        if l1 is None:
            recent_l1_from_others(url, usd)
        else:
            print(f"getL1Fee on sample liquidation calldata {l1} wei = ${l1 / 1e18 * usd:.6f}")
            print("library subtracts this L1 fee only on Optimism, not on this chain" if chain != "optimism" else "library subtracts this L1 fee")
    for gas in (350_000, 800_000):
        l2 = gas_price * gas
        extra = l1 or 0
        print(f"spot L2 {gas} gas ${l2 / 1e18 * usd:.4f}; plus sample L1 ${ (l2 + extra) / 1e18 * usd:.4f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("history", "live"))
    parser.add_argument("chain", choices=sorted(CHAINS))
    parser.add_argument("--price", type=float, default=0, help="USD per native token; default is CoinGecko")
    args = parser.parse_args()
    cfg = CHAINS[args.chain]
    usd = args.price if args.price > 0 else price_usd(cfg["coingecko"])
    print(f"{cfg['native']} ${usd} via {'--price' if args.price > 0 else 'coingecko:' + cfg['coingecko']}")
    if args.mode == "live":
        report_live(args.chain, cfg, usd)
        return
    _latest, nonce, samples = coarse_samples(cfg["rpc"], cfg["parts"])
    if nonce == 0:
        print("nonce 0: no outgoing history. Run live instead.")
        return
    blocks = find_tx_blocks(cfg["rpc"], samples, nonce)
    txs = fetch_relayer_txs(cfg["rpc"], blocks.values())
    liquidations = [tx["hash"] for tx in txs if tx["method"] in LIQUIDATIONS.values()]
    receipts = fetch_receipts(cfg["rpc"], liquidations)
    report_history(args.chain, txs, receipts, cfg["wrapped"], usd)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
