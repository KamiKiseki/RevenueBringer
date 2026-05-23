from __future__ import annotations

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


APP_MODULES = [
    "server",
    "models",
    "automation",
    "tracking",
    "scraper",
    "lead_engine",
    "outreach",
    "followup",
    "templates",
]


class ServerSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self._old_env = {
            k: os.environ.get(k)
            for k in [
                "DATABASE_URL",
                "STRIPE_WEBHOOK_SECRET",
                "ADMIN_ACTION_TOKEN",
                "SERVER_DEBUG",
                "FLASK_DEBUG",
            ]
        }
        for key in self._old_env:
            os.environ.pop(key, None)
        db_path = Path(self.tmpdir.name) / "test.db"
        os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
        for module_name in APP_MODULES:
            sys.modules.pop(module_name, None)
        self.models = importlib.import_module("models")
        self.server = importlib.import_module("server")
        self.models.init_db()
        self.server.deliver_paid_lead_package = lambda _lead: None
        self.client = self.server.app.test_client()

    def tearDown(self) -> None:
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for module_name in APP_MODULES:
            sys.modules.pop(module_name, None)
        self.tmpdir.cleanup()

    def _seed_customer(self, *, correlation_id: str = "cid-real", email: str = "victim@example.com") -> None:
        with self.models.get_session() as db:
            lead = self.models.Lead(
                business_name=f"Victim Co {correlation_id}",
                email=email,
                correlation_id=correlation_id,
            )
            db.add(lead)
            db.flush()
            db.add(
                self.models.Agreement(
                    client_name="Victim",
                    client_email=email,
                    business_name=lead.business_name,
                    correlation_id=correlation_id,
                    lead_id=lead.id,
                    signing_status=self.models.AgreementStatus.SIGNED,
                )
            )
            db.commit()

    def _payment_event(self, *, correlation_id: str = "", email: str = "victim@example.com") -> dict:
        metadata = {}
        if correlation_id:
            metadata["correlation_id"] = correlation_id
        return {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_test_123",
                    "payment_intent": "pi_test_123",
                    "amount_total": 30000,
                    "metadata": metadata,
                    "customer_details": {"email": email},
                }
            },
        }

    def _customer_state(self, correlation_id: str) -> tuple[object, object]:
        with self.models.get_session() as db:
            lead = db.query(self.models.Lead).filter(self.models.Lead.correlation_id == correlation_id).first()
            agreement = (
                db.query(self.models.Agreement)
                .filter(self.models.Agreement.correlation_id == correlation_id)
                .first()
            )
            return lead.status, agreement.signing_status

    def test_stripe_webhook_fails_closed_without_secret(self) -> None:
        self._seed_customer()
        self.server.STRIPE_WEBHOOK_SECRET = ""

        response = self.client.post("/webhooks/stripe", json=self._payment_event())

        self.assertEqual(response.status_code, 400)
        lead_status, agreement_status = self._customer_state("cid-real")
        self.assertEqual(lead_status, self.models.LeadStatus.QUEUED)
        self.assertEqual(agreement_status, self.models.AgreementStatus.SIGNED)

    def test_stripe_webhook_requires_correlation_id_instead_of_email_fallback(self) -> None:
        self._seed_customer()
        self.server.STRIPE_WEBHOOK_SECRET = "whsec_test"

        with patch.object(self.server.stripe.Webhook, "construct_event", return_value=self._payment_event()):
            response = self.client.post("/webhooks/stripe", data=b"{}", headers={"Stripe-Signature": "sig"})

        self.assertEqual(response.status_code, 400)
        lead_status, agreement_status = self._customer_state("cid-real")
        self.assertEqual(lead_status, self.models.LeadStatus.QUEUED)
        self.assertEqual(agreement_status, self.models.AgreementStatus.SIGNED)

    def test_admin_sanitize_notes_requires_action_token(self) -> None:
        with self.models.get_session() as db:
            db.add(
                self.models.Lead(
                    business_name="Audit Co",
                    email="audit@example.com",
                    notes="dad note",
                    correlation_id="cid-admin",
                )
            )
            db.commit()

        self.server.ADMIN_ACTION_TOKEN = "secret-token"
        forbidden = self.client.post("/admin/sanitize-notes")
        self.assertEqual(forbidden.status_code, 403)
        with self.models.get_session() as db:
            lead = db.query(self.models.Lead).filter(self.models.Lead.correlation_id == "cid-admin").first()
            self.assertEqual(lead.notes, "dad note")

        allowed = self.client.post("/admin/sanitize-notes", headers={"X-Admin-Action-Token": "secret-token"})
        self.assertEqual(allowed.status_code, 200)
        with self.models.get_session() as db:
            lead = db.query(self.models.Lead).filter(self.models.Lead.correlation_id == "cid-admin").first()
            self.assertEqual(lead.notes, "")

    def test_flask_debug_is_opt_in(self) -> None:
        os.environ.pop("SERVER_DEBUG", None)
        os.environ.pop("FLASK_DEBUG", None)
        self.assertFalse(self.server._flask_debug_enabled())

        os.environ["SERVER_DEBUG"] = "true"
        self.assertTrue(self.server._flask_debug_enabled())


if __name__ == "__main__":
    unittest.main()
