import hashlib
import hmac
import json
import unittest

from hopperpay.sdk import (
    LAMPORTS_PER_SOL,
    MultiHopperAPIError,
    MultiHopperClient,
    SOL_MINT,
    USDC_MAINNET_MINT,
    parse_payroll_csv,
    plan_payroll_batches,
    simulate_route_economics,
    verify_webhook_hmac,
)


def make_wallet(idx: int) -> str:
    # Deterministic 44-char base58-like test pubkey
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    h = hashlib.sha256(f"wallet-{idx}".encode()).digest()
    return "".join(alphabet[b % len(alphabet)] for b in (h + h)[:44])


class HopperPaySDKTests(unittest.TestCase):
    def test_pricing_worked_example_from_docs(self):
        """
        Matches MultiHopper docs concepts/pricing.md worked example:
        2 SOL delivered at $60/SOL ($120), 3 hops, 1 destination ->
        - percent fee (0.5%) = 10,000,000 lamports
        - integrator share (0.25%) = 5,000,000 lamports
        - ramp = (120 - 50) / 450 = 70 / 450 = 0.155556
        - intermediate hops = 2 (single destination: last hop is destination)
        """
        sim = simulate_route_economics(
            amount_raw=2 * LAMPORTS_PER_SOL,
            token_decimals=9,
            token_usd_price=60.0,
            sol_usd_price=60.0,
            hops=3,
            destination_count=1,
        )
        self.assertEqual(sim.usd_delivered, 120.0)
        self.assertEqual(sim.percent_fee_raw, 10_000_000)
        self.assertEqual(sim.integrator_revenue_raw, 5_000_000)
        self.assertEqual(sim.protocol_revenue_raw, 5_000_000)
        self.assertAlmostEqual(sim.hop_ramp, 70.0 / 450.0, places=5)
        self.assertEqual(sim.intermediate_hops, 2)
        self.assertEqual(sim.screening_count, 2)  # paying wallet + 1 destination

    def test_pricing_under_50_usd_zero_hop_fee_and_multi_dest_savings(self):
        sim_small = simulate_route_economics(
            amount_raw=40_000_000,  # 40 USDC
            token_decimals=6,
            token_usd_price=1.0,
            sol_usd_price=62.0,
            hops=5,
            destination_count=1,
        )
        self.assertEqual(sim_small.hop_fee_lamports, 0)

        # 20 destinations * $150 = $3,000 batch vs 20 separate single transfers
        sim_batch = simulate_route_economics(
            amount_raw=3_000_000_000,
            token_decimals=6,
            token_usd_price=1.0,
            sol_usd_price=62.0,
            hops=5,
            destination_count=20,
        )
        self.assertEqual(sim_batch.intermediate_hops, 5)
        self.assertGreater(sim_batch.sol_saved_lamports, 0)
        self.assertGreater(sim_batch.sol_saved_pct, 40.0)

    def test_53_recipient_csv_chunking_and_exact_raw_conservation(self):
        lines = ["wallet,amount,label"]
        for i in range(53):
            lines.append(f"{make_wallet(i)},{10 + (i * 0.123456):.6f},Contributor-{i}")
        rows = parse_payroll_csv("\n".join(lines))
        batches = plan_payroll_batches(rows, token_mint=USDC_MAINNET_MINT, token_decimals=6, token_symbol="USDC")
        self.assertEqual([len(b.recipients) for b in batches], [20, 20, 13])

        for b in batches:
            payload = b.to_create_payload(source_owner=make_wallet(999), hops=6, arrival_seconds=600)
            self.assertNotIn("recipientWallet", payload)
            self.assertEqual(len(payload["destinations"]), len(b.recipients))
            dest_sum = sum(int(d["amountRaw"]) for d in payload["destinations"])
            self.assertEqual(dest_sum, int(payload["amountRaw"]))
            self.assertEqual(len({d["wallet"] for d in payload["destinations"]}), len(b.recipients))

    def test_duplicate_wallets_split_across_batches_or_merged(self):
        w_dup = make_wallet(1)
        rows = [
            {"wallet": w_dup, "amount": "25.50", "label": "Invoice 1"},
            {"wallet": w_dup, "amount": "14.50", "label": "Invoice 2"},
            {"wallet": make_wallet(2), "amount": "10.00", "label": "Reviewer"},
        ]
        # Separate mode keeps distinct line-item payouts by isolating duplicate wallet into Batch 2
        split_batches = plan_payroll_batches(rows, merge_duplicate_wallets=False)
        self.assertEqual(len(split_batches), 2)
        self.assertEqual(len(split_batches[0].recipients), 2)
        self.assertEqual(len(split_batches[1].recipients), 1)  # single recipient uses recipientWallet!
        p2 = split_batches[1].to_create_payload(source_owner=make_wallet(999))
        self.assertEqual(p2["recipientWallet"], w_dup)
        self.assertNotIn("destinations", p2)

        # Merge mode combines duplicate wallet into 1 batch of 2 recipients
        merged_batches = plan_payroll_batches(rows, merge_duplicate_wallets=True)
        self.assertEqual(len(merged_batches), 1)
        self.assertEqual(merged_batches[0].total_amount_raw, 50_000_000)

    def test_resumable_v1_deployment_ordering_mh040_requote_and_mh041_retry(self):
        calls = []
        broadcast_order = []
        state = {"prepare_count": 0, "confirm_finals": 0}

        def fake_transport(method, url, headers, raw_bytes):
            body = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
            calls.append((method, url, body))
            if url.endswith("/api/v1/transfers"):
                tid = 101 if not str(body.get("externalId", "")).endswith("-rq1") else 102
                return 200, json.dumps({"transfer": {"id": tid, "status": "awaiting_signature"}}).encode()
            if url.endswith("/api/v1/transfers/101/prepare"):
                # Simulate MH_040 price crossed tier boundary
                return 409, json.dumps({"code": "MH_040", "message": "Tier crossed since quote"}).encode()
            if url.endswith("/api/v1/transfers/102/prepare"):
                state["prepare_count"] += 1
                if state["prepare_count"] == 1:
                    return 200, json.dumps({
                        "transfer": {"id": 102},
                        "preparedTxs": {
                            "keeperFundingTx": "TX_KEEPER",
                            "routeInitTxs": [{"base64": "TX_ROUTE_1"}],
                            "orchestratorInitTx": "TX_ORCH",
                            "sessionInitTxs": ["TX_SESS_1"],
                            "dispersionInitTxs": ["TX_DISP_1", "TX_DISP_2"],
                            "resume": {"nothingToDo": False},
                        },
                    }).encode()
                else:
                    # On retry after MH_041, only 1 missing dispersion tx remains non-null!
                    return 200, json.dumps({
                        "transfer": {"id": 102},
                        "preparedTxs": {
                            "keeperFundingTx": None,
                            "routeInitTxs": [],
                            "orchestratorInitTx": None,
                            "sessionInitTxs": [],
                            "dispersionInitTxs": ["TX_DISP_2_RETRY"],
                            "resume": {"nothingToDo": False, "keeperAlreadyFunded": True},
                        },
                    }).encode()
            if url.endswith("/api/v1/transfers/102/confirm-broadcast"):
                if body.get("routeInitSignatures") == [] and "keeperFundingSignature" in body:
                    return 200, json.dumps({"transfer": {"id": 102, "status": "keeper_funded"}}).encode()
                state["confirm_finals"] += 1
                if state["confirm_finals"] == 1:
                    return 409, json.dumps({"code": "MH_041", "message": "Dispersion step PDA not confirmed yet"}).encode()
                return 200, json.dumps({"transfer": {"id": 102, "status": "processing"}}).encode()
            raise AssertionError(f"Unexpected URL {url}")

        def fake_signer(b64_tx: str) -> str:
            broadcast_order.append(b64_tx)
            return f"SIG_{b64_tx}"

        client = MultiHopperClient(api_key="mh_test_demo", environment="devnet", transport=fake_transport)
        batches = plan_payroll_batches([
            {"wallet": make_wallet(10), "amount": "100.0"},
            {"wallet": make_wallet(11), "amount": "150.0"},
        ])
        res = client.deploy_batch_resumable(batches[0], source_owner=make_wallet(99), sign_and_send_confirmed=fake_signer)

        self.assertEqual(res["transferId"], 102)
        self.assertEqual(res["status"], "processing")
        # Verify strict broadcast ordering + MH_041 incremental recovery (never double-pays keeperFundingTx!)
        self.assertEqual(
            broadcast_order,
            ["TX_KEEPER", "TX_ROUTE_1", "TX_ORCH", "TX_SESS_1", "TX_DISP_1", "TX_DISP_2", "TX_DISP_2_RETRY"],
        )

    def test_v2_one_payment_and_webhook_hmac(self):
        def fake_transport(method, url, headers, raw_bytes):
            self.assertIn("/api/v2/solana/transfers", url)
            body = json.loads(raw_bytes.decode())
            self.assertEqual(len(body["destinations"]), 2)
            return 200, json.dumps({
                "id": "tr_v2_99",
                "status": "awaiting_payment",
                "payment": {
                    "address": make_wallet(77),
                    "amount": "251250000",
                    "solAmount": "12400000",
                    "payBy": "2026-12-26T00:00:00Z",
                },
            }).encode()

        client = MultiHopperClient(api_key="mh_test_v2", environment="devnet", transport=fake_transport)
        batches = plan_payroll_batches([
            {"wallet": make_wallet(21), "amount": "100.0"},
            {"wallet": make_wallet(22), "amount": "150.0"},
        ])
        v2_res = client.create_v2_one_payment(
            token_mint=USDC_MAINNET_MINT,
            amount_raw=batches[0].total_amount_raw,
            recipients=batches[0].recipients,
            external_id=batches[0].external_id,
        )
        self.assertEqual(v2_res["status"], "awaiting_payment")

        raw_evt = b'{"event":"transfer.completed","transferId":102}'
        secret = "whsec_multihopper_live"
        sig = "sha256=" + hmac.new(secret.encode(), raw_evt, hashlib.sha256).hexdigest()
        self.assertTrue(verify_webhook_hmac(raw_evt, sig, secret))
        self.assertFalse(verify_webhook_hmac(raw_evt, "sha256=deadbeef", secret))


if __name__ == "__main__":
    unittest.main()
