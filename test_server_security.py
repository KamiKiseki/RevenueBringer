from __future__ import annotations

import os
import tempfile
import unittest

_db_fd, _db_path = tempfile.mkstemp(prefix="server-security-", suffix=".db")
os.close(_db_fd)
os.environ["DATABASE_URL"] = f"sqlite:///{_db_path}"
os.environ.setdefault("STRIPE_API_KEY", "sk_test_placeholder")

import server  # noqa: E402
from models import Agreement, AgreementStatus, Base, Lead, LeadStatus, engine, get_session  # noqa: E402


class ServerSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        server.app.config.update(TESTING=True)
        server.STRIPE_WEBHOOK_SECRET = ""
        server.ADMIN_ACTION_TOKEN = ""
        self.client = server.app.test_client()

    def _seed_paid_flow_records(self, correlation_id: str = "cid-secure", email: str = "client@example.com") -> None:
        with get_session() as db:
            lead = Lead(
                business_name=f"Client {correlation_id}",
                email=email,
                correlation_id=correlation_id,
                status=LeadStatus.EMAILED,
            )
            agreement = Agreement(
                client_name="Client",
                client_email=email,
                business_name=lead.business_name,
                correlation_id=correlation_id,
                signing_status=AgreementStatus.SENT,
            )
            db.add(lead)
            db.add(agreement)
            db.commit()

    def test_stripe_webhook_rejects_unsigned_payload_when_secret_missing(self) -> None:
        self._seed_paid_flow_records()

        response = self.client.post(
            "/webhooks/stripe",
            json={
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "metadata": {"correlation_id": "cid-secure"},
                        "payment_intent": "pi_forged",
                        "amount_total": 50000,
                    }
                },
            },
        )

        self.assertEqual(response.status_code, 503)
        with get_session() as db:
            agreement = db.query(Agreement).filter(Agreement.correlation_id == "cid-secure").one()
            lead = db.query(Lead).filter(Lead.correlation_id == "cid-secure").one()
            self.assertEqual(agreement.signing_status, AgreementStatus.SENT)
            self.assertEqual(lead.status, LeadStatus.EMAILED)

    def test_stripe_webhook_ignores_completed_session_without_correlation_id(self) -> None:
        self._seed_paid_flow_records(correlation_id="cid-email-only", email="same@example.com")
        server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        original_construct_event = server.stripe.Webhook.construct_event
        server.stripe.Webhook.construct_event = staticmethod(
            lambda _payload, _signature, _secret: {
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "customer_details": {"email": "same@example.com"},
                        "metadata": {},
                        "payment_intent": "pi_email_only",
                        "amount_total": 30000,
                    }
                },
            }
        )
        try:
            response = self.client.post("/webhooks/stripe", data=b"{}", headers={"Stripe-Signature": "sig"})
        finally:
            server.stripe.Webhook.construct_event = original_construct_event

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ignored"])
        with get_session() as db:
            agreement = db.query(Agreement).filter(Agreement.correlation_id == "cid-email-only").one()
            lead = db.query(Lead).filter(Lead.correlation_id == "cid-email-only").one()
            self.assertEqual(agreement.signing_status, AgreementStatus.SENT)
            self.assertEqual(lead.status, LeadStatus.EMAILED)

    def test_pandadoc_incomplete_event_does_not_mark_agreement_signed(self) -> None:
        self._seed_paid_flow_records(correlation_id="cid-pandadoc", email="panda@example.com")
        with get_session() as db:
            agreement = db.query(Agreement).filter(Agreement.correlation_id == "cid-pandadoc").one()
            agreement.pandadoc_id = "doc_123"
            db.add(agreement)
            db.commit()

        checkout_calls: list[str] = []
        original_checkout = server.create_automated_checkout
        server.create_automated_checkout = lambda agreement: checkout_calls.append(agreement.correlation_id) or "https://pay"
        try:
            response = self.client.post(
                "/webhooks/pandadoc",
                json={"event_type": "document.incomplete", "data": {"id": "doc_123", "status": "sent"}},
            )
        finally:
            server.create_automated_checkout = original_checkout

        self.assertEqual(response.status_code, 200)
        self.assertEqual(checkout_calls, [])
        with get_session() as db:
            agreement = db.query(Agreement).filter(Agreement.correlation_id == "cid-pandadoc").one()
            self.assertEqual(agreement.signing_status, AgreementStatus.SENT)

    def test_admin_sanitize_requires_action_token_before_wiping_notes(self) -> None:
        with get_session() as db:
            db.add(Lead(business_name="Sensitive Notes", notes="family context", correlation_id="cid-notes"))
            db.commit()

        missing_config = self.client.post("/admin/sanitize-notes")
        self.assertEqual(missing_config.status_code, 503)
        server.ADMIN_ACTION_TOKEN = "super-secret"
        missing_token = self.client.post("/admin/sanitize-notes")
        self.assertEqual(missing_token.status_code, 401)
        with get_session() as db:
            lead = db.query(Lead).filter(Lead.correlation_id == "cid-notes").one()
            self.assertEqual(lead.notes, "family context")

        authorized = self.client.post("/admin/sanitize-notes", headers={"X-Admin-Action-Token": "super-secret"})
        self.assertEqual(authorized.status_code, 200)
        with get_session() as db:
            lead = db.query(Lead).filter(Lead.correlation_id == "cid-notes").one()
            self.assertEqual(lead.notes, "")


if __name__ == "__main__":
    unittest.main()
