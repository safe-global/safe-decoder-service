# SPDX-License-Identifier: FSL-1.1-MIT
from unittest import TestCase

from app.config import Settings


class TestSettings(TestCase):
    def test_blockscout_api_key_strips_whitespace(self):
        """
        A Blockscout API key secret with a trailing newline is stripped.

        It is sent in an HTTP header, where a newline is rejected.
        """
        settings = Settings(BLOCKSCOUT_API_KEY=" proapi_test\n")
        self.assertEqual(settings.BLOCKSCOUT_API_KEY, "proapi_test")

    def test_admin_password_and_secret_key_have_no_default(self) -> None:
        """
        `ADMIN_PASSWORD` and `SECRET_KEY` are unset unless configured.

        So the admin panel is never served with a built-in password or a per-process
        key.
        """
        self.assertIsNone(Settings.model_fields["ADMIN_PASSWORD"].default)
        self.assertIsNone(Settings.model_fields["SECRET_KEY"].default)
