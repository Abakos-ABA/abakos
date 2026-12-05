#!/usr/bin/env python3
"""Abakos Provider Agent (sandbox MVP).

Demonstrates the Abakos differentiator end-to-end against the live sandbox chain:

  1. Rent-first scheduler  - serve Console rentals/jobs first; only *idle* GPU/CPU
     capacity is used for mining (sandbox has no rentals yet -> fully idle).
  2. Fixed Kryptex pools    - Monero (CPU / RandomX) + Pearl (GPU / PearlHash),
     both auto-exchanged to USDT by Kryptex. Monero priced from live stats
     (p2pool.observer + CoinGecko); Pearl from a configurable fallback.
  3. Idle mining            - accrue mining proceeds (USD) for the idle fleet
     (simulated: a real miner earns nothing meaningful on a VPS and would only
     obscure the on-chain flow, which is the part that matters here).
  4. Buyback -> ABA         - convert proceeds to ABA at the live Uniswap-v2
     WABA/USDT spot (eth_call token balances); falls back to ABA_PRICE_USD if RPC is down.
     Real USDT: Kryptex auto-exchanges mined value to USDT into our treasury on BSC;
     the agent watches that real balance (read-only) and sizes the ABA buyback to
     actual inflow. The zero-fee EVM swap medium is the drip-funded TEST-USDT (1:1
     mirror); the real USDT stays in the treasury (mainnet: bridge it).
  5. Split 88 / 4 / 4 / 4   - 88% host, 4% stakers (community/reward pool), 4%
     treasury, 4% burn (sent to an unspendable burn address). REAL on-chain
     transfers, visible in the explorer.
  6. Payout by shares       - each provider is paid in ABA proportional to the
     VERIFIED accepted shares the stratum proxy counted for its ABA address
     (/shares); self-reported hashrate is only a display/fallback. Shares cannot
     be faked, so the payout basis is trustless.

Everything on-chain is real; only the mining hashing itself is simulated. ABA has
real value and trades on the live DEX against real (Noble) USDC; this is still the
sandbox phase, so only risk what you can afford to lose. Serves JSON at
:8091/stats for the dashboard.

Sandbox buyback still pays from the genesis `liquidity` account (no private key
for an EVM swap wallet on the agent yet); the *price* is the live DEX quote
from the same Uniswap-v2 pool used by abakos.ai/dex. Staker share funds the
community pool. Mainnet would execute a real USDT->ABA swap and route staker
share via a protocol module.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --- config ---------------------------------------------------------------
HOME = os.environ.get("ABA_HOME", "/root/.abakos")
CHAIN_ID = os.environ.get("ABA_CHAIN_ID", "abakos-sandbox-1")
NODE = os.environ.get("ABA_NODE", "tcp://127.0.0.1:26657")
BIN = os.environ.get("ABA_BIN", "abakosd")
SOURCE_KEY = os.environ.get("ABA_SOURCE_KEY", "liquidity")   # buyback market source
HOST_KEY = os.environ.get("ABA_HOST_KEY", "host")            # simulated compute host
TREASURY_KEY = os.environ.get("ABA_TREASURY_KEY", "treasury")
PORT = int(os.environ.get("ABA_AGENT_PORT", "8091"))
STATE_PATH = os.environ.get("ABA_AGENT_STATE", "/opt/abakos-agent/state.json")

ABA_PRICE_USD = float(os.environ.get("ABA_PRICE_USD", "0.25"))  # fallback if DEX RPC down
EVM_RPC = os.environ.get("ABA_EVM_RPC", "http://127.0.0.1:8545")
# Uniswap-v2 WABA/USDC pool paired against the real Noble USDC (IBC erc20
# precompile). Canonical addresses live in dex/deployed-uniswap.json; the
# systemd unit on the validator overrides these via env anyway.
WABA = os.environ.get("ABA_WABA", "0x380Dc585E9437362821F55d6237090Db9BF67c73")
USDT = os.environ.get("ABA_USDT", os.environ.get("ABA_USDC", "0x4E46004562C46AB7EC0cC4C1ca14E9e20E2545B5"))
PAIR = os.environ.get("ABA_PAIR", "0x233cCefd6ea87a3987B13D948117Ec51957F960b")
ROUTER = os.environ.get("ABA_ROUTER", "0xAA6c934d3eaD6677C54F6B6e44777bE1653Bc306")
# keccak256("balanceOf(address)")[:4]
_SEL_BALANCE_OF = "0x70a08231"
DEX_PRICE_TTL = int(os.environ.get("ABA_DEX_PRICE_TTL", "30"))
NUM_GPUS = int(os.environ.get("ABA_NUM_GPUS", "12"))
NUM_CPUS = int(os.environ.get("ABA_NUM_CPUS", "6"))
EPOCH_SECONDS = int(os.environ.get("ABA_EPOCH_SECONDS", "60"))
FLUSH_EVERY = int(os.environ.get("ABA_FLUSH_EVERY", "5"))    # flush staker/treasury every N epochs
SIM_FLEET = os.environ.get("ABA_SIM_FLEET", "0") == "1"      # simulated demo fleet (off; real providers mine now)
ORACLE_TTL = int(os.environ.get("ABA_ORACLE_TTL", "300"))
_dex_price_cache = {"ts": 0.0, "price": ABA_PRICE_USD, "source": "fallback"}

# Payout attribution. "shares" (default) pays each provider by the VERIFIED accepted
# shares the stratum proxy counted for its ABA address -- self-reported hashrate can
# be faked, accepted shares cannot. "hashrate" falls back to the POST /report values.
PROXY_HTTP = os.environ.get("ABA_PROXY_HTTP", "http://127.0.0.1:8092").rstrip("/")
PAY_SOURCE = os.environ.get("ABA_PAY_SOURCE", "shares")     # "shares" | "hashrate"
PROXY_TTL = int(os.environ.get("ABA_PROXY_TTL", "20"))
_shares_cache = {"ts": 0.0, "data": None}

SPLIT_PERCENT = {"host": 88, "stakers": 4, "treasury": 4, "burn": 4}
SPLIT = {key: percent / 100 for key, percent in SPLIT_PERCENT.items()}
BURN_EVM = os.environ.get("ABA_BURN_EVM", "0x000000000000000000000000000000000000dEaD")  # de-facto burn (no key)
FEE = "0uaba"
GAS = "220000"

# Fixed upstream pools (unMineable): Monero (CPU / RandomX) + Pearl (GPU / PearlHash).
# We no longer profit-switch across many coins; the mined value auto-exchanges and
# is bridged to USDC (Noble -> IBC -> buyback wallet), and per-address attribution
# comes from our stratum proxy. Monero uses
# live network stats (p2pool.observer) + CoinGecko; Pearl (PRL) is a PoUW/AI coin
# (mining = matrix-multiply, a natural fit for a compute network) that is not on
# WhatToMine/CoinGecko, so it is priced from a configurable fallback.
CPU_HS = float(os.environ.get("ABA_XMR_HS", "12000"))        # RandomX (Monero) on a representative CPU
PRL_HS = float(os.environ.get("ABA_PRL_HS", "80000000"))     # PearlHash on a representative GPU (H/s)
PRL_PRICE_USD = float(os.environ.get("ABA_PRL_PRICE_USD", "0.42"))
PRL_USD_DAY = float(os.environ.get("ABA_PRL_USD_DAY", "0"))  # optional per-GPU/day revenue override
PRL_COINS_DAY = float(os.environ.get("ABA_PRL_COINS_DAY", "2.0"))  # est. PRL/day per GPU (display only)
CG_IDS = {"XMR": "monero"}
FALLBACK_PRICE = {"XMR": 330.0}
KRYPTEX_POOLS = {"XMR": "rx.unmineable.com:3333", "PRL": "pearlpow.unmineable.com:3333"}
_oracle_cache = {"ts": 0, "data": None}

_lock = threading.Lock()
_state = {
    "running": True,
    "started_at": datetime.now(timezone.utc).isoformat(),
    "epoch": 0,
    "epoch_seconds": EPOCH_SECONDS,
    "num_gpus": NUM_GPUS,
    "aba_price_usd": ABA_PRICE_USD,
    "aba_price_source": "fallback",
    "dex": {"pair": PAIR, "waba": WABA, "usdt": USDT, "router": ROUTER, "rpc": EVM_RPC},
    "buyback": {"enabled": False, "wallet": None, "mode": "cosmos-transfer"},
    "split": {"host_pct": 88, "stakers_pct": 4, "treasury_pct": 4, "burn_pct": 4},
    "rent_first": {"active_rentals": 0, "idle_fraction": 1.0},
    "payout_basis": {"source": "shares", "proxy": PROXY_HTTP, "window_total_shares": 0.0, "providers_paid": 0},
    "oracle": {},
    "totals": {"mined_usd": 0.0, "aba_bought": 0.0, "host_aba": 0.0, "stakers_aba": 0.0, "treasury_aba": 0.0, "burn_aba": 0.0, "usdt_inflow_test": 0.0, "real_usdt_distributed": 0.0},
    "pending": {"stakers_uaba": 0, "treasury_uaba": 0, "burn_uaba": 0},
    # BSC treasury inflow watch (kryptex-bsc mode). Persisted via save_state so
    # undistributed inflow survives restarts (the old in-RAM baseline did not).
    "bsc_watch": {"last_block": 0, "pending6": 0, "seen": []},
    # ibc-mode buyback inflow accounting: credited6 = cumulative bridged USDC
    # already counted as revenue; swapped6 = cumulative USDC spent on buyback
    # swaps. cumulative_inflow = live_balance + swapped6, so only genuinely new
    # USDC is ever distributed (no re-count of the standing balance).
    "ibc_watch": {"credited6": 0, "swapped6": 0},
    "addresses": {},
    "host": {"address": None, "balance_aba": None},
    "recent_payouts": [],
    "note": "Sandbox phase. ABA has real value and trades on the live DEX vs real USDC; only risk what you can afford to lose. Mining hashing is simulated; on-chain payouts are real. ABA price from live DEX.",
}


_providers = {}  # abakos1 address -> live real-miner report + cumulative ABA earned


def _now():
    return datetime.now(timezone.utc).isoformat()


def sh(args, timeout=45):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def key_addr(name):
    p = sh([BIN, "keys", "show", name, "-a", "--keyring-backend", "test", "--home", HOME])
    return p.stdout.strip() if p.returncode == 0 else None


def balance_uaba(addr):
    p = sh([BIN, "query", "bank", "balances", addr, "--node", NODE, "--output", "json"])
    if p.returncode != 0:
        return None
    try:
        bals = json.loads(p.stdout).get("balances", [])
        for b in bals:
            if b.get("denom") == "uaba":
                return int(b.get("amount", "0"))
        return 0
    except Exception:
        return None


def broadcast_and_wait(args, wait=40):
    """Broadcast (sync) then poll until committed so the account sequence advances."""
    p = sh(args)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or "tx failed").strip()[:300])
    try:
        out = json.loads(p.stdout)
    except Exception:
        raise RuntimeError("bad tx output: " + (p.stdout or "")[:200])
    if out.get("code", 0) not in (0, "0"):
        raise RuntimeError("checktx code %s: %s" % (out.get("code"), str(out.get("raw_log"))[:200]))
    txhash = out.get("txhash")
    deadline = time.time() + wait
    while time.time() < deadline:
        q = sh([BIN, "query", "tx", txhash, "--node", NODE, "--output", "json"])
        if q.returncode == 0:
            try:
                r = json.loads(q.stdout)
                return {"txhash": txhash, "height": r.get("height"), "code": r.get("code", 0)}
            except Exception:
                pass
        time.sleep(1.5)
    return {"txhash": txhash, "height": None, "code": None}


def send(from_key, to_addr, uaba):
    return broadcast_and_wait([
        BIN, "tx", "bank", "send", from_key, to_addr, "%duaba" % uaba,
        "--keyring-backend", "test", "--home", HOME, "--chain-id", CHAIN_ID,
        "--node", NODE, "--gas", GAS, "--fees", FEE, "-y",
        "--broadcast-mode", "sync", "--output", "json",
    ])


def fund_community_pool(from_key, uaba):
    return broadcast_and_wait([
        BIN, "tx", "distribution", "fund-community-pool", "%duaba" % uaba,
        "--from", from_key, "--keyring-backend", "test", "--home", HOME,
        "--chain-id", CHAIN_ID, "--node", NODE, "--gas", GAS, "--fees", FEE, "-y",
        "--broadcast-mode", "sync", "--output", "json",
    ])


def _rpc(method: str, params: list, timeout: int = 15):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        EVM_RPC, data=body,
        headers={"Content-Type": "application/json", "User-Agent": "abakos-agent"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.load(r)
    if resp.get("error"):
        raise RuntimeError(str(resp["error"])[:200])
    return resp.get("result")


def _eth_call(to_addr: str, data: str) -> str:
    result = _rpc("eth_call", [{"to": to_addr, "data": data}, "latest"], timeout=8)
    if not result or result == "0x":
        raise RuntimeError("empty eth_call result")
    return result


def _balance_of_data(holder: str) -> str:
    addr = holder.lower().removeprefix("0x").zfill(64)
    return _SEL_BALANCE_OF + addr


# --- EVM buyback signer (real USDT->ABA swap on the DEX) -------------------
# secp256k1 signing lives in the agent venv (eth-account/eth-abi). If those
# libraries or the buyback key are missing, BUYBACK stays disabled and payouts
# fall back to the cosmos bank send from the liquidity account.
BUYBACK_KEYFILE = os.environ.get("ABA_BUYBACK_KEYFILE", "/opt/abakos-agent/buyback.key")
MIN_SWAP_USDT = int(os.environ.get("ABA_MIN_SWAP_USDT", "50000"))   # 0.05 USDC (6-dec) floor: batch buybacks so tiny swaps do not flood the DEX/explorer. buyback_swap also hard-caps every swap to the live wallet balance.
SWAP_SLIPPAGE = float(os.environ.get("ABA_SWAP_SLIPPAGE", "0.02"))
SWAP_GAS = int(os.environ.get("ABA_SWAP_GAS", "300000"))
EVM_CHAIN_ID = int(os.environ.get("ABA_EVM_CHAIN_ID", "9721"))
_SEL_APPROVE = "0x095ea7b3"          # approve(address,uint256)
_SEL_ALLOWANCE = "0xdd62ed3e"        # allowance(address,address)
_SEL_SWAP_T4ETH = "0x18cbafe5"       # swapExactTokensForETH(uint256,uint256,address[],address,uint256)
_SEL_GET_AMOUNTS_OUT = "0xd06ca61f"  # getAmountsOut(uint256,address[])
_SEL_DRIP = "0x9f678cca"             # drip() -> mints 1000 test-USDT to the caller (sandbox faucet)
_B32CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_buyback = {"loaded": False, "acct": None, "address": None, "error": None}

# D4 - USDT inflow (sandbox). Kryptex auto-exchanges mined value to USDT into our
# treasury; on the sandbox we mirror that by keeping the buyback wallet solvent in
# TEST-USDT so the USDT->ABA buyback swaps never dry up. The test-USDT token exposes
# a public drip() faucet (1000 USDT), so no privileged owner key is needed. On
# mainnet this is real bridged USDT and the drip is disabled (ABA_USDT_DRIP=0).
USDT_DRIP = os.environ.get("ABA_USDT_DRIP", "1") == "1"
USDT_MIN_BAL = int(float(os.environ.get("ABA_USDT_MIN_BAL", "500")) * 1e6)   # top up below 500 USDT

# Payout value source. "kryptex-bsc" (default) sizes the ABA buyback to the REAL
# USDT that Kryptex auto-exchanges into our treasury on BSC: the agent watches the
# treasury's BEP20-USDT balance (read-only, no key) and distributes each new inflow
# to miners by their proxy shares. The swap medium on our zero-fee EVM stays the
# drip-funded test-USDT (1:1 mirror); the real USDT stays in the treasury (mainnet:
# bridge it). "oracle" falls back to the sandbox estimate (no real USDT needed).
USDT_SOURCE = os.environ.get("ABA_USDT_SOURCE", "kryptex-bsc")   # "kryptex-bsc" | "oracle"
BSC_RPC = os.environ.get("ABA_BSC_RPC", "https://bsc-dataseed.binance.org")
BSC_USDT = os.environ.get("ABA_BSC_USDT", "0x55d398326f99059fF775485246999027B3197955")  # BEP20 USDT (18-dec)
TREASURY_BSC = os.environ.get("ABA_TREASURY_BSC", "0x0BfFbd3F4cB218f0926218915adD810C6Be72dcB")
_usdt = {"balance": 0, "dripped_usdt": 0.0, "error": None}


def _load_buyback():
    if _buyback["loaded"]:
        return _buyback["acct"]
    _buyback["loaded"] = True
    try:
        from eth_account import Account  # noqa: PLC0415
        with open(BUYBACK_KEYFILE) as f:
            key = f.read().strip()
        acct = Account.from_key(key)
        _buyback["acct"] = acct
        _buyback["address"] = acct.address
    except Exception as e:
        _buyback["error"] = str(e)[:200]
    return _buyback["acct"]


def buyback_enabled() -> bool:
    return _load_buyback() is not None


def bech32_to_evm(addr: str) -> str:
    """abakos1... -> 0x<20-byte account>. Same 20 account bytes in both worlds."""
    pos = addr.rfind("1")
    if pos < 0:
        raise ValueError("not a bech32 address: " + addr)
    dec = [_B32CHARSET.index(c) for c in addr[pos + 1:]]
    dec = dec[:-6]  # strip 6-char checksum
    acc = bits = 0
    out = bytearray()
    for v in dec:
        acc = (acc << 5) | v
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    if len(out) != 20:
        raise ValueError("bad address length %d for %s" % (len(out), addr))
    return "0x" + out.hex()


def _bech32_polymod(values):
    gen = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1ffffff) << 5) ^ v
        for i in range(5):
            chk ^= gen[i] if ((b >> i) & 1) else 0
    return chk


def evm_to_bech32(hex_addr: str, hrp: str = "abakos") -> str:
    """0x<20-byte> -> abakos1... (same account bytes). Used for the burn address."""
    raw = bytes.fromhex(hex_addr.lower().removeprefix("0x").zfill(40))
    acc = bits = 0
    data = []
    for b in raw:
        acc = (acc << 8) | b
        bits += 8
        while bits >= 5:
            bits -= 5
            data.append((acc >> bits) & 31)
    if bits:
        data.append((acc << (5 - bits)) & 31)
    hrp_exp = [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]
    polymod = _bech32_polymod(hrp_exp + data + [0, 0, 0, 0, 0, 0]) ^ 1
    chk = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_B32CHARSET[d] for d in data + chk)


def _addr32(addr: str) -> str:
    return addr.lower().removeprefix("0x").zfill(64)


def _wait_receipt(txh: str, timeout: int = 60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        rc = _rpc("eth_getTransactionReceipt", [txh], timeout=8)
        if rc:
            return rc
        time.sleep(1.5)
    return None


def _send_evm_tx(to_addr: str, data: str, gas: int, value: int = 0):
    acct = _load_buyback()
    if acct is None:
        raise RuntimeError("buyback key not loaded: " + str(_buyback["error"]))
    nonce = int(_rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
    gp = int(_rpc("eth_gasPrice", []), 16)
    if gp > 0:
        gp = int(gp * 1.25)  # small buffer only if the chain sets a non-zero base fee (zero-fee network -> 0)
    tx = {
        "to": to_addr, "value": value, "gas": gas, "gasPrice": gp,
        "nonce": nonce, "chainId": EVM_CHAIN_ID, "data": data,
    }
    signed = acct.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
    txh = _rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
    rc = _wait_receipt(txh)
    if rc is not None and int(rc.get("status", "0x1"), 16) == 0:
        raise RuntimeError("evm tx reverted: " + txh)
    return txh, rc


def buyback_swap(usdt_in: int, to_evm: str):
    """Market-buy native ABA with up to `usdt_in` (6-dec) USDC on the DEX,
    delivered to `to_evm`. Returns (txhash, aba_out_wei, spent6).

    The amount is HARD-CAPPED to the wallet's live USDC balance, so a pending
    accounting sum that outruns the bridged balance can never send a
    TransferHelper: TRANSFER_FROM_FAILED revert to the chain. Below the dust
    floor nothing is swapped and (None, 0, 0) is returned; the caller keeps the
    un-spent pending. Approves the router once (max allowance)."""
    from eth_abi import encode as abi_encode, decode as abi_decode  # noqa: PLC0415
    acct = _load_buyback()
    if acct is None:
        raise RuntimeError("buyback disabled")
    live = usdt_balance_of(acct.address)
    spend = min(int(usdt_in), live) if live >= 0 else 0
    if spend < MIN_SWAP_USDT:
        return None, 0, 0
    allowance = int(_eth_call(USDT, _SEL_ALLOWANCE + _addr32(acct.address) + _addr32(ROUTER)), 16)
    if allowance < spend:
        data = _SEL_APPROVE + abi_encode(["address", "uint256"], [ROUTER, (1 << 256) - 1]).hex()
        _send_evm_tx(USDT, data, gas=80000)
    path = [USDT, WABA]
    ao = _eth_call(ROUTER, _SEL_GET_AMOUNTS_OUT + abi_encode(["uint256", "address[]"], [spend, path]).hex())
    amounts = abi_decode(["uint256[]"], bytes.fromhex(ao[2:]))[0]
    expected = int(amounts[-1])
    min_out = int(expected * (1.0 - SWAP_SLIPPAGE))
    deadline = int(time.time()) + 300
    data = _SEL_SWAP_T4ETH + abi_encode(
        ["uint256", "uint256", "address[]", "address", "uint256"],
        [spend, min_out, path, to_evm, deadline],
    ).hex()
    txh, _ = _send_evm_tx(ROUTER, data, gas=SWAP_GAS)
    return txh, expected, spend


def usdt_balance_of(addr: str) -> int:
    """Test-USDT (6-dec) balance of `addr`, or -1 on RPC failure."""
    try:
        return int(_eth_call(USDT, _balance_of_data(addr)), 16)
    except Exception:
        return -1


def ensure_usdt_topped_up():
    """Keep the buyback wallet holding TEST-USDT so USDT->ABA buyback swaps never
    dry up (D4, sandbox). This stands in for the Kryptex USDT auto-exchange inflow.
    Uses the token's public drip() faucet (1000 USDT) -> no privileged key. On
    mainnet set ABA_USDT_DRIP=0 and fund the wallet with real bridged USDT instead."""
    acct = _load_buyback()
    if acct is None:
        return
    bal = usdt_balance_of(acct.address)
    if bal >= 0:
        with _lock:
            _usdt["balance"] = bal
            _state.setdefault("buyback", {})["usdt_balance"] = round(bal / 1e6, 6)
    if not USDT_DRIP or bal < 0 or bal >= USDT_MIN_BAL:
        return
    try:
        _send_evm_tx(USDT, _SEL_DRIP, gas=90000)
        with _lock:
            _usdt["dripped_usdt"] += 1000.0
            _state["totals"]["usdt_inflow_test"] = round(_state["totals"].get("usdt_inflow_test", 0.0) + 1000.0, 6)
    except Exception as e:
        with _lock:
            _usdt["error"] = str(e)[:160]


_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"  # keccak256("Transfer(address,address,uint256)")
BSC_CONFIRMATIONS = int(os.environ.get("ABA_BSC_CONFIRMATIONS", "15"))
BSC_SCAN_CHUNK = int(os.environ.get("ABA_BSC_SCAN_CHUNK", "2000"))  # max blocks per getLogs (public RPC limits)
BSC_SEEN_MAX = 500  # ring buffer of booked txHash|logIndex keys


def _bsc_rpc(method: str, params: list, timeout: int = 10):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(BSC_RPC, data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": "abakos-agent"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.load(r)
    if out.get("error"):
        raise RuntimeError(str(out["error"])[:120])
    return out.get("result")


def bsc_treasury_usdt6():
    """Real treasury USDT on BSC (BEP20 USDT, 18-dec) normalized to 6-dec int, or None."""
    try:
        raw = _bsc_rpc("eth_call", [{"to": BSC_USDT, "data": _balance_of_data(TREASURY_BSC)}, "latest"])
        if not raw or raw == "0x":
            return 0
        return int(raw, 16) // 10**12   # 18-dec BEP20 USDT -> 6-dec
    except Exception as e:
        with _lock:
            _usdt["error"] = "bsc: " + str(e)[:120]
        return None


def bsc_scan_inflows():
    """Book NEW treasury inflows from USDT Transfer events (kryptex-bsc mode).

    Event-based (eth_getLogs with `to == treasury`), idempotent per txHash|logIndex,
    and only blocks with >= BSC_CONFIRMATIONS confirmations. Unlike the old
    balance-delta approach, outflows from the treasury do not disturb the
    accounting. Watch state lives in _state["bsc_watch"] and is persisted by
    save_state(). First run only records the start block: pre-existing history is
    not paid out (same semantics as the old baseline)."""
    try:
        latest = int(_bsc_rpc("eth_blockNumber", []), 16)
    except Exception as e:
        with _lock:
            _usdt["error"] = "bsc: " + str(e)[:120]
        return
    safe_to = latest - BSC_CONFIRMATIONS
    with _lock:
        last = int(_state["bsc_watch"].get("last_block") or 0)
    if last <= 0:
        with _lock:
            _state["bsc_watch"]["last_block"] = safe_to
        return
    frm = last + 1
    if frm > safe_to:
        return
    to = min(safe_to, frm + BSC_SCAN_CHUNK - 1)
    try:
        logs = _bsc_rpc("eth_getLogs", [{
            "address": BSC_USDT, "fromBlock": hex(frm), "toBlock": hex(to),
            "topics": [_TRANSFER_TOPIC, None, "0x" + _addr32(TREASURY_BSC)],
        }], timeout=20) or []
    except Exception as e:
        with _lock:
            _usdt["error"] = "bsc logs: " + str(e)[:120]
        return  # window is retried next epoch; seen-keys make that safe
    with _lock:
        w = _state["bsc_watch"]
        seen = w.setdefault("seen", [])
        for lg in logs:
            key = "%s|%s" % (lg.get("transactionHash"), lg.get("logIndex"))
            if key in seen:
                continue
            amt6 = int(lg.get("data", "0x0"), 16) // 10**12  # 18-dec -> 6-dec
            if amt6 <= 0:
                continue
            w["pending6"] = int(w.get("pending6") or 0) + amt6
            seen.append(key)
        del seen[:-BSC_SEEN_MAX]
        w["last_block"] = to


def real_usdt_epoch_value():
    """USD (float) of undistributed real Kryptex USDT (kryptex-bsc mode).

    Returns the persistent pending pot booked by bsc_scan_inflows(); step() reduces
    it only after the value was actually attributed, so inflow arriving while nobody
    has shares is held, not lost -- across restarts too."""
    bal6 = bsc_treasury_usdt6()
    if bal6 is not None:
        with _lock:
            _state.setdefault("buyback", {})["treasury_usdt"] = round(bal6 / 1e6, 6)
    bsc_scan_inflows()
    with _lock:
        return int(_state["bsc_watch"].get("pending6") or 0) / 1e6


def fetch_dex_aba_price() -> tuple[float, str]:
    """Spot USDT per ABA from Uniswap-v2 pair token balances."""
    now = time.time()
    if now - _dex_price_cache["ts"] < DEX_PRICE_TTL and _dex_price_cache["price"] > 0:
        return _dex_price_cache["price"], _dex_price_cache["source"]
    try:
        ra_hex = _eth_call(WABA, _balance_of_data(PAIR))
        ru_hex = _eth_call(USDT, _balance_of_data(PAIR))
        reserve_aba_wei = int(ra_hex, 16)
        reserve_usdt = int(ru_hex, 16)
        if reserve_aba_wei <= 0 or reserve_usdt <= 0:
            raise RuntimeError("empty DEX reserves")
        # WABA is 18-dec; USDT is 6-dec → USD/ABA = usdt/1e6 / (aba/1e18)
        price = (reserve_usdt / 1e6) / (reserve_aba_wei / 1e18)
        if price <= 0:
            raise RuntimeError("non-positive DEX price")
        _dex_price_cache.update(ts=now, price=price, source="uniswap-v2")
        return price, "uniswap-v2"
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError, OSError):
        _dex_price_cache.update(ts=now, price=ABA_PRICE_USD, source="fallback")
        return ABA_PRICE_USD, "fallback"


def fetch_prices():
    ids = ",".join(sorted(set(CG_IDS.values())))
    url = "https://api.coingecko.com/api/v3/simple/price?ids=%s&vs_currencies=usd" % ids
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "abakos-agent"})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.load(r)
        out = {}
        for tag, cg in CG_IDS.items():
            v = data.get(cg, {}).get("usd")
            out[tag] = float(v) if v else FALLBACK_PRICE.get(tag, 0.0)
        return out, "coingecko"
    except Exception:
        return dict(FALLBACK_PRICE), "fallback"


def fetch_xmr():
    """Monero (RandomX/CPU) network stats from p2pool.observer."""
    try:
        req = urllib.request.Request("https://p2pool.observer/api/network/stats",
                                     headers={"User-Agent": "abakos-agent"})
        with urllib.request.urlopen(req, timeout=12) as r:
            d = json.load(r)
        return {"nethash": float(d["difficulty"]) / 120.0, "block_time": 120.0,
                "block_reward": float(d.get("reward", 600000000000)) / 1e12, "src": "p2pool.observer"}
    except Exception:
        return {"nethash": 5.8e9, "block_time": 120.0, "block_reward": 0.6, "src": "fallback"}


def coin_revenue(hs, nethash, block_time, block_reward, price_usd):
    """revenue/day = (my_hashrate / network_hashrate) * blocks/day * block_reward * price."""
    try:
        nethash = float(nethash); block_time = float(block_time); block_reward = float(block_reward)
        if nethash <= 0 or block_time <= 0:
            return None
        coins_day = (hs / nethash) * (86400.0 / block_time) * block_reward
        return coins_day * float(price_usd)
    except Exception:
        return None


def run_oracle():
    now = time.time()
    if _oracle_cache["data"] and now - _oracle_cache["ts"] < ORACLE_TTL:
        return _oracle_cache["data"]
    prices, psrc = fetch_prices()
    cands = []
    # CPU: Monero (RandomX) via Kryptex xmr pool -- real network stats.
    xmr = fetch_xmr()
    rev = coin_revenue(CPU_HS, xmr["nethash"], xmr["block_time"], xmr["block_reward"], prices.get("XMR", 0.0))
    if rev is not None:
        cands.append({"device": "CPU", "coin": "Monero", "tag": "XMR", "algorithm": "RandomX",
                      "hashrate_hs": CPU_HS, "price_usd": round(prices.get("XMR", 0.0), 2),
                      "revenue_usd_day": round(rev, 4), "pool": KRYPTEX_POOLS["XMR"]})
    # GPU: Pearl (PearlHash) via Kryptex prl pool. Value is realized as USDT by
    # Kryptex auto-exchange; the figure below is a display estimate only (PRL is
    # not on WhatToMine/CoinGecko).
    prl_rev = PRL_USD_DAY if PRL_USD_DAY > 0 else round(PRL_PRICE_USD * PRL_COINS_DAY, 4)
    cands.append({"device": "GPU", "coin": "Pearl", "tag": "PRL", "algorithm": "PearlHash",
                  "hashrate_hs": PRL_HS, "price_usd": round(PRL_PRICE_USD, 4),
                  "revenue_usd_day": prl_rev, "pool": KRYPTEX_POOLS["PRL"]})
    cands.sort(key=lambda x: x["revenue_usd_day"], reverse=True)
    best_gpu = next((c for c in cands if c["device"] == "GPU"), None)
    best_cpu = next((c for c in cands if c["device"] == "CPU"), None)
    fleet_gross = (NUM_GPUS * best_gpu["revenue_usd_day"] if best_gpu else 0.0) + \
                  (NUM_CPUS * best_cpu["revenue_usd_day"] if best_cpu else 0.0)
    top = cands[0] if cands else None
    data = {
        "num_gpus": NUM_GPUS, "num_cpus": NUM_CPUS,
        "gpu": best_gpu, "cpu": best_cpu,
        "best_coin": top["coin"] if top else "-", "best_symbol": top["tag"] if top else "-",
        "candidates": cands, "fleet_gross_usd_day": round(fleet_gross, 6),
        "sources": [psrc, xmr["src"], "kryptex-fixed"], "updated": _now(),
    }
    _oracle_cache.update({"ts": now, "data": data})
    return data


def add_payout(kind, uaba, txhash, coin):
    entry = {"time": _now(), "type": kind, "amount_aba": round(uaba / 1e6, 6),
             "txhash": txhash, "coin": coin}
    _state["recent_payouts"].insert(0, entry)
    del _state["recent_payouts"][100:]


def fetch_proxy_shares():
    """Verified accepted shares per ABA address from the stratum proxy (/shares).

    Returns {total, per_address, cpu, gpu, window_sec, source}. Weighted by pool
    difficulty (≈ hashes done). `cpu`/`gpu` are {total, per_address} per device so CPU
    (RandomX) and GPU (Pearl) are attributed and valued separately, both verified.
    Cached briefly; empty on failure."""
    now = time.time()
    if _shares_cache["data"] and now - _shares_cache["ts"] < PROXY_TTL:
        return _shares_cache["data"]
    empty_dev = {"total": 0.0, "per_address": {}}
    out = {"total": 0.0, "per_address": {}, "cpu": dict(empty_dev), "gpu": dict(empty_dev),
           "window_sec": 3600, "source": "unavailable"}
    try:
        req = urllib.request.Request(PROXY_HTTP + "/shares", headers={"User-Agent": "abakos-agent"})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.load(r)
        win = d.get("window") or {}

        def _per(m):
            return {a: float(w) for a, w in (m or {}).items()
                    if str(a).startswith("abakos1") and float(w) > 0}

        def _dev(x):
            x = x or {}
            return {"total": float(x.get("total") or 0.0), "per_address": _per(x.get("per_address"))}

        out = {"total": float(win.get("total") or 0.0), "per_address": _per(win.get("per_address")),
               "cpu": _dev(win.get("cpu")), "gpu": _dev(win.get("gpu")),
               "window_sec": int(d.get("window_sec") or 3600), "source": "proxy"}
    except Exception as e:
        out["error"] = str(e)[:160]
    _shares_cache.update(ts=now, data=out)
    return out


def split_amount(uaba: int) -> dict[str, int]:
    """Split integer micro-units, assigning rounding remainder to treasury."""
    host = uaba * SPLIT_PERCENT["host"] // 100
    stakers = uaba * SPLIT_PERCENT["stakers"] // 100
    burn = uaba * SPLIT_PERCENT["burn"] // 100
    return {"host": host, "stakers": stakers, "treasury": uaba - host - stakers - burn, "burn": burn}


def pay_provider(addr, pusd, coin, use_buyback, aba_price):
    """Pay ONE provider `pusd` USD for this epoch, split 88 / 4 / 4 / 4.

    Host share is a real USDT->ABA buyback on the DEX (accumulated to the dust
    floor, then swapped straight to the provider); staker/treasury/burn shares
    accrue to `pending` and flush periodically. Mirrors the sim-fleet accounting."""
    if pusd <= 0 or aba_price <= 0:
        return
    ptot = int(round(pusd / aba_price * 1e6))
    parts = split_amount(ptot)
    ph, ps, pt, pb = (parts[key] for key in ("host", "stakers", "treasury", "burn"))
    if ph <= 0:
        return
    with _lock:
        _providers.setdefault(addr, {"address": addr, "earned_aba": 0.0})
    try:
        if use_buyback:
            with _lock:
                pend = int(_providers.get(addr, {}).get("pending_host_usdt", 0)) + int(pusd * SPLIT["host"] * 1e6)
                # Persist the reserve BEFORE the swap: if buyback_swap raises, the
                # provider's USDC stays reserved (not swept by the ibc rest-sweep).
                if addr in _providers:
                    _providers[addr]["pending_host_usdt"] = pend
                _state["totals"]["mined_usd"] = round(_state["totals"]["mined_usd"] + pusd, 6)
                _state["totals"]["aba_bought"] = round(_state["totals"]["aba_bought"] + ptot / 1e6, 6)
                _state["pending"]["stakers_uaba"] += ps
                _state["pending"]["treasury_uaba"] += pt
                _state["pending"]["burn_uaba"] += pb
            # buyback_swap caps to the live balance and reports what it actually
            # spent (0 below the dust floor), so a pending sum larger than the
            # bridged balance simply carries forward instead of reverting on-chain.
            txh, out_wei, spent = buyback_swap(pend, bech32_to_evm(addr)) if pend >= MIN_SWAP_USDT else (None, 0, 0)
            with _lock:
                if spent > 0 and txh:
                    if addr in _providers:
                        _providers[addr]["earned_aba"] = round(_providers[addr].get("earned_aba", 0.0) + out_wei / 1e18, 6)
                        _providers[addr]["pending_host_usdt"] = max(0, pend - spent)
                    _state["totals"]["host_aba"] = round(_state["totals"]["host_aba"] + out_wei / 1e18, 6)
                    if USDT_SOURCE == "ibc":
                        _state["ibc_watch"]["swapped6"] = int(_state["ibc_watch"].get("swapped6", 0)) + spent
                    add_payout("buyback", int(out_wei / 1e12), txh, coin)
        else:
            r = send(SOURCE_KEY, addr, ph)
            with _lock:
                if addr in _providers:
                    _providers[addr]["earned_aba"] = round(_providers[addr].get("earned_aba", 0.0) + ph / 1e6, 6)
                _state["totals"]["mined_usd"] = round(_state["totals"]["mined_usd"] + pusd, 6)
                _state["totals"]["aba_bought"] = round(_state["totals"]["aba_bought"] + ptot / 1e6, 6)
                _state["totals"]["host_aba"] = round(_state["totals"]["host_aba"] + ph / 1e6, 6)
                _state["pending"]["stakers_uaba"] += ps
                _state["pending"]["treasury_uaba"] += pt
                _state["pending"]["burn_uaba"] += pb
                add_payout("provider", ph, r["txhash"], coin)
    except Exception as e:
        with _lock:
            _state["last_error"] = "provider payout: " + str(e)[:200]


_SEL_REMOVE_LIQ_ETH = "0x02751cec"  # removeLiquidityETH(address,uint256,uint256,uint256,address,uint256)


def dex_fee_tick():
    """Redeem the DEX protocol fee and split it 1/3 stakers / 1/3 treasury / 1/3 burn.

    The Uniswap factory's feeTo points at the buyback wallet: 1/6 of the 0.30%
    swap fee (= 0.05% of volume) is minted to it as LP shares whenever liquidity
    is added/removed. Every epoch (no threshold -- txs are free) any such shares
    are burned via removeLiquidityETH, the USDC leg is swapped to ABA, and the
    whole proceeds go to the market source with all three thirds booked into the
    pending pots (flushed to community pool / treasury / burn right after).
    Runs AFTER the mining distribution so wallet USDC here is only ever fee money."""
    if not buyback_enabled():
        return
    from eth_abi import encode as abi_encode  # noqa: PLC0415
    acct = _load_buyback()
    try:
        lp = int(_eth_call(PAIR, _balance_of_data(acct.address)), 16)
        if lp <= 0:
            return
        # Redeem only once the USDC leg clears the dust floor: a burn whose leg
        # rounds to 0 reverts (INSUFFICIENT_LIQUIDITY_BURNED) and would retry
        # every epoch. 0.0001 USDC is reached almost immediately in practice.
        ts = int(_eth_call(PAIR, "0x18160ddd"), 16)
        usdc_leg = lp * usdt_balance_of(PAIR) // ts if ts else 0
        if usdc_leg < MIN_SWAP_USDT:
            return
        allowance = int(_eth_call(PAIR, _SEL_ALLOWANCE + _addr32(acct.address) + _addr32(ROUTER)), 16)
        if allowance < lp:
            _send_evm_tx(PAIR, _SEL_APPROVE + abi_encode(["address", "uint256"], [ROUTER, (1 << 256) - 1]).hex(), gas=80000)
        bal_before = int(_rpc("eth_getBalance", [acct.address, "latest"]), 16)
        usdc_before = max(0, usdt_balance_of(acct.address))
        data = _SEL_REMOVE_LIQ_ETH + abi_encode(
            ["address", "uint256", "uint256", "uint256", "address", "uint256"],
            [USDT, lp, 0, 0, acct.address, int(time.time()) + 300],
        ).hex()
        _send_evm_tx(ROUTER, data, gas=SWAP_GAS)
        # Swap ONLY the USDC the LP burn just released. The wallet also holds
        # bridged mining USDC (providers' reserved pending_host_usdt, unattributed
        # inflow); sweeping the whole balance would book it as DEX fee and desync
        # ibc_watch (advisories GHSA-4jgc / GHSA-h4mw).
        usdc_after = max(0, usdt_balance_of(acct.address))
        with _lock:
            reserved = sum(int(p.get("pending_host_usdt", 0)) for p in _providers.values())
        usdc6 = min(max(0, usdc_after - usdc_before), max(0, usdc_after - reserved))
        if usdc6 >= MIN_SWAP_USDT:
            buyback_swap(usdc6, acct.address)
        gained_wei = int(_rpc("eth_getBalance", [acct.address, "latest"]), 16) - bal_before
        if gained_wei <= 0:
            return
        src_evm = bech32_to_evm(key_addr(SOURCE_KEY))
        txh, _ = _send_evm_tx(src_evm, "0x", gas=21000, value=gained_wei)
        third6 = (gained_wei // 10**12) // 3
        with _lock:
            _state["pending"]["stakers_uaba"] += third6
            _state["pending"]["treasury_uaba"] += third6
            _state["pending"]["burn_uaba"] += third6
        add_payout("dex-fee", int(gained_wei / 1e12), txh, "DEX")
    except Exception as e:
        with _lock:
            _state["last_error"] = "dex fee: " + str(e)[:200]


def save_state():
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        # Persist the money-relevant per-provider fields: cumulative earned ABA
        # (the desktop/pool "Earned" display) and any host share still below the
        # swap dust floor. Everything else in _providers is live telemetry and
        # rebuilds within a minute -- but these two must survive agent restarts.
        # NOTE: the only runtime caller (end of step()) already holds _lock, and
        # _lock is non-reentrant -- do NOT acquire it here.
        _state["providers_persist"] = {
            a: {"earned_aba": p.get("earned_aba", 0.0), "pending_host_usdt": int(p.get("pending_host_usdt", 0))}
            for a, p in _providers.items()
            if p.get("earned_aba") or p.get("pending_host_usdt")
        }
        with open(STATE_PATH, "w") as f:
            json.dump(_state, f)
    except Exception:
        pass


def load_state():
    try:
        with open(STATE_PATH) as f:
            saved = json.load(f)
        for k in ("epoch", "recent_payouts", "started_at", "providers_persist"):
            if k in saved:
                _state[k] = saved[k]
        # Merge (don't replace) so newly added keys like burn_aba/burn_uaba keep defaults.
        for k in ("totals", "pending", "bsc_watch", "ibc_watch"):
            if isinstance(saved.get(k), dict):
                _state[k].update(saved[k])
        for a, p in (saved.get("providers_persist") or {}).items():
            prov = _providers.setdefault(a, {"address": a, "earned_aba": 0.0})
            prov["earned_aba"] = float(p.get("earned_aba", 0.0))
            if p.get("pending_host_usdt"):
                prov["pending_host_usdt"] = int(p["pending_host_usdt"])
    except Exception:
        pass


def epoch_loop():
    while True:
        try:
            step()
        except Exception as e:
            with _lock:
                _state["last_error"] = str(e)[:300]
        time.sleep(EPOCH_SECONDS)


def step():
    oracle = run_oracle()
    aba_price, price_src = fetch_dex_aba_price()
    with _lock:
        _state["epoch"] += 1
        _state["oracle"] = oracle
        _state["aba_price_usd"] = round(aba_price, 8)
        _state["aba_price_source"] = price_src
        _state["rent_first"] = {"active_rentals": 0, "idle_fraction": 1.0}
        epoch = _state["epoch"]
        coin = oracle.get("best_symbol") or "-"

    use_buyback = buyback_enabled()
    if use_buyback:
        # D4: keep the buyback wallet solvent in TEST-USDT (sandbox stand-in for the
        # Kryptex USDT inflow) so USDT->ABA swaps always clear.
        ensure_usdt_topped_up()

    # Optional simulated demo fleet -- OFF by default now that real providers mine.
    if SIM_FLEET:
        usd = oracle["fleet_gross_usd_day"] * (EPOCH_SECONDS / 86400.0)
        aba = usd / aba_price
        total_uaba = int(round(aba * 1e6))
        parts = split_amount(total_uaba)
        hu, su, tu, bu = (parts[key] for key in ("host", "stakers", "treasury", "burn"))
        with _lock:
            _state["totals"]["mined_usd"] = round(_state["totals"]["mined_usd"] + usd, 6)
            _state["totals"]["aba_bought"] = round(_state["totals"]["aba_bought"] + aba, 6)
            _state["pending"]["stakers_uaba"] += su
            _state["pending"]["treasury_uaba"] += tu
            _state["pending"]["burn_uaba"] += bu
        if hu > 0:
            host_addr = _state["host"]["address"]
            try:
                host_usdt = int(usd * SPLIT["host"] * 1e6)
                txh, out_wei, spent = buyback_swap(host_usdt, bech32_to_evm(host_addr)) if (use_buyback and host_usdt >= MIN_SWAP_USDT) else (None, 0, 0)
                if spent > 0 and txh:
                    with _lock:
                        _state["totals"]["host_aba"] = round(_state["totals"]["host_aba"] + out_wei / 1e18, 6)
                        if USDT_SOURCE == "ibc":
                            _state["ibc_watch"]["swapped6"] = int(_state["ibc_watch"].get("swapped6", 0)) + spent
                        add_payout("buyback", int(out_wei / 1e12), txh, coin)
                else:
                    r = send(SOURCE_KEY, host_addr, hu)
                    with _lock:
                        _state["totals"]["host_aba"] = round(_state["totals"]["host_aba"] + hu / 1e6, 6)
                        add_payout("host", hu, r["txhash"], coin)
            except Exception as e:
                with _lock:
                    _state["last_error"] = "host payout: " + str(e)[:200]

    # Attribute this epoch's mining revenue to providers, then pay each 88/4/4/4.
    # PRIMARY basis: VERIFIED accepted shares from the stratum proxy (cannot be
    # faked). FALLBACK: self-reported live hashrate from POST /report.
    cpu_rate = (oracle["cpu"]["revenue_usd_day"] / oracle["cpu"]["hashrate_hs"]) if oracle.get("cpu") and oracle["cpu"].get("hashrate_hs") else 0.0
    gpu_rate = (oracle["gpu"]["revenue_usd_day"] / oracle["gpu"]["hashrate_hs"]) if oracle.get("gpu") and oracle["gpu"].get("hashrate_hs") else 0.0
    mining_coin = (oracle.get("cpu") or {}).get("tag") or coin

    attribution = {}     # abakos1 address -> USD to pay this epoch
    shares = fetch_proxy_shares() if PAY_SOURCE == "shares" else {"total": 0.0, "per_address": {}, "source": "disabled"}

    # This epoch's distributable USD value. "kryptex-bsc": the REAL USDT that
    # arrived in the treasury (sized to actual Kryptex payouts). "oracle": the
    # sandbox estimate (weighted shares ≈ hashes -> USD via the CPU coin rate).
    ibc_cumulative6 = None
    if USDT_SOURCE == "ibc":
        # Real USDC delivered to the buyback wallet by the bridge forwarder
        # (unMineable ATOM/POL -> Skip -> Noble -> IBC -> here). Distribute the whole
        # current balance this epoch; the per-provider USDC->ABA swaps consume it, so
        # it drains naturally and any leftover dust is swept next epoch. No remote
        # treasury watch, no drip -- the wallet only holds what the bridge delivered.
        # Count only NEW bridged USDC, never the standing balance. cumulative
        # inflow = live balance + everything already swapped out; subtract what was
        # credited in earlier epochs. (The old code re-read the full balance every
        # epoch and re-attributed it until a swap drained it, inflating each
        # provider's pending host USDC past the balance and reverting on-chain.)
        bal6 = usdt_balance_of(_load_buyback().address) if buyback_enabled() else -1
        if bal6 is not None and bal6 >= 0:
            iw = _state["ibc_watch"]
            cumulative6 = bal6 + int(iw.get("swapped6", 0))
            new6 = max(0, cumulative6 - int(iw.get("credited6", 0)))
            epoch_usd = new6 / 1e6
            ibc_cumulative6 = cumulative6
            with _lock:
                _state.setdefault("buyback", {})["usdc_balance"] = round(bal6 / 1e6, 6)
        else:
            epoch_usd = 0.0
        value_src = "ibc-usdc"
    elif USDT_SOURCE == "kryptex-bsc":
        epoch_usd = real_usdt_epoch_value()
        value_src = "kryptex-usdt"
    else:
        wsec = max(1, int(shares.get("window_sec", 3600)))
        epoch_usd = (shares["total"] / wsec) * cpu_rate * (EPOCH_SECONDS / 86400.0) \
            if (shares.get("total", 0) > 0 and cpu_rate > 0) else 0.0
        value_src = "proxy-shares"

    attr_src = "idle"
    # Always reflect VERIFIED proxy shares (CPU + GPU, per device) into the provider
    # table so the pool shows who is mining and their slice -- even before payouts.
    if shares.get("total", 0) > 0:
        wsec = max(1, int(shares.get("window_sec", 3600)))
        cpu_per = shares.get("cpu", {}).get("per_address", {})
        gpu_per = shares.get("gpu", {}).get("per_address", {})
        cpu_tot = float(shares.get("cpu", {}).get("total", 0.0))
        gpu_tot = float(shares.get("gpu", {}).get("total", 0.0))
        # Split the epoch pot between devices by oracle value x active miners, then
        # within each device by verified weighted-share fraction. This keeps the
        # (very different) CPU vs GPU difficulty units from distorting each other.
        cpu_rev = float((oracle.get("cpu") or {}).get("revenue_usd_day") or 0.0)
        gpu_rev = float((oracle.get("gpu") or {}).get("revenue_usd_day") or 0.0)
        w_cpu = cpu_rev * len(cpu_per)
        w_gpu = gpu_rev * len(gpu_per)
        if w_cpu + w_gpu <= 0:
            w_cpu, w_gpu = cpu_tot, gpu_tot
        wsum = (w_cpu + w_gpu) or 1.0
        cpu_pot_frac, gpu_pot_frac = w_cpu / wsum, w_gpu / wsum
        gpu_tag = (oracle.get("gpu") or {}).get("tag") or "Pearl"
        with _lock:
            for a in (set(cpu_per) | set(gpu_per)):
                cw = float(cpu_per.get(a, 0.0)); gw = float(gpu_per.get(a, 0.0))
                vf = (cpu_pot_frac * (cw / cpu_tot) if cpu_tot > 0 else 0.0) \
                    + (gpu_pot_frac * (gw / gpu_tot) if gpu_tot > 0 else 0.0)
                p = _providers.setdefault(a, {"address": a, "earned_aba": 0.0})
                p["cpu_hs"] = round(cw / wsec, 2)
                p["gpu_hs"] = round(gw / wsec, 2)
                p["share_hs"] = round(cw / wsec, 2)
                p["window_shares"] = round(cw + gw, 2)
                p["share_fraction"] = round(vf, 6)
                p["cpu_verified"] = cw > 0
                p["gpu_verified"] = gw > 0
                p["last_report"] = time.time()
                p.setdefault("cpu_coin", mining_coin)
                if gw > 0:
                    p["gpu_coin"] = gpu_tag
                # Pay EVERY address with shares, proportional to its value slice.
                if epoch_usd > 0:
                    attribution[a] = epoch_usd * vf
        attr_src = value_src if epoch_usd > 0 else "shares-pending"
    if not attribution and USDT_SOURCE not in ("kryptex-bsc", "ibc"):
        # Self-reported hashrate fallback -- ORACLE (pure-estimate) mode only.
        # Real-value modes (ibc, kryptex-bsc) MUST pay strictly against real
        # inflow: when no USDC arrived this epoch (epoch_usd == 0) there is no
        # attribution and NOTHING is paid out. Paying here from oracle revenue
        # estimates would fabricate host/staker/treasury/burn payouts every epoch
        # that never came from a real unMineable payout -- exactly the phantom
        # "burn/stakers/treasury every 2 min" the pool payout feed showed.
        now = time.time()
        with _lock:
            active = [dict(p) for p in _providers.values() if now - p.get("last_report", 0) < 180]
        for p in active:
            pusd = (p.get("cpu_hs", 0) * cpu_rate + p.get("gpu_hs", 0) * gpu_rate) * (EPOCH_SECONDS / 86400.0)
            if pusd > 0:
                attribution[p["address"]] = pusd
        if attribution:
            attr_src = "self-report"

    # ibc: mark the inflow credited only once it is actually attributed; with no
    # shares (proxy restart/idle window) it stays pending for the next epoch.
    if USDT_SOURCE == "ibc" and attribution and epoch_usd > 0 and ibc_cumulative6 is not None:
        with _lock:
            _state["ibc_watch"]["credited6"] = ibc_cumulative6

    for addr, pusd in attribution.items():
        pay_provider(addr, pusd, mining_coin, use_buyback, aba_price)

    # ibc mode: ONE distribution round per inflow. The host legs above swapped out
    # their 88%; sweep the remaining stablecoin (the 4/4/4 counter-value) to the
    # market source in the SAME epoch so the wallet ends empty -- otherwise the next
    # epoch re-splits the leftover 12% and produces a geometric tail of ever-smaller
    # payouts. SOURCE_KEY fronts the staker/treasury/burn ABA via the pending flush
    # below and is reimbursed here. Host shares still below the swap dust floor stay
    # reserved in the wallet.
    if USDT_SOURCE == "ibc" and use_buyback and attribution and epoch_usd > 0:
        try:
            rest6 = usdt_balance_of(_load_buyback().address)
            with _lock:
                reserved = sum(int(p.get("pending_host_usdt", 0)) for p in _providers.values())
            sweep6 = rest6 - reserved
            if sweep6 >= MIN_SWAP_USDT:
                _sw_txh, _sw_out, sweep_spent = buyback_swap(sweep6, bech32_to_evm(key_addr(SOURCE_KEY)))
                if sweep_spent > 0:
                    with _lock:
                        _state["ibc_watch"]["swapped6"] = int(_state["ibc_watch"].get("swapped6", 0)) + sweep_spent
        except Exception as e:
            with _lock:
                _state["last_error"] = "rest sweep: " + str(e)[:200]

    # DEX protocol fee (0.05% of swap volume via factory feeTo): redeem & split.
    dex_fee_tick()

    # Real-USDT mode: reduce the pending pot only once the inflow was paid out.
    if USDT_SOURCE == "kryptex-bsc" and attribution and epoch_usd > 0:
        with _lock:
            w = _state["bsc_watch"]
            w["pending6"] = max(0, int(w.get("pending6") or 0) - int(round(epoch_usd * 1e6)))
            _state["totals"]["real_usdt_distributed"] = round(
                _state["totals"].get("real_usdt_distributed", 0.0) + epoch_usd, 6)

    with _lock:
        _state["payout_basis"] = {
            "source": attr_src, "proxy": PROXY_HTTP, "usdt_source": USDT_SOURCE,
            "window_total_shares": round(shares.get("total", 0.0), 2),
            "providers_paid": len(attribution),
        }

    # Flush staker + treasury + burn shares periodically (from real providers + optional sim).
    if epoch % FLUSH_EVERY == 0:
        with _lock:
            s = _state["pending"]["stakers_uaba"]; t = _state["pending"]["treasury_uaba"]; b = _state["pending"]["burn_uaba"]
        # dust floor 0.001 ABA per pot: keeps sub-cent flushes from flooding the
        # payout log and the chain with per-epoch micro-txs; anything above goes
        # out immediately (FLUSH_EVERY=1).
        FLUSH_MIN = 1000
        s = s if s >= FLUSH_MIN else 0
        t = t if t >= FLUSH_MIN else 0
        b = b if b >= FLUSH_MIN else 0
        if s > 0:
            try:
                r = fund_community_pool(SOURCE_KEY, s)
                with _lock:
                    _state["totals"]["stakers_aba"] = round(_state["totals"]["stakers_aba"] + s / 1e6, 6)
                    _state["pending"]["stakers_uaba"] = 0
                    add_payout("stakers", s, r["txhash"], coin)
            except Exception as e:
                with _lock:
                    _state["last_error"] = "stakers flush: " + str(e)[:200]
        if t > 0:
            try:
                r = send(SOURCE_KEY, _state["addresses"].get("treasury"), t)
                with _lock:
                    _state["totals"]["treasury_aba"] = round(_state["totals"]["treasury_aba"] + t / 1e6, 6)
                    _state["pending"]["treasury_uaba"] = 0
                    add_payout("treasury", t, r["txhash"], coin)
            except Exception as e:
                with _lock:
                    _state["last_error"] = "treasury flush: " + str(e)[:200]
        if b > 0:
            try:
                r = send(SOURCE_KEY, _state["addresses"].get("burn"), b)
                with _lock:
                    _state["totals"]["burn_aba"] = round(_state["totals"]["burn_aba"] + b / 1e6, 6)
                    _state["pending"]["burn_uaba"] = 0
                    add_payout("burn", b, r["txhash"], coin)
            except Exception as e:
                with _lock:
                    _state["last_error"] = "burn flush: " + str(e)[:200]

    bal = balance_uaba(_state["host"]["address"])
    with _lock:
        if bal is not None:
            _state["host"]["balance_aba"] = round(bal / 1e6, 6)
        save_state()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/stats", "/agent"):
            with _lock:
                resp = dict(_state)
                now = time.time()
                provs = []
                for p in _providers.values():
                    # Live hashrate: prefer a fresh app self-report (it drops to 0 the moment a
                    # device stops). But a rig that mines straight through the proxy sends no
                    # app report, so fall back to the proxy's share-derived hashrate while it is
                    # still submitting shares (last_report is refreshed every epoch shares land,
                    # same 180s "active" window the payout logic uses). Without this a real,
                    # share-earning miner showed 0 H/s and "idle".
                    rep_recent = (now - p.get("rep_ts", 0)) < 90
                    shares_recent = (now - p.get("last_report", 0)) < 180
                    if rep_recent:
                        cpu_hs = float(p.get("rep_cpu_hs", 0.0))
                        gpu_hs = float(p.get("rep_gpu_hs", 0.0))
                    elif shares_recent:
                        cpu_hs = float(p.get("cpu_hs", 0.0))
                        gpu_hs = float(p.get("gpu_hs", 0.0))
                    else:
                        cpu_hs = gpu_hs = 0.0
                    mining_now = (rep_recent or shares_recent) and (cpu_hs > 0 or gpu_hs > 0)
                    last_ts = max(float(p.get("rep_ts", 0) or 0), float(p.get("last_report", 0) or 0))
                    provs.append({
                        "address": p["address"],
                        "cpu_hs": cpu_hs, "gpu_hs": gpu_hs,
                        "cpu_verified": bool(p.get("cpu_verified")),
                        "gpu_verified": bool(p.get("gpu_verified")) and gpu_hs > 0,
                        "cpu_coin": p.get("cpu_coin"), "gpu_coin": p.get("gpu_coin"), "miner": p.get("miner"),
                        "os": p.get("os"), "earned_aba": p.get("earned_aba", 0.0),
                        "share_hs": p.get("share_hs", 0.0), "window_shares": p.get("window_shares", 0.0),
                        "share_fraction": p.get("share_fraction", 0.0),
                        "last_seen_s": int(now - last_ts) if last_ts > 0 else -1,
                        "active": mining_now,
                    })
                resp["providers"] = provs
            self._send(200, resp)
        elif self.path.startswith("/health"):
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/report":
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        addr = str(body.get("address", "")).strip()
        if not addr.startswith("abakos1"):
            return self._send(400, {"error": "invalid address"})
        with _lock:
            p = _providers.setdefault(addr, {"address": addr, "earned_aba": 0.0})
            # store self-reported hashrate separately; the proxy's VERIFIED values
            # (set in step()) take precedence and must not be clobbered here.
            p["rep_cpu_hs"] = float(body.get("cpu_hashrate_hs") or 0)
            p["rep_gpu_hs"] = float(body.get("gpu_hashrate_hs") or 0)
            p["cpu_coin"] = body.get("cpu_coin") or p.get("cpu_coin")
            p["gpu_coin"] = body.get("gpu_coin") or p.get("gpu_coin")
            p["miner"] = body.get("miner")
            p["os"] = body.get("os")
            p["last_report"] = time.time()
            p["rep_ts"] = time.time()   # marks a fresh APP report (vs proxy-share update)
        self._send(200, {"ok": True})

    def log_message(self, *a):
        return


def main():
    _state["addresses"] = {
        "source": key_addr(SOURCE_KEY),
        "host": key_addr(HOST_KEY),
        "treasury": key_addr(TREASURY_KEY),
        "burn": evm_to_bech32(BURN_EVM),
    }
    _state["host"]["address"] = _state["addresses"]["host"]
    if buyback_enabled():
        _state["buyback"] = {"enabled": True, "wallet": _buyback["address"], "mode": "dex-swap",
                             "stablecoin": "USDT", "usdt_source": USDT_SOURCE, "usdt_drip": USDT_DRIP,
                             "usdt_balance": None, "treasury_usdt": None, "treasury_bsc": TREASURY_BSC}
    else:
        _state["buyback"] = {"enabled": False, "wallet": None, "mode": "cosmos-transfer",
                             "error": _buyback.get("error")}
    load_state()
    threading.Thread(target=epoch_loop, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
