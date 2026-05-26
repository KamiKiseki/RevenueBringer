from __future__ import annotations

import importlib
import os
import sys
import tempfile
import unittest
from unittest import mock


MODULES_TO_RELOAD = [
    "server",
    "models",
    "automation",
    "tracking",
    "lead_engine",
    "followup",
    "outreach",
    "payments",
]


def _fresh_server(**env):
    for name in MODULES_TO_RELOAD:
        sys.modules.pop(name, None)
    tempdir = tempfile.TemporaryDirectory()
    db_path = os.path.join(tempdir.name, "test.db")
    patcher = mock.patch.dict(
        os.environ,
        {
            "DATABASE_URL": f"sqlite:///{db_path}",
            "STRIPE_WEBHOOK_SECRET": "whsec_test",
            "ADMIN_ACTION_TOKEN": "admin-secret",
            "WEBHOOK_SHARED_SECRET": "webhook-secret",
            "VAPI_WEBHOOK_TOKEN": "vapi-secret",
            "PANDADOC_WEBHOOK_SECRET": "pandadoc-secret",
            **env,
        },
        clear=False,
    )
    patcher.start()
    server = importlib.import_module("server")
    server.init_db()
    return server, tempdir, patcher


class ServerSecurityTest(unittest.TestCase):
    def tearDown(self):
        for name in MODULES_TO_RELOAD:
            sys.modules.pop(name, None)

    def _load(self, **env):
        server, tempdir, patcher = _fresh_server(**env)
        self.addCleanup(patcher.stop)
        self.addCleanup(tempdir.cleanup)
        return server

    def _seed_paid_candidate(self, server, *, correlation_id="cid_123", email="owner@example.com", amount=30000):
        with server.get_session() as db:
            lead = server.Lead(
                business_name=f"Test HVAC {correlation_id}",
                email=email,
                correlation_id=correlation_id,
            )
            db.add(lead)
            db.flush()
            agreement = server.Agreement(
                client_name="Test Owner",
                client_email=email,
                business_name=lead.business_name,
                correlation_id=correlation_id,
                lead_id=lead.id,
                signing_status=server.AgreementStatus.SIGNED,
                offer_kind="trial_14",
                stripe_plan_amount_cents=amount,
            )
            db.add(agreement)
            db.commit()
            return lead.id, agreement.id

    def test_stripe_webhook_fails_closed_without_secret(self):
        server = self._load(STRIPE_WEBHOOK_SECRET="")
        server.STRIPE_WEBHOOK_SECRET = ""
        lead_id, agreement_id = self._seed_paid_candidate(server)

        response = server.app.test_client().post(
            "/webhooks/stripe",
            json={
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "metadata": {"correlation_id": "cid_123"},
                        "payment_status": "paid",
                        "amount_total": 30000,
                    }
                },
            },
        )

        self.assertEqual(response.status_code, 503)
        with server.get_session() as db:
            self.assertEqual(db.get(server.Lead, lead_id).status, server.LeadStatus.QUEUED)
            self.assertEqual(db.get(server.Agreement, agreement_id).signing_status, server.AgreementStatus.SIGNED)

    def test_stripe_webhook_rejects_email_only_payment_match(self):
        server = self._load()
        lead_id, agreement_id = self._seed_paid_candidate(server)
        event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "metadata": {},
                    "customer_details": {"email": "owner@example.com"},
                    "payment_status": "paid",
                    "amount_total": 30000,
                    "payment_intent": "pi_missing_correlation",
                }
            },
        }

        with mock.patch.object(server.stripe.Webhook, "construct_event", return_value=event):
            response = server.app.test_client().post(
                "/webhooks/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "test"},
            )

        self.assertEqual(response.status_code, 400)
        with server.get_session() as db:
            self.assertEqual(db.get(server.Lead, lead_id).status, server.LeadStatus.QUEUED)
            self.assertEqual(db.get(server.Agreement, agreement_id).signing_status, server.AgreementStatus.SIGNED)

    def test_stripe_webhook_rejects_amount_mismatch(self):
        server = self._load()
        lead_id, agreement_id = self._seed_paid_candidate(server)
        event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "metadata": {"correlation_id": "cid_123"},
                    "client_reference_id": "cid_123",
                    "payment_status": "paid",
                    "amount_total": 1,
                    "payment_intent": "pi_wrong_amount",
                }
            },
        }

        with mock.patch.object(server.stripe.Webhook, "construct_event", return_value=event):
            response = server.app.test_client().post(
                "/webhooks/stripe",
                data=b"{}",
                headers={"Stripe-Signature": "test"},
            )

        self.assertEqual(response.status_code, 400)
        with server.get_session() as db:
            self.assertEqual(db.get(server.Lead, lead_id).status, server.LeadStatus.QUEUED)
            self.assertEqual(db.get(server.Agreement, agreement_id).signing_status, server.AgreementStatus.SIGNED)

    def test_stripe_webhook_is_idempotent_for_fulfillment(self):
        server = self._load()
        self._seed_paid_candidate(server)
        event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "metadata": {"correlation_id": "cid_123"},
                    "client_reference_id": "cid_123",
                    "payment_status": "paid",
                    "amount_total": 30000,
                    "payment_intent": "pi_once",
                }
            },
        }
        client = server.app.test_client()

        with (
            mock.patch.object(server.stripe.Webhook, "construct_event", return_value=event),
            mock.patch.object(server, "deliver_paid_lead_package") as deliver,
        ):
            first = client.post("/webhooks/stripe", data=b"{}", headers={"Stripe-Signature": "test"})
            second = client.post("/webhooks/stripe", data=b"{}", headers={"Stripe-Signature": "test"})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(deliver.call_count, 1)

    def test_admin_sanitize_requires_action_token(self):
        server = self._load()
        with server.get_session() as db:
            lead = server.Lead(business_name="Notes Test HVAC", notes="dad private note")
            db.add(lead)
            db.commit()
            lead_id = lead.id

        client = server.app.test_client()
        unauthorized = client.post("/admin/sanitize-notes")
        self.assertEqual(unauthorized.status_code, 401)
        with server.get_session() as db:
            self.assertEqual(db.get(server.Lead, lead_id).notes, "dad private note")

        authorized = client.post("/admin/sanitize-notes", headers={"Authorization": "Bearer admin-secret"})
        self.assertEqual(authorized.status_code, 200)
        with server.get_session() as db:
            self.assertEqual(db.get(server.Lead, lead_id).notes, "")

    def test_debug_mode_defaults_off(self):
        server = self._load(SERVER_DEBUG="", FLASK_DEBUG="")
        self.assertFalse(server._flask_debug_enabled())
        with mock.patch.dict(os.environ, {"SERVER_DEBUG": "true"}, clear=False):
            self.assertTrue(server._flask_debug_enabled())


class ModelConfigTest(unittest.TestCase):
    def tearDown(self):
        sys.modules.pop("models", None)

    def test_hosted_environment_requires_database_url(self):
        sys.modules.pop("models", None)
        with mock.patch.dict(os.environ, {"RAILWAY_ENVIRONMENT_NAME": "production"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is required"):
                importlib.import_module("models")


if __name__ == "__main__":
    unittest.main()
