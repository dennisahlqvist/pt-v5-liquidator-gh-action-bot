---
name: recalculate-min-profit-threshold
description: Recalculate MIN_PROFIT_THRESHOLD_USD for the PoolTogether v5 liquidator GitHub Actions workflows from the relayer's own gas and profits. Use when asked to set, retune, justify, or review the minimum liquidation profit floor for Optimism, Base, Arbitrum, Gnosis, Ethereum, Scroll, World, or any other chain workflow in this repo.
---

# Recalculate MIN_PROFIT_THRESHOLD_USD

Set one number per chain workflow. Change only that env literal. Leave liquidation logic, runners, and reward claiming alone. Branch from current `main`. If several chains are in scope, put them in one PR. Do not retune a chain whose floor was just set with this method unless new liquidation history or a gas regime change exists.

The threshold is extra dollars required **after** the library subtracts its gas estimate. It is not the gas budget.

## Where the value lives

Each file `.github/workflows/cron.<chain>-mainnet.yml` sets a workflow env literal:

```yaml
env:
  CHAIN_ID: <id>
  MIN_PROFIT_THRESHOLD_USD: <number>
```

That is the value the bot reads. It is not a repository variable or secret. Do not put keys in the repo. `index.ts` does `Number(envVars.MIN_PROFIT_THRESHOLD_USD)` and passes `minProfitThresholdUsd` into `runLiquidator`.

Library package: `@generationsoftware/pt-v5-autotasks-library` (lockfile version; read `node_modules` or `npm pack` that version). Do not guess from an older copy.

- `dist/utils/loadEnvVars.js` requires `process.env.MIN_PROFIT_THRESHOLD_USD` and keeps it as a string.
- `dist/liquidator.js` `calculateSwapExactAmountOutProfit`: `netProfitUsd = grossProfitUsd - avgFeeUsd`, then `profitable = netProfitUsd > minProfitThresholdUsd`.
- `calculateUniV2WethFlashSwapProfit`: `netProfitUsd = wethOutUsd - avgFeeUsd`, same comparison.
- `dist/utils/getUsd.js` `getFeesUsd`: `gasPrice * estimatedGasLimit`, plus `getL1GasFee`.
- `getL1GasFee` calls the OP-stack oracle `0x420000000000000000000000000000000000000F` `getL1Fee(bytes)` **only** for chain ids 10 and 11155420. Every other chain gets `0`, including Base, World, and Scroll, which still charge an L1 data fee.
- `CHAIN_GAS_PRICE_MULTIPLIERS` in `dist/constants/multipliers.js` is 0.15 for Arbitrum Sepolia only. Mainnet chains use 1.

So on Optimism the estimate already includes L1. On Base, World, and Scroll the threshold must cover the L1 fee the library never subtracts. On Arbitrum the receipt's `gasUsed * effectiveGasPrice` already includes L1 (no `l1Fee` field). On Ethereum and Gnosis there is no separate L1 data fee; the threshold is the cushion against the spot `eth_gasPrice` being far below the block the tx lands in.

`LIQUIDATOR_GAS_LIMIT` in `liquidator.js` is 1,200,000. That is the gas limit submitted for a direct swap. The fee paid, and the fee the profit check estimates, is gas **used**. Past liquidations on Base and Arbitrum used about 340k–450k gas.

## Do not waste calls on these

These failed or were too expensive. Skip them.

- Blockscout, Basescan, Arbiscan, and Gnosisscan from a datacenter IP: Cloudflare 403. Etherscan API v2 wants a paid key on these chains.
- HyperSync `/query`: needs an Envio token. `/height` being public does not mean the query is.
- PublicNode archive logs and historical nonce: 403 asking for a personal token. Recent `eth_blockNumber` still works.
- `eth_getLogs` across history: free providers cap the range at 50 to 50,000 blocks. Tenderly allows 1,000 blocks without a key. Do not scan logs to find the relayer.
- Two Tenderly history scans at once: HTTP 429. One chain at a time.

Optimism explorer `https://explorer.optimism.io/api/v2/addresses/<addr>/transactions` did work and is optional. The nonce search below works on every chain that has archive state.

## 1. Confirm the relayer

Same private key means the same address on every EVM chain. Read it from an Actions log, not from a secret. In the "Run bot" log:

```text
setting recipient to relayer address: 0x...
```

As of Dec 2026 that address was `0xebF14BFEcBa9647e7B365DBf6DF30FC3a5F4BaAc`. If a newer log prints a different address, use the newer one and edit `RELAYER` in `find_liquidations.py`. GitHub's retained runs may only be a few failed cron jobs. The chain history is the record of successful liquidations.

Workflows use `on: push` with no branch filter. If they are enabled, a push runs the bot against mainnet secrets. Do not enable them to collect data.

## 2. Pull numbers

Script: [find_liquidations.py](find_liquidations.py). Python 3.9+, stdlib only. Run it from this directory.

```bash
python3 find_liquidations.py history base
python3 find_liquidations.py live scroll
python3 find_liquidations.py history gnosis --price 1
```

`history` is the path to use whenever nonce is non-zero. It:

1. Reads CoinGecko `simple/price` (`ethereum` or `xdai`) unless `--price` is set.
2. Coarse-samples `eth_getTransactionCount` from genesis to head (about 30–40 archive calls).
3. Binary-searches the block of every nonce with batched `eth_getTransactionCount` (batch 20, 0.25s pause, backoff on 429).
4. Loads those blocks with `eth_getBlockByNumber` and keeps txs from the relayer.
5. Loads receipts only for `swapExactAmountOut` (`0x1820b47f`) and `flashSwapExactAmountOut` (`0x4a520ac8`).
6. Prints full-fee USD min / p50 / p90 / p99 / max, the L1 slice, and pure wrapped-native profits.

Fee wei is `gasUsed * effectiveGasPrice + l1Fee` (0 when the field is absent). USD is that wei times today's native price, not the price on the day of the tx. Pure profit is a successful liquidation whose only non-zero token delta for the relayer is the chain's wrapped native (WETH, or WXDAI on Gnosis), minus the fee. Prize-token swaps will not show up there. If every swap moved another token, say so and use the fact that a sent tx cleared whatever floor was configured on that date (`git log -p` on the workflow file).

`live` is the path when nonce is 0, and the cross-check when history exists. It prints `eth_gasPrice`, up to 1,024 blocks of `eth_feeHistory` (typical, 99th percentile, and worst block at 350k / 500k / 800k / 1.2M gas), and for OP-stack chains `getL1Fee` (`0x49948e0e`) on the calldata of Optimism tx `0x5fcd77417000d4993e8fcae7d7d2d3fc385dfad5a07d46217dfc9dee18351919`. Scroll's oracle has returned empty `0x`; the script then samples other users' recent receipts and labels them as not this relayer.

RPCs wired in the script (archive nonce, no key, Dec 2026):

| Chain | RPC | Wrapped native |
| --- | --- | --- |
| Optimism | `https://mainnet.optimism.io` | `0x4200…0006` |
| Base | `https://base.gateway.tenderly.co` | `0x4200…0006` |
| Arbitrum | `https://arbitrum.gateway.tenderly.co` | `0x82aF49447D8a07e3bd95BD0d56f35241523fBab1` |
| Gnosis | `https://rpc.gnosischain.com` | WXDAI `0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d` |
| Ethereum | `https://ethereum.publicnode.com` | `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` |
| Scroll | `https://rpc.scroll.io` | `0x5300000000000000000000000000000000000004` |
| World | `https://worldchain-mainnet.g.alchemy.com/public` | `0x4200…0006` |

If a host starts returning 429 or "historical state not available", swap that one URL. Do not fall back to a log scan.

## 3. Pick the number

Apply this in order. Round to a clean dollar figure (`0.05`, `0.07`, `0.14`, `0.5`, `90`), not a long decimal.

1. **Profit cap.** If pure wrapped-native profits exist, the new floor must sit under the minimum of those profits at today's price. A floor above that minimum throws away trades this relayer has already been paid to do.
2. **Fee floor.** The new floor must clear the fee-estimate miss the library can make:
   - Optimism: L1 is already in `avgFeeUsd`. A floor around 3× the max full fee worked while still under the repriced median profit.
   - Base and any chain whose L1 slice is tiny next to L2: set the floor just above the max full fee this relayer paid, when rule 1 allows it.
   - Arbitrum: L1 is inside the gas fee. If many recent swaps already cleared the current floor and that floor is about 2× the p99 fee, keep it.
   - Base, World, Scroll: add the omitted L1. A floor of about 20× the live full cost (L2 at `eth_gasPrice` plus `getL1Fee` or the receipt `l1Fee`) covers that omission and skips a one-cent trade.
3. **No history.** Do not copy another chain's number.
   - Cheap L2 with no outgoing txs (Scroll, World as of Dec 2026): use the 20× live full-cost rule. Do not treat a stranger's high-priority tip as the bot's gas price.
   - Ethereum: read a 1,024-block `eth_feeHistory`. Spot gas can be a few cents while the worst block in that window prices 800k gas above $100. Keep a floor that covers roughly a 350k–500k liquidation at that worst price. `$90` did that in Dec 2026 and was raised from `$40` in Dec 2024 for this reason.
   - Gnosis: normal 99th-percentile gas is about $0.001, but a single recent block has priced 500k gas around $1.50 and 800k around $2.40 because the tip spiked to ~3,000 gwei. `$0.50` is the cushion for normal gas. Raising it to cover that one block would demand about $2 on a chain where this relayer has never completed a liquidation. Keep `$0.50` and name the block as the uncovered tail.
4. **Keep the current literal** when it already satisfies the rules. Say why. Do not churn a number that the bot has been clearing.

`claimPrizes` (`0x499e3a1d`) is not a liquidation. Do not mix its gas into the liquidation fee distribution.

## 4. PR

One PR from `main`. Diff is only `MIN_PROFIT_THRESHOLD_USD` lines for the chains in scope.

Description, in this order:

1. One sentence on how the library compares the number, and that L1 is subtracted only on Optimism.
2. Native token price, source, and date. Relayer address.
3. A table with one row per chain in scope: chain, old value, new value, one line of why. Unchanged rows stay in the table.
4. A short subsection per chain: nonce or tx count, fee min/p50/p90/p99/max or the live-gas equivalent, profit sample if any, and the chain-specific caveat (omitted L1, Arbitrum folded L1, Ethereum spike, Gnosis one-block tip).

No private keys, RPC URLs that embed keys, or Actions log excerpts that contain them.
