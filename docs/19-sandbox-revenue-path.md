# Sandbox revenue path

> Last updated: 2026-11-30. Sources: [`fee-model.md`](fee-model.md), [`README.md`](../README.md), `provider-agent/agent.py`, `chain/x/escrow/keeper/fees.go`.
> Sandbox phase: payouts, swaps and USDC are real, the network is pre-audit. Only use amounts you can afford to lose.

Abakos charges **no gas** (L1 is zero-fee). Revenue to the protocol comes only from a cut on real usage. Four streams:

| # | Stream | Protocol take | Split stakers / treasury / burn | Status |
|---|--------|---------------|---------------------------------|--------|
| 1 | Idle-mining buyback | 12% | 4 / 4 / 4 (host keeps 88%) | live, enforced in `provider-agent/agent.py` (`SPLIT`) |
| 2 | Console / Marketplace leases | 3% | 1 / 1 / 1 (provider keeps 97%) | live since 2026-07-24, enforced on-chain (`chain/x/escrow/keeper/fees.go`) |
| 3 | DEX swap fee (ABA/USDC) | 0.30% per swap: 0.25% LPs, 0.05% protocol | protocol slice 1/3 / 1/3 / 1/3 | live since 2026-07-25 (`dex_fee_tick()`) |
| 4 | Chat / API usage | 12% | 4 / 4 / 4 | **not built**, spec only |

## Path 1: mining (the main live path)
Idle CPU/GPU mines on the unMineable pool -> pool payout (ATOM/POL) -> Skip API swap + CCTP -> USDC on Noble -> IBC to Abakos -> on-chain ABA buyback on the DEX -> split 88% host / 4% stakers / 4% treasury / 4% burn address.
Inflow is counted once per bridged USDC amount; swaps are batched (minimum 0.05 USDC).

## Path 2: compute rentals
Tenant deposits `uaba` in escrow; each lease payout is split 97% provider / 1% fee_collector (to stakers next block) / 1% treasury / 1% burn. Deposit refunds are exempt.

## Path 3: DEX
Uniswap-v2 fork, factory `feeTo` points to the agent wallet. Each epoch the agent redeems the accrued fee-LP and splits it in thirds.

## What this means for the operator
- The only operator-controlled share is the **treasury** (4% mining, 1% rentals, 1/3 of the 0.05% DEX slice). Stakers and burn are not income for the operator.
- Mining revenue is small on ordinary PCs; there is no yield promise and no airdrop.
- Chat/API revenue does not exist yet.

## Known gaps (to keep copy honest)
- Burn is a send to an unspendable address, not a supply-reducing burn (mainnet TODO). Treasury/burn addresses are code constants on the sandbox; mainnet should use gov params.
- The module docstring at the top of `provider-agent/agent.py` still describes the old Kryptex/USDT-on-BSC flow, while README/fee-model describe unMineable -> USDC over IBC. The code default `ABA_USDT_SOURCE` is still `kryptex-bsc`, but the live `abakos-agent.service` on the validator sets `ABA_USDT_SOURCE=ibc` (checked 2026-11-30, service active since 2026-11-26), so the IBC/USDC path described above is the active one.
- Console wallet-connect bug (see [`18-sandbox-status-and-next-steps.md`](18-sandbox-status-and-next-steps.md)) blocks rental revenue from the Console UI until fixed.
