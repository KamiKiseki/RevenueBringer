import os
import tempfile
import unittest
from unittest.mock import patch

db_file = tempfile.NamedTemporaryFile(delete=False)
db_file.close()

os.environ["DATABASE_URL"] = f"sqlite:///{db_file.name}"
os.environ["VOICE_NOTIFICATION_MODE"] = "false"

import server
from models import Agreement, AgreementStatus, Base, Lead, LeadStatus, engine, get_session, init_db


def _checkout_completed_event(
    *,
    correlation_id: str | None = "cid-real",
    client_reference_id: str | None = "cid-real",
    customer_email: str = "owner@example.com",
) -> dict:
    metadata = {}
    if correlation_id is not None:
        metadata["correlation_id"] = correlation_id
    session_obj = {
        "id": "cs_test_123",
        "payment_intent": "pi_test_123",
        "amount_total": 30000,
        "metadata": metadata,
        "customer_details": {"email": customer_email},
    }
    if client_reference_id is not None:
        session_obj["client_reference_id"] = client_reference_id
    return {"type": "checkout.session.completed", "data": {"object": session_obj}}


class ServerSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        Base.metadata.drop_all(engine)
        init_db()
        server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        server.ADMIN_ACTION_TOKEN = "admin-secret"
        self.client = server.app.test_client()

    def tearDown(self) -> None:
        server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        server.ADMIN_ACTION_TOKEN = ""

    def _seed_paid_flow(self, correlation_id: str = "cid-real", email: str = "owner@example.com") -> None:
        with get_session() as db:
            lead = Lead(
                business_name=f"HVAC {correlation_id}",
                owner_name="Owner",
                email=email,
                correlation_id=correlation_id,
            )
            agreement = Agreement(
                client_name="Owner",
                client_email=email,
                business_name=lead.business_name,
                correlation_id=correlation_id,
                signing_status=AgreementStatus.SIGNED,
            )
            db.add_all([lead, agreement])
            db.commit()

    def _agreement_status(self, correlation_id: str) -> AgreementStatus:
        with get_session() as db:
            return db.query(Agreement).filter(Agreement.correlation_id == correlation_id).one().signing_status

    def _lead_status(self, correlation_id: str) -> LeadStatus:
        with get_session() as db:
            return db.query(Lead).filter(Lead.correlation_id == correlation_id).one().status

    def test_stripe_webhook_rejects_unsigned_payload_when_secret_missing(self) -> None:
        self._seed_paid_flow()
        server.STRIPE_WEBHOOK_SECRET = ""

        response = self.client.post("/webhooks/stripe", json=_checkout_completed_event())

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._agreement_status("cid-real"), AgreementStatus.SIGNED)
        self.assertEqual(self._lead_status("cid-real"), LeadStatus.QUEUED)

    def test_stripe_webhook_does_not_reconcile_payments_by_email_only(self) -> None:
        self._seed_paid_flow(correlation_id="cid-real", email="shared@example.com")
        event = _checkout_completed_event(
            correlation_id=None,
            client_reference_id=None,
            customer_email="shared@example.com",
        )

        with patch.object(server.stripe.Webhook, "construct_event", return_value=event):
            response = self.client.post(
                "/webhooks/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "signed"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._agreement_status("cid-real"), AgreementStatus.SIGNED)
        self.assertEqual(self._lead_status("cid-real"), LeadStatus.QUEUED)

    def test_stripe_webhook_reconciles_by_correlation_id(self) -> None:
        self._seed_paid_flow(correlation_id="cid-real", email="owner@example.com")
        event = _checkout_completed_event(
            correlation_id="cid-real",
            client_reference_id="cid-real",
            customer_email="owner@example.com",
        )

        with patch.object(server.stripe.Webhook, "construct_event", return_value=event):
            response = self.client.post(
                "/webhooks/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "signed"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._agreement_status("cid-real"), AgreementStatus.PAID)
        self.assertEqual(self._lead_status("cid-real"), LeadStatus.ACTIVE_CLIENT)

    def test_admin_sanitize_notes_requires_action_token(self) -> None:
        with get_session() as db:
            db.add(
                Lead(
                    business_name="Sensitive Notes Co",
                    email="notes@example.com",
                    notes="legacy dad reference",
                )
            )
            db.commit()

        response = self.client.post("/admin/sanitize-notes")

        self.assertEqual(response.status_code, 403)
        with get_session() as db:
            lead = db.query(Lead).filter(Lead.business_name == "Sensitive Notes Co").one()
            self.assertEqual(lead.notes, "legacy dad reference")

    def test_admin_sanitize_notes_accepts_valid_action_token(self) -> None:
        with get_session() as db:
            db.add(
                Lead(
                    business_name="Authorized Notes Co",
                    email="authorized@example.com",
                    notes="legacy dad reference",
                )
            )
            db.commit()

        response = self.client.post(
            "/admin/sanitize-notes",
            headers={"X-Admin-Action-Token": "admin-secret"},
        )

        self.assertEqual(response.status_code, 200)
        with get_session() as db:
            lead = db.query(Lead).filter(Lead.business_name == "Authorized Notes Co").one()
            self.assertEqual(lead.notes, "")

    def test_flask_debug_mode_is_opt_in(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(server._flask_debug_enabled())
        with patch.dict(os.environ, {"SERVER_DEBUG": "true"}, clear=True):
            self.assertTrue(server._flask_debug_enabled())


if __name__ == "__main__":
    unittest.main()
