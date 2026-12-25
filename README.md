# hopperpay

Non-custodial Solana payroll and treasury dispersion router built on MultiHopper API v1 and v2. Compiles large recipient CSV/JSON manifests into `<= 20`-destination Token-2022 dispersion routes, keeping recipient wallets out of public hop lists while cutting redundant hop and wallet-screening overhead.

Live web workstation: <https://devtino2605.github.io/hopperpay/>

## Why batch dispersion matters

Paying 25 to 500+ contributors directly from a DAO or team treasury links every recipient to the treasury on public explorers. Routing 25 separate 1-to-1 MultiHopper transfers solves linkability but multiplies intermediate relay hop fees (`0.002 SOL/hop`) and mandatory payer compliance checks (`$0.04/transfer`) 25 times.

`hopperpay` packs recipients into minimal `<= 20`-wallet MultiHopper dispersion routes (`destinations: [{ wallet, amountRaw }]`):
- Strict integer conservation (`Decimal` to `amountRaw` in Python, `BigInt` in browser JS) with zero rounding drift.
- Duplicate recipient addresses are automatically isolated into subsequent batches so each route satisfies MultiHopper's unique-destination constraint.
- Deterministic `externalId` idempotency keys per batch prevent accidental double-funding on retries.
- Supports both **API v1** (self-custody ordered bundle signing) and **API v2** (single deposit address for Squads v4 multisigs and institutional custody with zero custom program signing).

## Benchmark (25 recipients, 7,875 USDC, 5 hops)

Reproduced from `examples/dao_payroll_25_contributors.csv` against MultiHopper's on-chain fee schedule (`SOL = $62.00`):

| Metric | 25 Single Routes | HopperPay (`2` Batches: `20 + 5`) | Delta |
| :--- | ---: | ---: | ---: |
| On-chain routes deployed | `25` | `2` | `-92.00%` |
| Total payout volume | `7,875.00 USDC` | `7,875.00 USDC` | `0` drift |
| SOL hop + screening + tx overhead | `0.151611 SOL` | `0.037706 SOL` | `-0.113904 SOL (-75.13%)` |
| Protocol fee (50 bps) | `39.3750 USDC` | `39.3750 USDC` | unchanged |
| Integrator share (25 bps) | `19.6875 USDC` | `19.6875 USDC` | settled on-chain |

## Quickstart

Requires Python 3.10+ (standard library only, no third-party runtime packages).

```bash
# Run the test suite
python -m unittest discover -s tests -v

# Compile a 25-recipient CSV into <=20-wallet dispersion batches
python -m hopperpay.sdk plan --csv examples/dao_payroll_25_contributors.csv --hops 5

# Start the local workstation & non-custodial proxy on 127.0.0.1:8788
python -m hopperpay.server
```

## Architecture

### Mode A: MultiHopper API v1 (`hopperpay.sdk.deploy_batch_resumable`)
Executes MultiHopper's required broadcast sequence with state recovery:
1. `POST /api/v1/transfers` and `POST /api/v1/transfers/{id}/prepare`
2. Sign and confirm `keeperFundingTx`, then call intermediate `POST /confirm-broadcast` (`routeInitSignatures: []`)
3. Sign and confirm `routeInitTxs`, `orchestratorInitTx`, `sessionInitTxs`, and `dispersionInitTxs`
4. Final `POST /confirm-broadcast` with automatic handling for `MH_040` (expired quote re-estimation), `MH_035` (idempotency conflict guard), and `MH_041` (blockhash refresh via `/prepare`)

### Mode B: MultiHopper API v2 (`POST /api/v2/solana/transfers`)
Generates a single deposit invoice (`payment.address`, `payment.amount`, `payment.solAmount`, `payment.payBy`) with a mandatory `refundWallet`. Designed for Squads multisig vaults or custody desks that can execute standard SPL/SOL transfers without signing custom transaction bundles.

### Webhooks (`hopperpay.sdk.verify_webhook_hmac`)
Constant-time `HMAC-SHA256` verification over raw request bodies for transfer lifecycle callbacks.

## Repository layout

- `hopperpay/sdk.py` - Python SDK and CLI (`MultiHopperClient`, batch planner, fee simulator, v1 bundle deployer, HMAC verifier)
- `hopperpay/server.py` - Optional localhost HTTP server and API proxy (`127.0.0.1:8788`)
- `docs/index.html` / `web/index.html` - Standalone browser workstation (32-byte Base58 validation, interactive ledger, dynamic SVG route graph, Squads CSV & CLI manifest exports)
- `tests/test_hopperpay.py` - Unit tests for fee math, 53-wallet batching, duplicate isolation, `MH_040`/`MH_041` recovery, v2 invoices, and webhook signatures
- `examples/dao_payroll_25_contributors.csv` - 25-recipient sample payroll (`7,875.00 USDC`)

## License

MIT
