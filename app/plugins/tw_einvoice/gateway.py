"""Turnkey & Value-Added Center (VAC) gateway adapters for `tw_einvoice` (ADR-019)."""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from app.core.crypto import decrypt_secret
from app.core.exceptions import SecretDecryptionError
from app.plugins.tw_einvoice.models import (
    EInvoiceGatewayMode,
    EInvoiceTransmissionStatus,
    EInvoiceXmlMessageType,
    TwEInvoiceGatewayConfig,
)


@dataclass(frozen=True, slots=True)
class GatewayDispatchResult:
    status: EInvoiceTransmissionStatus
    gateway_ref: str | None
    error_message: str | None
    transmitted_at: datetime | None


class EInvoiceGatewayAdapter(Protocol):
    async def transmit(
        self,
        *,
        config: TwEInvoiceGatewayConfig,
        message_type: EInvoiceXmlMessageType,
        payload_sha256: str,
    ) -> GatewayDispatchResult: ...


class TurnkeyOutboxAdapter:
    """Records signed MIG 4.0 XML in DB transmission table for local MOF Turnkey pickup."""

    async def transmit(
        self,
        *,
        config: TwEInvoiceGatewayConfig,
        message_type: EInvoiceXmlMessageType,
        payload_sha256: str,
    ) -> GatewayDispatchResult:
        routing = config.turnkey_routing_id or config.seller_tax_id
        return GatewayDispatchResult(
            status=EInvoiceTransmissionStatus.GENERATED,
            gateway_ref=f"TURNKEY:{routing}:{message_type.value}:{payload_sha256[:12]}",
            error_message=None,
            transmitted_at=None,
        )


class MockVacAdapter:
    """Deterministic VAC simulator decrypting `enc:v1:` API secret in-memory to sign dispatch."""

    async def transmit(
        self,
        *,
        config: TwEInvoiceGatewayConfig,
        message_type: EInvoiceXmlMessageType,
        payload_sha256: str,
    ) -> GatewayDispatchResult:
        if not config.encrypted_api_secret:
            return GatewayDispatchResult(
                status=EInvoiceTransmissionStatus.FAILED,
                gateway_ref=None,
                error_message="MOCK_VAC gateway mode requires api_secret to be configured",
                transmitted_at=None,
            )
        try:
            plaintext_secret = decrypt_secret(config.encrypted_api_secret)
        except SecretDecryptionError:
            return GatewayDispatchResult(
                status=EInvoiceTransmissionStatus.FAILED,
                gateway_ref=None,
                error_message="Failed to decrypt gateway API secret; rotate or re-enter secret",
                transmitted_at=None,
            )
        sig = hmac.new(
            plaintext_secret.encode("utf-8"),
            f"{config.seller_tax_id}:{message_type.value}:{payload_sha256}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return GatewayDispatchResult(
            status=EInvoiceTransmissionStatus.TRANSMITTED,
            gateway_ref=f"MOCKVAC:{message_type.value}:{sig[:16]}",
            error_message=None,
            transmitted_at=datetime.now(timezone.utc),  # noqa: UP017
        )


def resolve_gateway_adapter(mode: EInvoiceGatewayMode) -> EInvoiceGatewayAdapter:
    if mode == EInvoiceGatewayMode.MOCK_VAC:
        return MockVacAdapter()
    return TurnkeyOutboxAdapter()
