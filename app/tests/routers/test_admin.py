# SPDX-License-Identifier: FSL-1.1-MIT
import unittest
from unittest import mock

from eth_account import Account
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.datasources.cache.redis import get_redis
from app.datasources.db.database import transactional_session_context
from app.datasources.db.models import Contract
from app.main import app
from app.routers.admin import load_admin
from app.tests.datasources.db.async_db_test_case import AsyncDbTestCase

ADMIN_LOGGER_PATH = "app.routers.admin.logger"


def build_asgi_client(asgi_app: FastAPI) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=asgi_app), base_url="http://testserver"
    )


def build_contract_form(
    contract_address: str, name: str, trusted_for_delegate_call: bool
) -> dict:
    contract_form = {
        "id": 1000,
        "address": contract_address,
        "chain_id": 1,
        "name": name,
        "fetch_retries": 0,
        "save": "Save",
    }
    if trusted_for_delegate_call:
        contract_form["trusted_for_delegate_call"] = "y"
    return contract_form


class TestLoadAdmin(unittest.IsolatedAsyncioTestCase):
    async def test_admin_mounted_with_test_settings(self) -> None:
        """The admin panel is mounted when the test settings configure it."""
        async with build_asgi_client(app) as client:
            response = await client.get("/admin/", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("DOCTYPE html", response.text)

    async def test_admin_not_mounted_without_password_or_secret_key(self) -> None:
        """
        Without `ADMIN_PASSWORD` or without `SECRET_KEY` the app has no `/admin`
        route and a warning is logged. Unset and empty values count as missing.
        """
        for setting_name, missing_value in (
            ("ADMIN_PASSWORD", None),
            ("ADMIN_PASSWORD", ""),
            ("SECRET_KEY", None),
            ("SECRET_KEY", ""),
        ):
            with (
                self.subTest(setting_name=setting_name, value=missing_value),
                mock.patch.object(settings, setting_name, missing_value),
                mock.patch(ADMIN_LOGGER_PATH) as admin_logger,
            ):
                app_without_admin = FastAPI()
                load_admin(app_without_admin)
                admin_logger.warning.assert_called_once()
                self.assertIn(
                    "Admin panel is disabled", admin_logger.warning.call_args.args[0]
                )
                async with build_asgi_client(app_without_admin) as client:
                    for admin_path in ("/admin", "/admin/", "/admin/login"):
                        response = await client.get(admin_path)
                        self.assertEqual(response.status_code, 404)


class TestAdminPanel(AsyncDbTestCase):
    client: AsyncClient

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        async for admin_token_key in get_redis().scan_iter("admin:token:*"):
            await get_redis().delete(admin_token_key)
        self.client = build_asgi_client(app)

    async def asyncTearDown(self) -> None:
        await self.client.aclose()

    async def log_in(self) -> None:
        login_response = await self.client.post(
            "/admin/login",
            data={
                "username": settings.ADMIN_USERNAME,
                "password": settings.ADMIN_PASSWORD,
            },
        )
        self.assertEqual(login_response.status_code, 302)

    async def test_login_logs_success_and_failure(self) -> None:
        """
        Only the configured credentials log in. Both outcomes are logged, and the
        password never reaches the log.
        """
        with mock.patch(ADMIN_LOGGER_PATH) as admin_logger:
            for wrong_login_form in (
                {"username": "admin", "password": "admin"},
                {"username": "other", "password": settings.ADMIN_PASSWORD},
                {"username": settings.ADMIN_USERNAME},
            ):
                response = await self.client.post(
                    "/admin/login",
                    data=wrong_login_form,
                    headers={"x-forwarded-for": "198.51.100.7, 203.0.113.9"},
                )
                self.assertEqual(response.status_code, 400)
        self.assertEqual(admin_logger.warning.call_count, 3)
        for warning_call in admin_logger.warning.call_args_list:
            self.assertIn("Admin login failed", warning_call.args[0])
            # The whole chain is logged, also the entries appended by the proxies
            self.assertEqual(warning_call.args[2], "198.51.100.7, 203.0.113.9")
            self.assertNotIn(settings.ADMIN_PASSWORD, str(warning_call))
        admin_logger.info.assert_not_called()

        # Not logged in yet
        response = await self.client.get("/admin/contract/list")
        self.assertEqual(response.status_code, 302)

        with mock.patch(ADMIN_LOGGER_PATH) as admin_logger:
            await self.log_in()
        admin_logger.info.assert_called_once()
        self.assertIn("Admin login succeeded", admin_logger.info.call_args.args[0])
        self.assertNotIn(settings.ADMIN_PASSWORD, str(admin_logger.info.call_args))
        admin_logger.warning.assert_not_called()

        response = await self.client.get("/admin/contract/list")
        self.assertEqual(response.status_code, 200)

    async def test_contract_writes_are_logged(self) -> None:
        """Create, edit and delete from the admin panel write one log line each."""
        await self.log_in()
        contract_address = Account.create().address

        with mock.patch(ADMIN_LOGGER_PATH) as admin_logger:
            response = await self.client.post(
                "/admin/contract/create",
                data=build_contract_form(contract_address, "Created", True),
            )
        self.assertEqual(response.status_code, 302)
        admin_logger.info.assert_called_once_with(
            mock.ANY, "created", 1000, 1, contract_address.lower(), True
        )

        with mock.patch(ADMIN_LOGGER_PATH) as admin_logger:
            response = await self.client.post(
                "/admin/contract/edit/1000",
                data=build_contract_form(contract_address, "Edited", False),
            )
        self.assertEqual(response.status_code, 302)
        admin_logger.info.assert_called_once_with(
            mock.ANY, "updated", 1000, 1, contract_address.lower(), False
        )

        with mock.patch(ADMIN_LOGGER_PATH) as admin_logger:
            response = await self.client.delete(
                "/admin/contract/delete", params={"pks": "1000"}
            )
        self.assertEqual(response.status_code, 200)
        admin_logger.info.assert_called_once_with(
            mock.ANY, "deleted", 1000, 1, contract_address.lower(), False
        )
        async with transactional_session_context():
            self.assertEqual(list(await Contract.get_all()), [])

    async def test_contract_with_wrong_address_length_is_not_saved(self) -> None:
        """
        An address that is not 20 bytes is rejected on the form before anything is
        committed, and no write is logged.
        """
        await self.log_in()
        with mock.patch(ADMIN_LOGGER_PATH) as admin_logger:
            response = await self.client.post(
                "/admin/contract/create",
                data=build_contract_form("0x" + "01" * 19, "Short", False),
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Address must be 20 bytes", response.text)
        admin_logger.info.assert_not_called()
        async with transactional_session_context():
            self.assertEqual(list(await Contract.get_all()), [])
