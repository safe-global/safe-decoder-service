# SPDX-License-Identifier: FSL-1.1-MIT
"""
Base settings file for FastApi application.
"""

import logging.config
import os
from typing import Annotated

from pydantic import Field, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.loggers.safe_logger import SafeJsonFormatter


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        extra="allow",
        case_sensitive=True,
    )
    TEST: bool = False
    # Commit the image was built from. A Docker build without the argument
    # still sets the variable, empty
    BUILD_COMMIT: str = ""
    LOG_LEVEL: str = "INFO"
    LOG_LEVEL_EVENTS_SERVICE: str = "INFO"
    REDIS_URL: str = "redis://"
    CONTRACT_CACHE_REDIS_TIMEOUT_SECONDS: float = Field(default=1.0, gt=0)
    CONTRACT_CACHE_MAX_ENTRY_BYTES: int = Field(default=256 * 1024, gt=0)
    DATABASE_URL: str = "psql://postgres:"
    DATABASE_POOL_CLASS: str = "AsyncAdaptedQueuePool"
    DATABASE_POOL_SIZE: int = 10
    # Extra connections allowed above pool_size
    DATABASE_POOL_MAX_OVERFLOW: int = 10
    # Force-closes transactions left idle so leaked connections are reclaimed
    DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS: int = 30_000
    RABBITMQ_AMQP_URL: str = "amqp://guest:guest@"
    RABBITMQ_AMQP_EXCHANGE: str = "safe-transaction-service-events-with-topics"
    RABBITMQ_DECODER_EVENTS_QUEUE_NAME: str = "safe-decoder-service"
    # Signs the admin session cookie, so every web process needs the same value
    SECRET_KEY: str | None = None
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str | None = None
    ADMIN_TOKEN_EXPIRATION_SECONDS: int = (
        7 * 24 * 60 * 60
    )  # Admin token expires in 1 week
    ETHERSCAN_API_KEY: str = ""
    ETHERSCAN_MAX_REQUESTS: int = 1
    BLOCKSCOUT_API_KEY: Annotated[str, StringConstraints(strip_whitespace=True)] = ""
    BLOCKSCOUT_MAX_REQUESTS: int = 1
    SOURCIFY_MAX_REQUESTS: int = 100
    # The midnight task runs once per day, so 90 means about 3 months
    CONTRACT_MAX_DOWNLOAD_RETRIES: int = 90
    DECODER_ABI_RELOAD_SECONDS: int = 30
    DECODER_LOAD_RETRY_SECONDS: int = 10
    DECODER_CONTRACT_ABI_CACHE_SECONDS: int = Field(default=600, gt=0)
    # 128 KiB, same as `API_MAX_TRANSACTION_DATA_BYTES` in Safe Queue Service
    DECODER_MAX_DATA_BYTES: int = Field(default=131072, gt=0)
    DECODER_MAX_NESTED_DEPTH: int = Field(default=8, ge=0)
    DECODER_MAX_CONTRACT_LOOKUPS: int = Field(default=50, gt=0)
    CONTRACT_LOGO_BASE_URL: str = (
        "https://safe-transaction-assets.safe.global/contracts/logos"
    )
    CONTRACTS_TRUSTED_FOR_DELEGATE_CALL: list[str] = [
        "MultiSendCallOnly",
        "SignMessageLib",
        "SafeMigration",
    ]


settings = Settings()

LOGGING_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": SafeJsonFormatter}},  # Custom formatter class
    "handlers": {
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "json",
        }
    },
    "loggers": {
        "": {
            "level": settings.LOG_LEVEL,
            "handlers": ["console"],
            "propagate": False,
        },
        "app.services.events": {
            "level": settings.LOG_LEVEL_EVENTS_SERVICE,
            "handlers": ["console"],
            "propagate": False,
        },
        "taskiq": {
            "level": "WARNING",
            "handlers": ["console"],
            "propagate": False,
        },
    },
}

logging.config.dictConfig(LOGGING_CONFIG)
