# SPDX-License-Identifier: FSL-1.1-MIT
import logging
import secrets
from typing import cast

from fastapi import FastAPI
from hexbytes import HexBytes
from safe_eth.eth.utils import fast_to_checksum_address
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.requests import Request

from ..config import settings
from ..datasources.cache.redis import get_redis
from ..datasources.db.database import get_engine
from ..datasources.db.models import Contract

logger = logging.getLogger(__name__)


class AdminAuth(AuthenticationBackend):
    def __init__(self, secret_key: str, admin_password: str) -> None:
        super().__init__(secret_key=secret_key)
        self.admin_password = admin_password

    @staticmethod
    def _compare_credentials(candidate: str, expected: str) -> bool:
        return secrets.compare_digest(
            candidate.encode("utf-8"), expected.encode("utf-8")
        )

    async def login(self, request: Request) -> bool:
        form = await request.form()
        submitted_username = form.get("username")
        submitted_password = form.get("password")
        # Behind the proxies `client_host` is the leftmost X-Forwarded-For entry,
        # which the caller sets. The entries the proxies append are at the end of
        # `forwarded_for`
        client_host = request.client.host if request.client else None
        forwarded_for = request.headers.get("x-forwarded-for")

        if isinstance(submitted_username, str) and isinstance(submitted_password, str):
            # Validate username/password credentials using constant-time comparison
            # to prevent timing-based username/password enumeration attacks.
            is_username_valid = self._compare_credentials(
                submitted_username, settings.ADMIN_USERNAME
            )
            is_password_valid = self._compare_credentials(
                submitted_password, self.admin_password
            )
        else:
            is_username_valid = is_password_valid = False

        if is_username_valid and is_password_valid:
            # And update session
            secret = secrets.token_hex(nbytes=16)
            request.session.update({"token": secret})

            # Use redis to store the token
            await get_redis().set(
                f"admin:token:{secret}", 1, ex=settings.ADMIN_TOKEN_EXPIRATION_SECONDS
            )

            logger.info(
                "Admin login succeeded client=%s x_forwarded_for=%s",
                client_host,
                forwarded_for,
            )
            return True
        logger.warning(
            "Admin login failed client=%s x_forwarded_for=%s",
            client_host,
            forwarded_for,
        )
        return False

    async def logout(self, request: Request) -> bool:
        secret = request.session.get("token")
        if secret:
            try:
                await get_redis().delete(f"admin:token:{secret}")
            except Exception:
                logger.exception("Could not remove admin token from Redis")
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        secret = request.session.get("token")

        if not secret:
            return False

        return bool(await get_redis().exists(f"admin:token:{secret}"))


class ContractAdmin(ModelView, model=Contract):
    column_list = [Contract.address, Contract.name, Contract.description]  # type: ignore  # noqa: RUF012
    form_include_pk = True
    icon = "fa-solid fa-file-contract"

    column_formatters = {  # noqa: RUF012
        cast(str, Contract.address): lambda m, a: fast_to_checksum_address(
            HexBytes(cast(Contract, m).address)
        ),
    }

    async def on_model_change(
        self,
        data: dict,
        model: Contract,
        is_created: bool,
        request: Request,
        session: Session | AsyncSession | None = None,
    ) -> None:
        address = bytes.fromhex(data["address"].strip().replace("0x", ""))
        if len(address) != 20:
            raise ValueError("Address must be 20 bytes")
        data["address"] = address
        return await super().on_model_change(data, model, is_created, request, session)

    async def after_model_change(
        self,
        data: dict,
        model: Contract,
        is_created: bool,
        request: Request,
        session: Session | AsyncSession | None = None,
    ) -> None:
        log_contract_admin_write("created" if is_created else "updated", model)

    async def after_model_delete(
        self,
        model: Contract,
        request: Request,
        session: Session | AsyncSession | None = None,
    ) -> None:
        log_contract_admin_write("deleted", model)


def log_contract_admin_write(action: str, contract: Contract) -> None:
    """
    Log a write done from the admin panel.

    :param action: `created`, `updated` or `deleted`
    :param contract:
    """
    logger.info(
        "Admin %s contract id=%s chain_id=%s address=%s trusted_for_delegate_call=%s",
        action,
        contract.id,
        contract.chain_id,
        HexBytes(contract.address).to_0x_hex(),
        contract.trusted_for_delegate_call,
    )


def load_admin(app: FastAPI) -> None:
    """
    Mount the admin panel at `/admin`.

    It is only mounted when `ADMIN_PASSWORD` and `SECRET_KEY` are configured.

    :param app:
    """
    if not settings.ADMIN_PASSWORD or not settings.SECRET_KEY:
        logger.warning(
            "Admin panel is disabled: ADMIN_PASSWORD and SECRET_KEY must be set"
        )
        return

    authentication_backend = AdminAuth(
        secret_key=settings.SECRET_KEY, admin_password=settings.ADMIN_PASSWORD
    )
    admin = Admin(
        app,
        get_engine(),
        base_url="/admin",
        authentication_backend=authentication_backend,
    )
    admin.add_view(ContractAdmin)
