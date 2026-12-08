import importlib
import os
import unittest
from unittest.mock import patch

import config.database as database
import middleware.auth as auth
from routes.billing import _allow_direct_credit_fallback
from routes.sessions import StartSessionRequest, _normalize_battery_charge_percent


class SessionBatteryTests(unittest.TestCase):
    def test_start_session_accepts_battery_charge_percent(self):
        request = StartSessionRequest(
            connector_id=1,
            battery_charge_percent=72.5,
        )
        self.assertEqual(request.battery_charge_percent, 72.5)

    def test_battery_charge_percent_is_clamped_to_0_100(self):
        self.assertEqual(_normalize_battery_charge_percent(150), 100.0)
        self.assertEqual(_normalize_battery_charge_percent(-10), 0.0)
        self.assertEqual(_normalize_battery_charge_percent(45.25), 45.25)

    def test_local_dev_defaults_work_without_extra_env(self):
        with patch.dict(os.environ, {
            "JWT_SECRET": "",
            "DATABASE_URL": "",
            "POSTGRES_URL": "",
            "APP_ENV": "development",
            "ENVIRONMENT": "",
            "PHONEPE_ENV": "sandbox",
            "ALLOW_DEV_PAYMENT_CREDIT": "",
        }, clear=True):
            importlib.reload(database)
            importlib.reload(auth)
            self.assertTrue(auth.JWT_SECRET)
            self.assertIn("localhost", database.get_database_url())
            self.assertTrue(_allow_direct_credit_fallback())

    def test_dev_ignores_placeholder_phonepe_credentials(self):
        with patch.dict(os.environ, {
            "APP_ENV": "development",
            "ENVIRONMENT": "",
            "PHONEPE_MERCHANT_ID": "TEST_MERCHANT",
            "PHONEPE_SALT_KEY": "demo-salt-key",
            "PHONEPE_ENV": "sandbox",
            "ALLOW_DEV_PAYMENT_CREDIT": "",
        }, clear=True):
            self.assertTrue(_allow_direct_credit_fallback())


if __name__ == "__main__":
    unittest.main()
