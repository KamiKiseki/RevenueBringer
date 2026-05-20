from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock


fd, db_path = tempfile.mkstemp(prefix="server-security-", suffix=".db")
os.close(fd)
os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"

import server  # noqa: E402
from models import Agreement, AgreementStatus, Lead, LeadStatus, get_session, init_db  # noqa: E402


class ServerSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def setUp(self) -> None:
        self.client = server.app.test_client()
        with get_session() as db:
            db.query(Agreement).delete()
            db.query(Lead).delete()
            db.commit()

    def test_flask_debug_is_default_off_and_explicit_opt_in(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(server._flask_debug_enabled())
        with mock.patch.dict(os.environ, {"SERVER_DEBUG": "true"}, clear=True):
            self.assertTrue(server._flask_debug_enabled())
        with mock.patch.dict(os.environ, {"SERVER_DEBUG": "0", "FLASK_DEBUG": "1"}, clear=True):
            self.assertFalse(server._flask_debug_enabled())

    def test_admin_sanitize_notes_fails_closed_without_token_config(self) -> None:
        old_token = server.ADMIN_ACTION_TOKEN
        server.ADMIN_ACTION_TOKEN = ""
        try:
            resp = self.client.post("/admin/sanitize-notes")
        finally:
            server.ADMIN_ACTION_TOKEN = old_token
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()["error"], "admin action token not configured")

    def test_admin_sanitize_notes_requires_matching_token(self) -> None:
        old_token = server.ADMIN_ACTION_TOKEN
        server.ADMIN_ACTION_TOKEN = "expected-token"
        try:
            resp = self.client.post("/admin/sanitize-notes", headers={"X-Admin-Action-Token": "wrong"})
        finally:
            server.ADMIN_ACTION_TOKEN = old_token
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["error"], "forbidden")

    def test_stripe_webhook_fails_closed_without_secret(self) -> None:
        old_secret = server.STRIPE_WEBHOOK_SECRET
        server.STRIPE_WEBHOOK_SECRET = ""
        try:
            resp = self.client.post(
                "/webhooks/stripe",
                data=b'{"type":"checkout.session.completed"}',
                headers={"Content-Type": "application/json"},
            )
        finally:
            server.STRIPE_WEBHOOK_SECRET = old_secret
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()["error"], "stripe webhook secret not configured")

    def test_stripe_completion_requires_correlation_id_not_email_fallback(self) -> None:
        with get_session() as db:
            lead = Lead(
                business_name="Same Email HVAC",
                email="owner@example.com",
                correlation_id="real-correlation",
                status=LeadStatus.EMAILED,
            )
            agreement = Agreement(
                client_name="Owner",
                client_email="owner@example.com",
                business_name="Same Email HVAC",
                correlation_id="real-correlation",
                signing_status=AgreementStatus.SIGNED,
            )
            db.add_all([lead, agreement])
            db.commit()

        event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_missing_cid",
                    "metadata": {},
                    "customer_details": {"email": "owner@example.com"},
                    "amount_total": 30000,
                    "payment_intent": "pi_test",
                }
            },
        }
        old_secret = server.STRIPE_WEBHOOK_SECRET
        server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            with mock.patch.object(server.stripe.Webhook, "construct_event", return_value=event):
                resp = self.client.post(
                    "/webhooks/stripe",
                    data=b"{}",
                    headers={"Stripe-Signature": "signed"},
                )
        finally:
            server.STRIPE_WEBHOOK_SECRET = old_secret

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["error"], "missing correlation_id")
        with get_session() as db:
            lead = db.query(Lead).filter(Lead.business_name == "Same Email HVAC").one()
            agreement = db.query(Agreement).filter(Agreement.correlation_id == "real-correlation").one()
            self.assertEqual(lead.status, LeadStatus.EMAILED)
            self.assertEqual(agreement.signing_status, AgreementStatus.SIGNED)


if __name__ == "__main__":
    unittest.main()
