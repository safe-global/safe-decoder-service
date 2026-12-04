# SPDX-License-Identifier: FSL-1.1-MIT
class QueueProviderException(Exception):
    """Generic exception for QueueProvider errors."""


class QueueProviderUnableToConnectException(QueueProviderException):
    """Raised when a connection to RabbitMQ cannot be established."""


class QueueProviderNotConnectedException(QueueProviderException):
    """Raised when no connection is established."""
