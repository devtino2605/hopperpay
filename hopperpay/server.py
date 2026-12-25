"""
HopperPay Non-Custodial Web Server & MultiHopper API Proxy.
Serves `web/index.html` and exposes local JSON endpoints:
- POST /api/plan        -> Splits CSV/JSON payroll into <=20-destination batches + exact on-chain fee & SOL savings report
- POST /api/mh/estimate -> Proxies POST /api/v1/transfers/estimate to devnet/mainnet MultiHopper
- POST /api/mh/create   -> Proxies POST /api/v1/transfers (v1 self-custody quote)
- POST /api/mh/prepare  -> Proxies POST /api/v1/transfers/:id/prepare
- POST /api/mh/confirm  -> Proxies POST /api/v1/transfers/:id/confirm-broadcast
- POST /api/mh/v2       -> Proxies POST /api/v2/solana/transfers (v2 One-Payment Squads Multisig / Custody mode)
"""
from __future__ import annotations

import dataclasses
import http.server
import json
import os
import urllib.parse
from typing import Any, Dict

from hopperpay.sdk import (
    LAMPORTS_PER_SOL,
    MultiHopperAPIError,
    MultiHopperClient,
    PayoutRecipient,
    USDC_MAINNET_MINT,
    parse_payroll_csv,
    plan_payroll_batches,
    simulate_route_economics,
)

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")


class HopperPayHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return  # quiet clean logging

    def _send_json(self, status: int, data: Dict[str, Any]) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/health":
            self._send_json(200, {"ok": True, "service": "HopperPay", "version": "1.0.0"})
            return
        rel = "index.html" if parsed.path in ("/", "/index.html") else parsed.path.lstrip("/")
        fpath = os.path.normpath(os.path.join(WEB_DIR, rel))
        if not fpath.startswith(WEB_DIR) or not os.path.isfile(fpath):
            self._send_json(404, {"error": "not_found"})
            return
        ctype = "text/html; charset=utf-8"
        if fpath.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif fpath.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        data = open(fpath, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception as e:
            self._send_json(400, {"error": f"Invalid JSON: {e}"})
            return

        try:
            if parsed.path == "/api/plan":
                rows = body.get("rows")
                if not rows and body.get("csvText"):
                    rows = parse_payroll_csv(str(body["csvText"]))
                token_mint = str(body.get("tokenMint") or USDC_MAINNET_MINT)
                token_decimals = int(body.get("tokenDecimals", 6))
                token_symbol = str(body.get("tokenSymbol") or "USDC")
                token_usd = float(body.get("tokenUsdPrice", 1.0))
                sol_usd = float(body.get("solUsdPrice", 62.0))
                hops = int(body.get("hops", 5))
                arrival = int(body.get("arrivalSeconds", 300))
                source_owner = str(body.get("sourceOwner") or "DJt8maTsxroG26TYJQyPDmfTTaTqUL4e3AhW7KQKffhj")
                merge_dups = bool(body.get("mergeDuplicates", False))

                batches = plan_payroll_batches(
                    rows or [],
                    token_mint=token_mint,
                    token_decimals=token_decimals,
                    token_symbol=token_symbol,
                    merge_duplicate_wallets=merge_dups,
                )
                total_raw = 0
                total_int_rev_raw = 0
                total_sol_lamports = 0
                total_baseline_lamports = 0
                batch_cards = []
                for b in batches:
                    sim = simulate_route_economics(
                        amount_raw=b.total_amount_raw,
                        token_decimals=token_decimals,
                        token_usd_price=token_usd,
                        sol_usd_price=sol_usd,
                        hops=hops,
                        destination_count=len(b.recipients),
                    )
                    total_raw += b.total_amount_raw
                    total_int_rev_raw += sim.integrator_revenue_raw
                    total_sol_lamports += sim.total_sol_overhead_lamports
                    total_baseline_lamports += sim.single_route_equivalent_sol_lamports
                    batch_cards.append({
                        "batchIndex": b.batch_index,
                        "externalId": b.external_id,
                        "recipientCount": len(b.recipients),
                        "amountRaw": str(b.total_amount_raw),
                        "amountTokens": b.total_amount_tokens,
                        "economics": dataclasses.asdict(sim),
                        "v1CreatePayload": b.to_create_payload(
                            source_owner=source_owner,
                            hops=hops,
                            arrival_seconds=arrival,
                        ),
                    })
                saved_lamports = max(0, total_baseline_lamports - total_sol_lamports)
                saved_pct = (saved_lamports / total_baseline_lamports * 100.0) if total_baseline_lamports > 0 else 0.0
                self._send_json(200, {
                    "ok": True,
                    "summary": {
                        "totalLineItems": len(rows or []),
                        "totalBatches": len(batches),
                        "totalAmountRaw": str(total_raw),
                        "integratorRevenueRaw": str(total_int_rev_raw),
                        "totalSolOverhead": round(total_sol_lamports / LAMPORTS_PER_SOL, 6),
                        "singleRouteBaselineSol": round(total_baseline_lamports / LAMPORTS_PER_SOL, 6),
                        "solSaved": round(saved_lamports / LAMPORTS_PER_SOL, 6),
                        "solSavedPct": round(saved_pct, 2),
                    },
                    "batches": batch_cards,
                })
                return

            if parsed.path.startswith("/api/mh/"):
                api_key = str(body.get("apiKey") or os.environ.get("MULTIHOPPER_API_KEY") or "").strip()
                if not api_key:
                    self._send_json(400, {"error": "Missing MultiHopper apiKey (mh_test_... or mh_live_...)"})
                    return
                env = str(body.get("environment") or "devnet")
                client = MultiHopperClient(api_key=api_key, environment=env)

                if parsed.path == "/api/mh/estimate":
                    resp = client.estimate_transfer(
                        token_mint=str(body["tokenMint"]),
                        amount_raw=int(body["amountRaw"]),
                        token_decimals=int(body.get("tokenDecimals", 6)),
                        hops=int(body.get("hops", 5)),
                        destination_count=int(body.get("destinationCount", 1)),
                        arrival_seconds=int(body.get("arrivalSeconds", 300)),
                    )
                    self._send_json(200, {"ok": True, "data": resp})
                    return

                if parsed.path == "/api/mh/create":
                    resp = client.create_transfer(body["payload"])
                    self._send_json(200, {"ok": True, "data": resp})
                    return

                if parsed.path == "/api/mh/prepare":
                    resp = client.prepare_transfer(int(body["transferId"]))
                    self._send_json(200, {"ok": True, "data": resp})
                    return

                if parsed.path == "/api/mh/confirm":
                    resp = client.confirm_broadcast(int(body["transferId"]), body["signatures"])
                    self._send_json(200, {"ok": True, "data": resp})
                    return

                if parsed.path == "/api/mh/v2":
                    recs = [
                        PayoutRecipient(wallet=d["wallet"], amount_raw=int(d["amountRaw"]))
                        for d in body["destinations"]
                    ]
                    resp = client.create_v2_one_payment(
                        token_mint=str(body["tokenMint"]),
                        amount_raw=int(body["amountRaw"]),
                        recipients=recs,
                        hops=int(body.get("hops", 5)),
                        arrival_seconds=int(body.get("arrivalSeconds", 300)),
                        refund_wallet=body.get("refundWallet"),
                        external_id=body.get("externalId"),
                    )
                    self._send_json(200, {"ok": True, "data": resp})
                    return

            self._send_json(404, {"error": "unknown_endpoint"})
        except MultiHopperAPIError as e:
            self._send_json(e.status_code, {"error": e.message, "code": e.code, "details": e.payload})
        except Exception as e:
            self._send_json(400, {"error": str(e)})


def run_server(host: str = "127.0.0.1", port: int = 8788) -> None:
    srv = http.server.ThreadingHTTPServer((host, port), HopperPayHandler)
    print(f"HopperPay running on http://{host}:{port}")
    srv.serve_forever()


if __name__ == "__main__":
    run_server()
