"""
HopperPay Core SDK & CLI for MultiHopper (Solana v1 Bundle + v2 One-Payment Custody).
Implements:
- Exact MultiHopper on-chain fee, linear hop-ramp ($50-$500), compliance screening, and 50/50 (0.25%) integrator revenue model
- Integer-exact CSV/JSON payroll splitter into <=20 unique-wallet dispersion batches (saving up to 95% in hop fees)
- Crash-resumable v1 ordered deployment (keeperFundingTx -> intermediate confirm-broadcast -> routeInitTxs ->
  orchestratorInitTx -> sessionInitTxs -> dispersionInitTxs -> final confirm-broadcast) with MH_035 / MH_040 / MH_041 handling
- MultiHopper v2 One-Payment Multisig/Custody flow (Squads / Fireblocks / CEX deposit invoice)
- HMAC-SHA256 webhook signature verifier
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import decimal
import hashlib
import hmac
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from decimal import Decimal, ROUND_DOWN
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MAINNET_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MAX_DESTINATIONS_PER_ROUTE = 20
LAMPORTS_PER_SOL = 1_000_000_000


class MultiHopperAPIError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str, payload: Optional[Dict[str, Any]] = None):
        super().__init__(f"HTTP {status_code} [{code}]: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.payload = payload or {}


@dataclasses.dataclass(frozen=True)
class PayoutRecipient:
    wallet: str
    amount_raw: int
    label: str = ""

    def to_api_destination(self) -> Dict[str, str]:
        return {"wallet": self.wallet, "amountRaw": str(self.amount_raw)}


@dataclasses.dataclass(frozen=True)
class DispersionBatch:
    batch_index: int
    external_id: str
    token_mint: str
    token_decimals: int
    token_symbol: str
    recipients: List[PayoutRecipient]

    @property
    def total_amount_raw(self) -> int:
        return sum(r.amount_raw for r in self.recipients)

    @property
    def total_amount_tokens(self) -> str:
        scale = Decimal(10) ** self.token_decimals
        val = (Decimal(self.total_amount_raw) / scale).normalize()
        txt = format(val, "f")
        return txt if "." in txt else f"{txt}.0"

    def to_create_payload(
        self,
        source_owner: str,
        hops: int = 5,
        arrival_seconds: int = 300,
        route_template_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not (3 <= hops <= 10):
            raise ValueError("hops must be between 3 and 10")
        if not (60 <= arrival_seconds <= 2_592_000):
            raise ValueError("arrival_seconds must be between 60 and 2,592,000 (30 days)")
        payload: Dict[str, Any] = {
            "tokenMint": self.token_mint,
            "amountRaw": str(self.total_amount_raw),
            "amountTokens": self.total_amount_tokens,
            "tokenDecimals": self.token_decimals,
            "tokenSymbol": self.token_symbol,
            "sourceOwner": source_owner,
            "arrivalSeconds": arrival_seconds,
            "externalId": self.external_id,
        }
        if route_template_id:
            payload["routeTemplateId"] = route_template_id
        else:
            payload["hops"] = hops

        if len(self.recipients) == 1:
            payload["recipientWallet"] = self.recipients[0].wallet
        else:
            payload["destinations"] = [r.to_api_destination() for r in self.recipients]
        return payload


@dataclasses.dataclass(frozen=True)
class FeeSimulation:
    usd_delivered: float
    percent_fee_raw: int
    integrator_revenue_raw: int
    protocol_revenue_raw: int
    hop_ramp: float
    intermediate_hops: int
    hop_fee_lamports: int
    screening_count: int
    screening_fee_lamports: int
    network_fee_lamports: int
    total_sol_overhead_lamports: int
    single_route_equivalent_sol_lamports: int
    sol_saved_lamports: int
    sol_saved_pct: float


def tokens_to_raw(amount_str: str, decimals: int) -> int:
    d = Decimal(str(amount_str).strip())
    if d <= 0:
        raise ValueError(f"Transfer amount must be positive, got {amount_str}")
    scale = Decimal(10) ** decimals
    raw_dec = (d * scale).quantize(Decimal("1"), rounding=ROUND_DOWN)
    raw_int = int(raw_dec)
    if raw_int <= 0:
        raise ValueError(f"Transfer amount rounds to 0 raw units at {decimals} decimals: {amount_str}")
    return raw_int


def simulate_route_economics(
    amount_raw: int,
    token_decimals: int,
    token_usd_price: float,
    sol_usd_price: float,
    hops: int = 5,
    destination_count: int = 1,
    already_screened_destinations: int = 0,
    new_ata_destinations: int = 0,
) -> FeeSimulation:
    """
    Exact local model of MultiHopper's on-chain pricing & 50/50 integrator split (concepts/pricing.md):
    - Percent fee: 0.5% (50 bps) of amount delivered; 0.25% (25 bps) paid atomically on-chain to integrator fee wallet
    - Hop fee: 0 up to $50; linear ramp (USD - 50) / 450 from $50..$500; 0.002 SOL per intermediate hop at >= $500.
      Single destination: intermediate_hops = hops - 1. Multi-destination (>1): every hop counts (intermediate_hops = hops).
    - Screening fee: $0.04 per screened wallet (source wallet always + unscreened destinations), converted to SOL.
    - Network fee: ~0.000007 SOL per route tx (hops + destination_count + 3 lifecycle txs) + ~0.0015 SOL per missing ATA.
    Also computes how much SOL is saved versus sending `destination_count` separate single-recipient routes.
    """
    if not (3 <= hops <= 10):
        raise ValueError("hops must be between 3 and 10")
    if not (1 <= destination_count <= MAX_DESTINATIONS_PER_ROUTE):
        raise ValueError("destination_count must be between 1 and 20")
    if sol_usd_price <= 0:
        raise ValueError("sol_usd_price must be positive")

    tokens = float(Decimal(amount_raw) / (Decimal(10) ** token_decimals))
    usd_val = tokens * token_usd_price

    # 0.5% percent fee (50 bps), split 50/50 between integrator (0.25%) and MultiHopper (0.25%)
    percent_fee_raw = (amount_raw * 50) // 10_000
    integrator_rev_raw = percent_fee_raw // 2
    protocol_rev_raw = percent_fee_raw - integrator_rev_raw

    if usd_val <= 50.0:
        ramp = 0.0
    elif usd_val >= 500.0:
        ramp = 1.0
    else:
        ramp = (usd_val - 50.0) / 450.0

    inter_hops = (hops - 1) if destination_count == 1 else hops
    hop_fee_lamports = int(round(0.002 * LAMPORTS_PER_SOL * inter_hops * ramp))

    unscreened_dests = max(0, destination_count - already_screened_destinations)
    screens = 1 + unscreened_dests
    screen_sol = (screens * 0.04) / sol_usd_price
    screening_fee_lamports = int(round(screen_sol * LAMPORTS_PER_SOL))

    tx_count = hops + destination_count + 3
    network_fee_lamports = int(round((tx_count * 0.000007 + new_ata_destinations * 0.0015) * LAMPORTS_PER_SOL))
    total_sol = hop_fee_lamports + screening_fee_lamports + network_fee_lamports

    # Compare against sending N separate single-recipient transfers of average size
    if destination_count == 1:
        baseline_sol = total_sol
    else:
        per_dest_usd = usd_val / destination_count
        if per_dest_usd <= 50.0:
            r_single = 0.0
        elif per_dest_usd >= 500.0:
            r_single = 1.0
        else:
            r_single = (per_dest_usd - 50.0) / 450.0
        single_hop_fee = int(round(0.002 * LAMPORTS_PER_SOL * (hops - 1) * r_single))
        # Each separate route screens payer + 1 recipient (or payer 1x + N recipients across 48h, plus N*(hops+4) txs)
        single_screens = 1 + destination_count  # payer screened on every transfer! ("the paying wallet - always")
        single_screen_lamports = int(round(((single_screens * 0.04) / sol_usd_price) * LAMPORTS_PER_SOL))
        # Actually each separate transfer screens paying wallet ALWAYS -> 2 screens per separate transfer!
        single_screen_lamports = int(round((((2 * destination_count) * 0.04) / sol_usd_price) * LAMPORTS_PER_SOL))
        single_net_lamports = int(
            round((destination_count * (hops + 4) * 0.000007 + new_ata_destinations * 0.0015) * LAMPORTS_PER_SOL)
        )
        baseline_sol = destination_count * single_hop_fee + single_screen_lamports + single_net_lamports

    saved = max(0, baseline_sol - total_sol)
    saved_pct = (saved / baseline_sol * 100.0) if baseline_sol > 0 else 0.0

    return FeeSimulation(
        usd_delivered=round(usd_val, 4),
        percent_fee_raw=percent_fee_raw,
        integrator_revenue_raw=integrator_rev_raw,
        protocol_revenue_raw=protocol_rev_raw,
        hop_ramp=round(ramp, 6),
        intermediate_hops=inter_hops,
        hop_fee_lamports=hop_fee_lamports,
        screening_count=screens,
        screening_fee_lamports=screening_fee_lamports,
        network_fee_lamports=network_fee_lamports,
        total_sol_overhead_lamports=total_sol,
        single_route_equivalent_sol_lamports=baseline_sol,
        sol_saved_lamports=saved,
        sol_saved_pct=round(saved_pct, 2),
    )


def plan_payroll_batches(
    rows: Sequence[Dict[str, Any]],
    token_mint: str = USDC_MAINNET_MINT,
    token_decimals: int = 6,
    token_symbol: str = "USDC",
    campaign_prefix: str = "hopperpay",
    merge_duplicate_wallets: bool = False,
) -> List[DispersionBatch]:
    """
    Converts arbitrary CSV/JSON payroll rows (`wallet`, `amount` or `amountRaw`, optional `label`)
    into minimal <=20-destination MultiHopper dispersion batches.
    MultiHopper requires distinct wallets within a single `destinations` array and exact `amountRaw` summation.
    - If `merge_duplicate_wallets=True`, multiple line items to the same wallet are summed cleanly.
    - If `merge_duplicate_wallets=False`, duplicate wallets are automatically placed into separate batches so each line item settles distinctly without violating MultiHopper's distinct-wallet rule.
    """
    parsed: List[PayoutRecipient] = []
    for idx, r in enumerate(rows):
        w = str(r.get("wallet", "")).strip()
        if not (32 <= len(w) <= 46):
            raise ValueError(f"Row {idx + 1}: invalid Solana wallet address '{w}'")
        if "amountRaw" in r and r["amountRaw"] not in (None, ""):
            amt_raw = int(str(r["amountRaw"]).strip())
            if amt_raw <= 0:
                raise ValueError(f"Row {idx + 1}: amountRaw must be positive")
        elif "amount" in r and r["amount"] not in (None, ""):
            amt_raw = tokens_to_raw(str(r["amount"]), token_decimals)
        else:
            raise ValueError(f"Row {idx + 1}: missing 'amount' or 'amountRaw'")
        parsed.append(PayoutRecipient(wallet=w, amount_raw=amt_raw, label=str(r.get("label", "")).strip()))

    if not parsed:
        raise ValueError("Payroll manifest is empty")

    expected_total_raw = sum(p.amount_raw for p in parsed)

    if merge_duplicate_wallets:
        merged: Dict[str, PayoutRecipient] = {}
        for p in parsed:
            if p.wallet in merged:
                prev = merged[p.wallet]
                lbl = f"{prev.label}; {p.label}".strip("; ")
                merged[p.wallet] = PayoutRecipient(wallet=p.wallet, amount_raw=prev.amount_raw + p.amount_raw, label=lbl)
            else:
                merged[p.wallet] = p
        parsed = list(merged.values())

    # Greedy bin packing into batches of <= 20 distinct wallets
    buckets: List[List[PayoutRecipient]] = []
    bucket_wallets: List[set] = []
    for p in parsed:
        placed = False
        for b_idx, b_list in enumerate(buckets):
            if len(b_list) < MAX_DESTINATIONS_PER_ROUTE and p.wallet not in bucket_wallets[b_idx]:
                b_list.append(p)
                bucket_wallets[b_idx].add(p.wallet)
                placed = True
                break
        if not placed:
            buckets.append([p])
            bucket_wallets.append({p.wallet})

    batches: List[DispersionBatch] = []
    for idx, b_list in enumerate(buckets, start=1):
        # Deterministic idempotent externalId derived from content hash
        digest = hashlib.sha256(
            json.dumps(
                {"mint": token_mint, "idx": idx, "items": [r.to_api_destination() for r in b_list]},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:12]
        batches.append(
            DispersionBatch(
                batch_index=idx,
                external_id=f"{campaign_prefix}-b{idx:02d}-{digest}",
                token_mint=token_mint,
                token_decimals=token_decimals,
                token_symbol=token_symbol,
                recipients=b_list,
            )
        )

    actual_total_raw = sum(b.total_amount_raw for b in batches)
    if actual_total_raw != expected_total_raw:
        raise AssertionError(f"Amount conservation invariant failed: {actual_total_raw} != {expected_total_raw}")
    return batches


def parse_payroll_csv(csv_text: str) -> List[Dict[str, str]]:
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    return [dict(row) for row in reader]


def verify_webhook_hmac(raw_body: bytes, signature_header: str, webhook_secret: str) -> bool:
    """Verifies HMAC-SHA256 signature on incoming MultiHopper lifecycle webhook POSTs."""
    clean_sig = signature_header.strip()
    if clean_sig.startswith("sha256="):
        clean_sig = clean_sig[len("sha256="):]
    computed = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed.lower(), clean_sig.lower())


class MultiHopperClient:
    """Zero-dependency Python client for MultiHopper Solana API v1 & v2."""

    def __init__(
        self,
        api_key: str,
        environment: str = "devnet",
        timeout: int = 20,
        transport: Optional[Callable[[str, str, Dict[str, str], Optional[bytes]], Tuple[int, bytes]]] = None,
    ):
        self.api_key = api_key.strip()
        env = environment.lower().strip()
        if env not in ("devnet", "mainnet", "production"):
            raise ValueError("environment must be 'devnet' or 'mainnet'")
        self.host = "devnet.multihopper.com" if env == "devnet" else "multihopper.com"
        self.environment = "devnet" if env == "devnet" else "mainnet"
        self.timeout = timeout
        self._transport = transport

    def _url(self, api_path: str, query: Optional[Dict[str, Any]] = None) -> str:
        q = urllib.parse.urlencode({k: v for k, v in (query or {}).items() if v is not None})
        return urllib.parse.urlunparse(("https", self.host, api_path, "", q, ""))

    def _request(
        self,
        method: str,
        api_path: str,
        body: Optional[Dict[str, Any]] = None,
        query: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        url = self._url(api_path, query)
        headers = {
            "x-api-key": self.api_key,
            "Accept": "application/json",
            "User-Agent": "HopperPay-SDK/1.0",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        raw_bytes: Optional[bytes] = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_bytes = json.dumps(body).encode("utf-8")

        if self._transport is not None:
            status, resp_bytes = self._transport(method, url, headers, raw_bytes)
        else:
            req = urllib.request.Request(url, data=raw_bytes, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = resp.status
                    resp_bytes = resp.read()
            except urllib.error.HTTPError as e:
                status = e.code
                resp_bytes = e.read()

        text = resp_bytes.decode("utf-8", "replace")
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            parsed = {"raw": text}

        if status >= 400:
            err_code = str(parsed.get("code") or parsed.get("errorCode") or f"HTTP_{status}")
            err_msg = str(parsed.get("message") or parsed.get("error") or text[:300])
            raise MultiHopperAPIError(status, err_code, err_msg, parsed)
        return parsed

    # ---- v1 Endpoints ----
    def estimate_transfer(
        self,
        token_mint: str,
        amount_raw: int,
        token_decimals: int = 6,
        hops: int = 5,
        destination_count: int = 1,
        arrival_seconds: int = 300,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "tokenMint": token_mint,
            "amountRaw": str(amount_raw),
            "tokenDecimals": token_decimals,
            "hops": hops,
            "arrivalSeconds": arrival_seconds,
        }
        if destination_count > 1:
            body["destinationCount"] = destination_count
        return self._request("POST", "/api/v1/transfers/estimate", body=body)

    def create_transfer(self, payload: Dict[str, Any], idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        idem = idempotency_key or payload.get("externalId") or str(uuid.uuid4())
        return self._request("POST", "/api/v1/transfers", body=payload, idempotency_key=idem)

    def prepare_transfer(self, transfer_id: int) -> Dict[str, Any]:
        return self._request("POST", f"/api/v1/transfers/{transfer_id}/prepare", body={})

    def confirm_broadcast(self, transfer_id: int, signatures_payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/transfers/{transfer_id}/confirm-broadcast",
            body=signatures_payload,
            idempotency_key=str(uuid.uuid4()),
        )

    def get_transfer(self, transfer_id: int) -> Dict[str, Any]:
        return self._request("GET", f"/api/v1/transfers/{transfer_id}")

    def list_transfers(self, status: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/transfers", query={"status": status, "limit": limit})

    def get_hop_library(self, category: Optional[str] = None) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/hop-library", query={"category": category})

    def create_route_template(self, name: str, hops: List[Dict[str, Any]]) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/route-templates", body={"name": name, "route": {"hops": hops}})

    def get_usage(self) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/usage")

    # ---- v2 One-Payment Multisig / Custody Endpoints ----
    def create_v2_one_payment(
        self,
        token_mint: str,
        amount_raw: int,
        recipients: Sequence[PayoutRecipient],
        hops: int = 5,
        arrival_seconds: int = 300,
        refund_wallet: Optional[str] = None,
        external_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "tokenMint": token_mint,
            "amountRaw": str(amount_raw),
            "hops": hops,
            "arrivalSeconds": arrival_seconds,
        }
        if refund_wallet:
            body["refundWallet"] = refund_wallet
        if external_id:
            body["externalId"] = external_id
        if len(recipients) == 1:
            body["recipientWallet"] = recipients[0].wallet
        else:
            body["destinations"] = [r.to_api_destination() for r in recipients]
        return self._request(
            "POST",
            "/api/v2/solana/transfers",
            body=body,
            idempotency_key=external_id or str(uuid.uuid4()),
        )

    def get_v2_transfer(self, transfer_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/api/v2/solana/transfers/{transfer_id}")

    # ---- Crash-Resumable v1 Ordered Deployment Engine ----
    def deploy_batch_resumable(
        self,
        batch: DispersionBatch,
        source_owner: str,
        sign_and_send_confirmed: Callable[[str], str],
        hops: int = 5,
        arrival_seconds: int = 300,
        max_mh041_retries: int = 2,
    ) -> Dict[str, Any]:
        """
        Executes the full MultiHopper v1 non-custodial deployment lifecycle strictly in documented order:
        1. Create transfer quote (idempotent via batch.external_id)
        2. Prepare unsigned tx bundle (auto-requotes with fresh externalId suffix if MH_040 tier boundary crossed;
           halts safely if MH_035 already funded/completed)
        3. Broadcast keeperFundingTx FIRST -> immediately call intermediate confirm-broadcast(routeInitSignatures=[])
        4. Broadcast in strict order waiting for confirmation at each group:
           routeInitTxs -> orchestratorInitTx -> sessionInitTxs -> dispersionInitTxs
        5. Final confirm-broadcast; if MH_041 (multi-destination PDA not yet indexed on-chain), re-calls /prepare
           to broadcast only missing non-null pieces and retries confirm-broadcast.
        """
        create_payload = batch.to_create_payload(source_owner=source_owner, hops=hops, arrival_seconds=arrival_seconds)
        created = self.create_transfer(create_payload)
        transfer_obj = created.get("transfer", created)
        transfer_id = int(transfer_obj["id"])

        try:
            prep = self.prepare_transfer(transfer_id)
        except MultiHopperAPIError as err:
            if err.code == "MH_040":
                # Fee tier crossed since quote -> re-quote with bumped externalId
                requote_payload = dict(create_payload)
                requote_payload["externalId"] = f"{batch.external_id}-rq1"
                created = self.create_transfer(requote_payload)
                transfer_obj = created.get("transfer", created)
                transfer_id = int(transfer_obj["id"])
                prep = self.prepare_transfer(transfer_id)
            elif err.code == "MH_035":
                return {"transferId": transfer_id, "status": "already_finalized", "detail": err.payload}
            else:
                raise

        for attempt in range(max_mh041_retries + 1):
            txs = prep.get("preparedTxs", {})
            resume = txs.get("resume", {})
            if resume.get("nothingToDo"):
                final_resp = self.confirm_broadcast(transfer_id, {"routeInitSignatures": []})
                return {"transferId": transfer_id, "status": "processing", "response": final_resp}

            keeper_sig: Optional[str] = None
            if txs.get("keeperFundingTx"):
                keeper_sig = sign_and_send_confirmed(txs["keeperFundingTx"])
                # Phase 1 intermediate confirm-broadcast immediately after keeperFundingTx
                self.confirm_broadcast(
                    transfer_id,
                    {"routeInitSignatures": [], "keeperFundingSignature": keeper_sig},
                )

            route_sigs: List[str] = []
            for item in txs.get("routeInitTxs") or []:
                b64 = item["base64"] if isinstance(item, dict) else item
                route_sigs.append(sign_and_send_confirmed(b64))

            orch_sig: Optional[str] = None
            if txs.get("orchestratorInitTx"):
                orch_sig = sign_and_send_confirmed(txs["orchestratorInitTx"])

            session_sigs: List[str] = []
            for b64 in txs.get("sessionInitTxs") or []:
                session_sigs.append(sign_and_send_confirmed(b64))

            dispersion_sigs: List[str] = []
            for b64 in txs.get("dispersionInitTxs") or []:
                dispersion_sigs.append(sign_and_send_confirmed(b64))

            final_body: Dict[str, Any] = {"routeInitSignatures": route_sigs}
            if keeper_sig:
                final_body["keeperFundingSignature"] = keeper_sig
            if orch_sig:
                final_body["orchestratorInitSignature"] = orch_sig
            if session_sigs:
                final_body["sessionInitSignatures"] = session_sigs
            if dispersion_sigs:
                final_body["dispersionInitSignatures"] = dispersion_sigs

            try:
                confirmed = self.confirm_broadcast(transfer_id, final_body)
                return {
                    "transferId": transfer_id,
                    "externalId": create_payload["externalId"],
                    "status": confirmed.get("transfer", confirmed).get("status", "processing"),
                    "signatures": final_body,
                    "response": confirmed,
                }
            except MultiHopperAPIError as err:
                if err.code == "MH_041" and attempt < max_mh041_retries:
                    time.sleep(0.5)
                    prep = self.prepare_transfer(transfer_id)
                    continue
                raise

        raise RuntimeError("Exceeded max_mh041_retries during dispersion confirmation")


def main_cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="HopperPay CLI - MultiHopper Solana Treasury & Payroll Splitter")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Split a CSV payroll into <=20-destination MultiHopper batches & simulate savings")
    p_plan.add_argument("--csv", required=True, help="Path to payroll CSV (wallet,amount,label)")
    p_plan.add_argument("--decimals", type=int, default=6)
    p_plan.add_argument("--symbol", default="USDC")
    p_plan.add_argument("--mint", default=USDC_MAINNET_MINT)
    p_plan.add_argument("--token-usd", type=float, default=1.0)
    p_plan.add_argument("--sol-usd", type=float, default=62.0)
    p_plan.add_argument("--hops", type=int, default=5)
    p_plan.add_argument("--source-owner", default="DJt8maTsxroG26TYJQyPDmfTTaTqUL4e3AhW7KQKffhj")

    args = parser.parse_args(argv)
    if args.cmd == "plan":
        with open(args.csv, encoding="utf-8") as f:
            rows = parse_payroll_csv(f.read())
        batches = plan_payroll_batches(
            rows,
            token_mint=args.mint,
            token_decimals=args.decimals,
            token_symbol=args.symbol,
        )
        total_saved_lamports = 0
        out_batches = []
        for b in batches:
            sim = simulate_route_economics(
                amount_raw=b.total_amount_raw,
                token_decimals=b.token_decimals,
                token_usd_price=args.token_usd,
                sol_usd_price=args.sol_usd,
                hops=args.hops,
                destination_count=len(b.recipients),
            )
            total_saved_lamports += sim.sol_saved_lamports
            out_batches.append(
                {
                    "batchIndex": b.batch_index,
                    "externalId": b.external_id,
                    "recipientCount": len(b.recipients),
                    "amountTokens": b.total_amount_tokens,
                    "economics": dataclasses.asdict(sim),
                    "createPayload": b.to_create_payload(source_owner=args.source_owner, hops=args.hops),
                }
            )
        print(
            json.dumps(
                {
                    "totalRecipients": len(rows),
                    "totalBatches": len(batches),
                    "totalSolSaved": round(total_saved_lamports / LAMPORTS_PER_SOL, 6),
                    "batches": out_batches,
                },
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
