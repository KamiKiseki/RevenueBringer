from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch


_TMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP.name, 'security.db')}"
os.environ.setdefault("STRIPE_API_KEY", "sk_test_dummy")

import server  # noqa: E402
from models import (  # noqa: E402
    Agreement,
    AgreementStatus,
    Base,
    Lead,
    LeadStatus,
    engine,
    get_session,
    init_db,
)


class ServerSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        Base.metadata.drop_all(engine)
        init_db()
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
        server.STRIPE_WEBHOOK_SECRET = ""
        for name in (
            "ADMIN_API_TOKEN",
            "WEBHOOK_SHARED_SECRET",
            "INTERNAL_WEBHOOK_SECRET",
            "OFFER_SELECTION_WEBHOOK_SECRET",
            "VAPI_WEBHOOK_SECRET",
            "PANDADOC_WEBHOOK_SECRET",
            "SERVER_DEBUG",
            "FLASK_DEBUG",
        ):
            os.environ.pop(name, None)

    def _insert_lead_and_agreement(self, *, correlation_id: str = "cid-123") -> None:
        with get_session() as db:
            lead = Lead(
                business_name="Acme HVAC",
                email="owner@example.com",
                correlation_id=correlation_id,
                status=LeadStatus.EMAILED,
            )
            agreement = Agreement(
                client_name="Acme Owner",
                client_email="owner@example.com",
                business_name="Acme HVAC",
                correlation_id=correlation_id,
                lead_id=1,
                signing_status=AgreementStatus.SENT,
                offer_kind="trial_14",
                stripe_plan_amount_cents=30000,
            )
            db.add(lead)
            db.flush()
            agreement.lead_id = lead.id
            db.add(agreement)
            db.commit()

    def _stripe_event(
        self,
        *,
        correlation_id: str | None = "cid-123",
        amount_total: int = 30000,
        payment_status: str = "paid",
    ) -> dict:
        metadata = {}
        if correlation_id is not None:
            metadata["correlation_id"] = correlation_id
        return {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_123",
                    "payment_intent": "pi_test_123",
                    "amount_total": amount_total,
                    "payment_status": payment_status,
                    "client_reference_id": correlation_id or "",
                    "customer_details": {"email": "owner@example.com"},
                    "metadata": metadata,
                }
            },
        }

    def test_stripe_webhook_fails_closed_without_secret(self) -> None:
        response = self.client.post("/webhooks/stripe", json=self._stripe_event())
        self.assertEqual(response.status_code, 503)

    def test_stripe_webhook_does_not_fall_back_to_email_matching(self) -> None:
        self._insert_lead_and_agreement()
        server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        event = self._stripe_event(correlation_id=None)

        with patch.object(server.stripe.Webhook, "construct_event", return_value=event):
            response = self.client.post(
                "/webhooks/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "sig"},
            )

        self.assertEqual(response.status_code, 400)
        with get_session() as db:
            agreement = db.query(Agreement).filter(Agreement.client_email == "owner@example.com").one()
            lead = db.query(Lead).filter(Lead.email == "owner@example.com").one()
            self.assertEqual(agreement.signing_status, AgreementStatus.SENT)
            self.assertEqual(lead.status, LeadStatus.EMAILED)

    def test_stripe_webhook_rejects_amount_mismatch(self) -> None:
        self._insert_lead_and_agreement()
        server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        event = self._stripe_event(amount_total=1)

        with patch.object(server.stripe.Webhook, "construct_event", return_value=event):
            response = self.client.post(
                "/webhooks/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "sig"},
            )

        self.assertEqual(response.status_code, 400)
        with get_session() as db:
            agreement = db.query(Agreement).filter(Agreement.correlation_id == "cid-123").one()
            lead = db.query(Lead).filter(Lead.correlation_id == "cid-123").one()
            self.assertEqual(agreement.signing_status, AgreementStatus.SENT)
            self.assertEqual(lead.status, LeadStatus.EMAILED)

    def test_stripe_webhook_marks_only_matching_paid_correlation(self) -> None:
        self._insert_lead_and_agreement()
        server.STRIPE_WEBHOOK_SECRET = "whsec_test"

        with patch.object(server.stripe.Webhook, "construct_event", return_value=self._stripe_event()):
            response = self.client.post(
                "/webhooks/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "sig"},
            )

        self.assertEqual(response.status_code, 200)
        with get_session() as db:
            agreement = db.query(Agreement).filter(Agreement.correlation_id == "cid-123").one()
            lead = db.query(Lead).filter(Lead.correlation_id == "cid-123").one()
            self.assertEqual(agreement.signing_status, AgreementStatus.PAID)
            self.assertEqual(agreement.stripe_transaction_id, "pi_test_123")
            self.assertEqual(lead.status, LeadStatus.ACTIVE_CLIENT)

    def test_admin_endpoints_require_configured_token(self) -> None:
        response = self.client.post("/automation/run-once", json={"simulate": True})
        self.assertEqual(response.status_code, 503)

        os.environ["ADMIN_API_TOKEN"] = "admin-secret"
        response = self.client.post(
            "/automation/run-once",
            json={"simulate": True},
            headers={"X-Admin-Token": "wrong"},
        )
        self.assertEqual(response.status_code, 401)

    def test_internal_webhooks_require_shared_secret(self) -> None:
        response = self.client.post("/webhooks/pandadoc", json={})
        self.assertEqual(response.status_code, 503)

        os.environ["WEBHOOK_SHARED_SECRET"] = "webhook-secret"
        response = self.client.post(
            "/webhooks/pandadoc",
            json={},
            headers={"X-Webhook-Secret": "wrong"},
        )
        self.assertEqual(response.status_code, 401)

        response = self.client.post(
            "/webhooks/pandadoc",
            json={},
            headers={"X-Webhook-Secret": "webhook-secret"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])

    def test_flask_debug_defaults_off(self) -> None:
        self.assertFalse(server._flask_debug_enabled())
        os.environ["SERVER_DEBUG"] = "true"
        self.assertTrue(server._flask_debug_enabled())


if __name__ == "__main__":
    unittest.main()
