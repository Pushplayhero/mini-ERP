"""FastAPI application entrypoint.

Wires together: settings, the authentication middleware (ADR-009 Decision 7),
exception -> HTTP-status mapping, module routers, the event bus's
registration/subscription wiring, and the hook registry's registration wiring.
Week 1 mounted `masterdata`; Week 2 added `ledger` (ADR-005); Week 3 added the
event bus + posting engine (ADR-003/ADR-004); Week 4 added `sales` (order
lifecycle) plus the minimal hook registry and its one demonstration plugin,
`app.plugins.credit_limit` (ADR-006); Week 5 added `inventory` (append-only
stock + summary) and wired `sales.goods_shipped` — the first event with two
subscribers — through both it and `ledger.posting` (ADR-007). Week 6 added
`receivables` (invoicing, payment application, AR aging) and its four
posting events, closing the Phase 1 O2C line (ADR-008).

WEEK9 Slice D (ADR-009, Phase 2) implements `AuthenticationMiddleware`
with bearer-session token resolution, multi-tenant company context and actor
context bound ambiently from the active session, and strict explicit route
classification. See `docs/adr/ADR-009-platform-permissions.md`.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import Match

from app.core import events
from app.core.audit import (
    AuditRequestMetadata,
    reset_audit_request_metadata,
    set_audit_request_metadata,
    set_audit_sink,
)
from app.core.authorization import (
    Authenticated,
    Public,
    RequiresPermission,
    reset_current_actor,
    set_current_actor,
)
from app.core.customfields import set_custom_data_validator
from app.core.db import get_session_factory
from app.core.exceptions import (
    ActionDeniedError,
    AppError,
    ConflictError,
    DomainValidationError,
    NotFoundError,
    TenancyContextError,
)
from app.core.i18n import (
    SupportedLocale,
    current_locale,
    parse_raw_names_header,
    reset_current_locale,
    reset_raw_names_requested,
    resolve_request_locale,
    set_current_locale,
    set_entity_translation_purger,
    set_entity_translation_resolver,
    set_global_translation_resolver,
    set_raw_names_requested,
    translate,
)
from app.core.integration import BatchEntityType, register_export_provider
from app.core.plugins import set_plugin_http_gate, set_plugin_runtime_gate
from app.core.settings import get_settings
from app.core.tenancy import reset_current_company_id, set_current_company_id
from app.core.workflow import set_workflow_approval_gate, set_workflow_target_resolver
from app.modules.costing import events as costing_events
from app.modules.costing import service as costing_service
from app.modules.costing.router import router as costing_router
from app.modules.inventory import service as inventory_service
from app.modules.inventory.router import router as inventory_router
from app.modules.ledger import posting as ledger_posting
from app.modules.ledger.router import router as ledger_router
from app.modules.masterdata.router import router as masterdata_router
from app.modules.mrp import events as mrp_events
from app.modules.mrp.router import router as mrp_router
from app.modules.payables import events as payables_events
from app.modules.payables.router import router as payables_router
from app.modules.purchase import events as purchase_events
from app.modules.purchase.router import router as purchase_router
from app.modules.receivables import events as receivables_events
from app.modules.receivables.router import router as receivables_router
from app.modules.sales import events as sales_events
from app.modules.sales.router import router as sales_router
from app.platform.audit import capture as audit_capture
from app.platform.audit import service as audit_service
from app.platform.audit.router import router as audit_router
from app.platform.customfields import service as customfields_service
from app.platform.customfields.router import router as customfields_router
from app.platform.i18n import service as i18n_service
from app.platform.i18n.router import router as i18n_router
from app.platform.integration.router import router as integration_router
from app.platform.permissions import service as permissions_service
from app.platform.permissions.context import (
    reset_current_session_id,
    set_current_session_id,
)
from app.platform.permissions.middleware import (
    MAX_CONCURRENT_LOGIN_VERIFICATIONS,
    LoginProtectionMiddleware,
    LoginRateLimiter,
)
from app.platform.permissions.router import router as permissions_router
from app.platform.plugins import loader as plugins_loader
from app.platform.plugins import service as plugins_service
from app.platform.plugins.router import router as plugins_router
from app.platform.workflow import service as workflow_service
from app.platform.workflow.router import router as workflow_router
from app.plugins import credit_limit
from app.plugins.tw_einvoice import events as tw_einvoice_events
from app.plugins.tw_einvoice import plugin as tw_einvoice_plugin
from app.plugins.tw_reports import plugin as tw_reports_plugin
from app.plugins.tw_tax import plugin as tw_tax_plugin

settings = get_settings()

_TIER1_PUBLIC_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})
_TIER1_ALLOWED_METHODS = frozenset({"GET", "HEAD"})


def _match_route(request: Request) -> APIRoute | None:
    for route in request.app.routes:
        if isinstance(route, APIRoute):
            match, _ = route.matches(request.scope)
            if match == Match.FULL:
                return route
    return None


def _route_is_public(route: APIRoute) -> bool:
    return any(isinstance(dep.dependency, Public) for dep in route.dependencies)


def _is_framework_doc_endpoint(endpoint: object) -> bool:
    module = getattr(endpoint, "__module__", "") or ""
    return module.startswith("fastapi")


def _classify_routes_or_crash(app: FastAPI) -> None:
    seen_tier1_paths: set[str] = set()
    seen_api_route_keys: dict[tuple[str, str], str] = {}

    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        endpoint = getattr(route, "endpoint", None)

        if path in _TIER1_PUBLIC_PATHS:
            if not _is_framework_doc_endpoint(endpoint):
                raise RuntimeError(
                    f"Custom route shadows Tier-1 documentation path {path!r} "
                    f"with endpoint {endpoint!r}. Application endpoints must not shadow "
                    "framework documentation routes."
                )
            if path in seen_tier1_paths:
                raise RuntimeError(
                    f"Duplicate/shadowed Tier-1 documentation route detected for path {path!r}."
                )
            seen_tier1_paths.add(path)

            unallowed = [m for m in methods if m not in _TIER1_ALLOWED_METHODS]
            if unallowed:
                raise RuntimeError(
                    f"Tier-1 public route {path} carries unallowed method(s) {unallowed} — "
                    "only GET/HEAD are permitted on documentation endpoints."
                )
            continue

        if not isinstance(route, APIRoute):
            raise RuntimeError(f"Unclassified non-APIRoute at startup: {route!r}")

        norm_path = re.sub(r"\{[^/}]+\}", "{}", route.path)
        for method in route.methods or ():
            route_key = (method, norm_path)
            if route_key in seen_api_route_keys:
                raise RuntimeError(
                    f"Duplicate/shadowing application route {method} {route.path!r} collides "
                    f"with {seen_api_route_keys[route_key]!r}"
                )
            seen_api_route_keys[route_key] = route.path

        deps = [d.dependency for d in route.dependencies]
        markers = [d for d in deps if isinstance(d, Public | Authenticated | RequiresPermission)]
        if len(markers) != 1:
            raise RuntimeError(
                f"Route {route.path} {route.methods} carries {len(markers)} "
                "classification marker(s) (expected exactly 1: one of Public(), "
                "Authenticated(), or RequiresPermission(...)) — every route must be explicitly and "
                "unambiguously classified (ADR-009 Decision 7c)."
            )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    get_settings().validate_runtime_security()
    _classify_routes_or_crash(app)
    app.state.login_rate_limiter = LoginRateLimiter()
    app.state.login_verification_semaphore = asyncio.Semaphore(MAX_CONCURRENT_LOGIN_VERIFICATIONS)
    yield


def _configure_cors_middleware(application: FastAPI) -> None:
    runtime_settings = get_settings()
    runtime_settings.validate_runtime_security()
    if runtime_settings.cors_allowed_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=runtime_settings.cors_allowed_origins,
            allow_credentials=runtime_settings.cors_allow_credentials,
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "X-Request-Id",
                "Accept-Language",
                "X-Raw-Names",
            ],
            expose_headers=["Content-Language"],
            max_age=runtime_settings.cors_max_age_seconds,
        )


def create_app() -> FastAPI:
    get_settings().validate_runtime_security()
    application = FastAPI(
        title="mini-ERP",
        version="0.4.0",
        lifespan=lifespan,
    )
    application.state.login_rate_limiter = LoginRateLimiter()
    application.state.login_verification_semaphore = asyncio.Semaphore(
        MAX_CONCURRENT_LOGIN_VERIFICATIONS
    )
    application.add_middleware(LoginProtectionMiddleware)
    return application


app = create_app()


def _finalize_middleware_headers(
    resp: Response,
    *,
    is_auth_route: bool,
    active_locale: SupportedLocale,
) -> Response:
    if is_auth_route:
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers.setdefault("Pragma", "no-cache")
    resp.headers["Content-Language"] = active_locale.value
    existing_vary = resp.headers.get("vary")
    vary_parts = (
        [part.strip() for part in existing_vary.split(",") if part.strip()] if existing_vary else []
    )
    seen_lower = {part.lower() for part in vary_parts}
    for required_hdr in ("Accept-Language", "X-Raw-Names"):
        if required_hdr.lower() not in seen_lower:
            vary_parts.append(required_hdr)
            seen_lower.add(required_hdr.lower())
    resp.headers["Vary"] = ", ".join(vary_parts)
    return resp


def _auth_error_json(
    key: str,
    fallback: str,
    *,
    locale: SupportedLocale,
    status_code: int,
) -> JSONResponse:
    detail = translate(key, locale=locale) if locale == SupportedLocale.ZH_TW else fallback
    return JSONResponse({"detail": detail, "error_code": key}, status_code=status_code)


@app.middleware("http")
async def authentication_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Resolve bearer token to actor context, session context, and active company context.

    Fail-closed: all non-public routes require a valid bearer token matching an
    active user session.
    """
    is_auth_route = request.url.path == "/auth" or request.url.path.startswith("/auth/")
    req_meta = AuditRequestMetadata(
        ip_address=request.client.host if request.client is not None else None,
        user_agent=request.headers.get("user-agent"),
        request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
    )
    query_lang = request.query_params.get("lang")
    accept_language = request.headers.get("accept-language")
    default_loc = get_settings().default_locale
    prelim_locale = resolve_request_locale(
        query_lang=query_lang,
        accept_language=accept_language,
        default_locale=default_loc,
    )

    def _done(resp: Response, active_locale: SupportedLocale = prelim_locale) -> Response:
        return _finalize_middleware_headers(
            resp, is_auth_route=is_auth_route, active_locale=active_locale
        )

    raw_token_flag = set_raw_names_requested(
        parse_raw_names_header(request.headers.get("x-raw-names"))
    )
    prelim_locale_token = set_current_locale(prelim_locale)
    try:
        if (
            request.url.path in _TIER1_PUBLIC_PATHS
            and request.method in _TIER1_ALLOWED_METHODS
            and _match_route(request) is None
        ):
            return _done(await call_next(request))

        route = _match_route(request)
        if route is not None and _route_is_public(route):
            pub_audit_token = set_audit_request_metadata(req_meta)
            try:
                return _done(await call_next(request))
            finally:
                reset_audit_request_metadata(pub_audit_token)

        auth_header = request.headers.get("authorization")
        parts = auth_header.split(maxsplit=1) if auth_header else []
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            return _done(
                _auth_error_json(
                    "error.auth.not_authenticated",
                    "Not authenticated.",
                    locale=prelim_locale,
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )
            )
        raw_token = parts[1].strip()

        async with get_session_factory()() as db_session:
            try:
                resolved = await permissions_service.resolve_actor(db_session, raw_token)
            except permissions_service.InvalidSessionError as exc:
                return _done(
                    _auth_error_json(
                        "error.auth.invalid_session",
                        str(exc),
                        locale=prelim_locale,
                        status_code=status.HTTP_401_UNAUTHORIZED,
                    )
                )
            except permissions_service.UserDisabledError as exc:
                return _done(
                    _auth_error_json(
                        "error.auth.user_disabled",
                        str(exc),
                        locale=prelim_locale,
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                )

        effective_locale = resolve_request_locale(
            query_lang=query_lang,
            accept_language=accept_language,
            user_locale=resolved.preferred_locale,
            company_locale=resolved.company_default_locale,
            default_locale=default_loc,
        )
        eff_locale_token = set_current_locale(effective_locale)
        actor_token = set_current_actor(resolved.actor_context)
        session_token = set_current_session_id(resolved.session_id)
        company_token = set_current_company_id(resolved.active_company_id)
        audit_meta_token = set_audit_request_metadata(
            AuditRequestMetadata(
                session_id=resolved.session_id,
                ip_address=req_meta.ip_address,
                user_agent=req_meta.user_agent,
                request_id=req_meta.request_id,
            )
        )
        try:
            return _done(await call_next(request), effective_locale)
        finally:
            reset_audit_request_metadata(audit_meta_token)
            reset_current_company_id(company_token)
            reset_current_session_id(session_token)
            reset_current_actor(actor_token)
            reset_current_locale(eff_locale_token)
    finally:
        reset_current_locale(prelim_locale_token)
        reset_raw_names_requested(raw_token_flag)


# Registered after `@app.middleware("http")` so CORSMiddleware sits outermost
# and intercepts preflight OPTIONS / attaches CORS headers to 401/403 responses.
_configure_cors_middleware(app)


def _build_error_response(exc: AppError, status_code: int, fallback_code: str) -> JSONResponse:
    error_code = exc.error_code or fallback_code
    locale = current_locale()
    detail = str(exc)
    if locale == SupportedLocale.ZH_TW and exc.error_code:
        params = dict(exc.error_params or {})
        if exc.error_code == "error.common.not_found" and "entity" in params:
            raw_entity = str(params["entity"]).strip().lower().replace(" ", "_")
            entity_key = f"entity.{raw_entity}"
            localized_entity = translate(entity_key, locale=locale)
            if localized_entity != entity_key:
                params["entity"] = localized_entity
        translated = translate(exc.error_code, locale=locale, **params)
        if translated != exc.error_code:
            # Keep detailed English context on generic domain errors unless params match template.
            if exc.error_code in (
                "error.common.domain_validation",
                "error.common.conflict",
                "error.common.action_denied",
                "error.plugins.disabled",
                "error.workflow.approval_required",
                "error.customfields.validation_failed",
                "error.ledger.reversal_not_allowed",
                "error.sales.credit_limit_exceeded",
            ):
                detail = f"{translated} ({detail})" if detail else translated
            else:
                detail = translated
    return JSONResponse(
        status_code=status_code,
        content={"detail": detail, "error_code": error_code},
    )


@app.exception_handler(NotFoundError)
async def not_found_handler(_request: Request, exc: NotFoundError) -> JSONResponse:
    return _build_error_response(exc, status.HTTP_404_NOT_FOUND, "error.common.not_found")


@app.exception_handler(TenancyContextError)
async def tenancy_context_handler(_request: Request, exc: TenancyContextError) -> JSONResponse:
    return _build_error_response(
        exc, status.HTTP_403_FORBIDDEN, "error.common.tenancy_context_required"
    )


@app.exception_handler(ActionDeniedError)
async def action_denied_handler(_request: Request, exc: ActionDeniedError) -> JSONResponse:
    return _build_error_response(exc, status.HTTP_403_FORBIDDEN, "error.common.action_denied")


@app.exception_handler(ConflictError)
async def conflict_handler(_request: Request, exc: ConflictError) -> JSONResponse:
    return _build_error_response(exc, status.HTTP_409_CONFLICT, "error.common.conflict")


@app.exception_handler(DomainValidationError)
async def domain_validation_handler(_request: Request, exc: DomainValidationError) -> JSONResponse:
    return _build_error_response(
        exc, status.HTTP_422_UNPROCESSABLE_ENTITY, "error.common.domain_validation"
    )


@app.get("/health", tags=["ops"], dependencies=[Depends(Public())])
async def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(masterdata_router, prefix="/api/v1")
app.include_router(ledger_router, prefix="/api/v1")
app.include_router(sales_router, prefix="/api/v1")
app.include_router(purchase_router, prefix="/api/v1")
app.include_router(inventory_router, prefix="/api/v1")
app.include_router(costing_router, prefix="/api/v1")
app.include_router(mrp_router, prefix="/api/v1")
app.include_router(receivables_router, prefix="/api/v1")
app.include_router(payables_router, prefix="/api/v1")
# ADR-009 / WEEK9 Slice B: `/auth/*`, not under `/api/v1` — matches the ADR's
# own literal path references (grouped alongside `/health`/`/docs` in the
# Slice D public-route allowlist, not the business-module API surface).
app.include_router(permissions_router)
app.include_router(plugins_router, prefix="/api/v1")
app.include_router(customfields_router, prefix="/api/v1")
app.include_router(workflow_router, prefix="/api/v1")
app.include_router(integration_router, prefix="/api/v1")
app.include_router(audit_router, prefix="/api/v1")
app.include_router(i18n_router, prefix="/api/v1")


# ---------------------------------------------------------------------------
# Event bus wiring (ADR-004 §"Handler ordering" / ADR-003 Action Item 3)
#
# Registration happens once, at import time, module-level — same as router
# `include_router` above — so subscription order is deterministic (ADR-004:
# "handlers run in subscription order, which is deterministic because
# subscription happens once at app startup"). This is also the wiring the
# replay CLI (`app.cli.replay_outbox`) reuses by importing this module, so
# both the live API process and a replay run always see identical
# event_type -> schema/handler bindings.
#
# Week 3's `test.synthetic_sale` self-validation event is retired this week
# (ADR-007 "Synthetic event retirement") — its schema/handler are deleted
# from `ledger.posting` entirely, so there is nothing left to register or
# subscribe here; see migration 0005's R1 for how already-outboxed rows of
# that event_type are neutralized rather than left to poison replay.
#
# `sales.order_confirmed` is registered (so publish()/replay validate its
# schema and it gets an outbox row) but deliberately has NO subscriber
# (ADR-006 Decision 4) — nothing yet reacts to "confirmed" on its own; the
# reaction happens downstream, at `ship`.
# ---------------------------------------------------------------------------
events.register_event(
    sales_events.SALES_ORDER_CONFIRMED_EVENT_TYPE, sales_events.SalesOrderConfirmedPayload
)

# `sales.goods_shipped` (ADR-007): the first event through the bus with TWO
# subscribers. Subscription order is normative, not incidental (ADR-007
# Decision 1): inventory's deduction handler MUST run before ledger's
# posting handler — "move the goods, then account for them". Both run
# inside the same transaction `sales.service.ship_order` opened, so this
# ordering affects error attribution (which handler's exception is the one
# that aborts a bad `ship`), not atomicity — either order would still commit
# or roll back everything together. The payload schema
# (`ledger_posting.GoodsShippedPayload`) is owned by `ledger.posting`, not
# `sales.events` — see that module's docstring for why.
events.register_event(
    sales_events.SALES_GOODS_SHIPPED_EVENT_TYPE, ledger_posting.GoodsShippedPayload
)
events.subscribe(
    sales_events.SALES_GOODS_SHIPPED_EVENT_TYPE, inventory_service.handle_goods_shipped
)
events.subscribe(sales_events.SALES_GOODS_SHIPPED_EVENT_TYPE, costing_service.handle_goods_shipped)
events.subscribe(
    sales_events.SALES_GOODS_SHIPPED_EVENT_TYPE,
    ledger_posting.make_posting_handler(sales_events.SALES_GOODS_SHIPPED_EVENT_TYPE),
)

# ADR-008 (Week 6): receivables' four posting events. Each has exactly one
# subscriber — `ledger.posting`'s generic posting handler — mirroring
# `sales.goods_shipped`'s wiring shape (payload schema owned by
# `ledger.posting`, event_type string owned by the publisher).
events.register_event(
    receivables_events.RECEIVABLES_INVOICE_ISSUED_EVENT_TYPE, ledger_posting.InvoiceIssuedPayload
)
events.subscribe(
    receivables_events.RECEIVABLES_INVOICE_ISSUED_EVENT_TYPE,
    ledger_posting.make_posting_handler(receivables_events.RECEIVABLES_INVOICE_ISSUED_EVENT_TYPE),
)

events.register_event(
    receivables_events.RECEIVABLES_INVOICE_VOIDED_EVENT_TYPE, ledger_posting.InvoiceVoidedPayload
)
events.subscribe(
    receivables_events.RECEIVABLES_INVOICE_VOIDED_EVENT_TYPE,
    ledger_posting.make_posting_handler(receivables_events.RECEIVABLES_INVOICE_VOIDED_EVENT_TYPE),
)

events.register_event(
    receivables_events.RECEIVABLES_PAYMENT_RECEIVED_EVENT_TYPE,
    ledger_posting.PaymentReceivedPayload,
)
events.subscribe(
    receivables_events.RECEIVABLES_PAYMENT_RECEIVED_EVENT_TYPE,
    ledger_posting.make_posting_handler(receivables_events.RECEIVABLES_PAYMENT_RECEIVED_EVENT_TYPE),
)

events.register_event(
    receivables_events.RECEIVABLES_PAYMENT_VOIDED_EVENT_TYPE, ledger_posting.PaymentVoidedPayload
)
events.subscribe(
    receivables_events.RECEIVABLES_PAYMENT_VOIDED_EVENT_TYPE,
    ledger_posting.make_posting_handler(receivables_events.RECEIVABLES_PAYMENT_VOIDED_EVENT_TYPE),
)

events.register_event(
    receivables_events.RECEIVABLES_FX_REALIZED_POSTED_EVENT_TYPE,
    ledger_posting.RealizedFxPostedPayload,
)
events.subscribe(
    receivables_events.RECEIVABLES_FX_REALIZED_POSTED_EVENT_TYPE,
    ledger_posting.make_posting_handler(
        receivables_events.RECEIVABLES_FX_REALIZED_POSTED_EVENT_TYPE
    ),
)

# ADR-014 (Phase 3 Week 14): purchase order confirmation and goods receipt.
# Deterministic order for purchase.goods_received: inventory intake MUST run
# before ledger's GR/IR accrual posting ("move the goods, then account for them").
events.register_event(
    purchase_events.PURCHASE_ORDER_CONFIRMED_EVENT_TYPE,
    purchase_events.PurchaseOrderConfirmedPayload,
)
events.register_event(
    purchase_events.PURCHASE_GOODS_RECEIVED_EVENT_TYPE,
    ledger_posting.GoodsReceivedPayload,
)
events.subscribe(
    purchase_events.PURCHASE_GOODS_RECEIVED_EVENT_TYPE,
    inventory_service.handle_goods_received,
)
events.subscribe(
    purchase_events.PURCHASE_GOODS_RECEIVED_EVENT_TYPE,
    costing_service.handle_goods_received,
)
events.subscribe(
    purchase_events.PURCHASE_GOODS_RECEIVED_EVENT_TYPE,
    ledger_posting.make_posting_handler(purchase_events.PURCHASE_GOODS_RECEIVED_EVENT_TYPE),
)

# ADR-015 (Phase 3 Week 15): payables vendor bill & supplier payment events.
events.register_event(
    payables_events.PAYABLES_BILL_ISSUED_EVENT_TYPE,
    ledger_posting.VendorBillIssuedPayload,
)
events.subscribe(
    payables_events.PAYABLES_BILL_ISSUED_EVENT_TYPE,
    ledger_posting.make_posting_handler(payables_events.PAYABLES_BILL_ISSUED_EVENT_TYPE),
)

events.register_event(
    payables_events.PAYABLES_BILL_VOIDED_EVENT_TYPE,
    ledger_posting.VendorBillVoidedPayload,
)
events.subscribe(
    payables_events.PAYABLES_BILL_VOIDED_EVENT_TYPE,
    ledger_posting.make_posting_handler(payables_events.PAYABLES_BILL_VOIDED_EVENT_TYPE),
)

events.register_event(
    payables_events.PAYABLES_PAYMENT_ISSUED_EVENT_TYPE,
    ledger_posting.VendorPaymentIssuedPayload,
)
events.subscribe(
    payables_events.PAYABLES_PAYMENT_ISSUED_EVENT_TYPE,
    ledger_posting.make_posting_handler(payables_events.PAYABLES_PAYMENT_ISSUED_EVENT_TYPE),
)

events.register_event(
    payables_events.PAYABLES_PAYMENT_VOIDED_EVENT_TYPE,
    ledger_posting.VendorPaymentVoidedPayload,
)
events.subscribe(
    payables_events.PAYABLES_PAYMENT_VOIDED_EVENT_TYPE,
    ledger_posting.make_posting_handler(payables_events.PAYABLES_PAYMENT_VOIDED_EVENT_TYPE),
)

events.register_event(
    payables_events.PAYABLES_FX_REALIZED_POSTED_EVENT_TYPE,
    ledger_posting.RealizedFxPostedPayload,
)
events.subscribe(
    payables_events.PAYABLES_FX_REALIZED_POSTED_EVENT_TYPE,
    ledger_posting.make_posting_handler(payables_events.PAYABLES_FX_REALIZED_POSTED_EVENT_TYPE),
)

# ADR-016 (Phase 3 Week 16): costing adjustments (Landed Cost, PPV, Revaluation).
for _costing_event_type in (
    costing_events.COSTING_LANDED_COST_POSTED_EVENT_TYPE,
    costing_events.COSTING_LANDED_COST_VOIDED_EVENT_TYPE,
    costing_events.COSTING_PPV_UNFAVORABLE_POSTED_EVENT_TYPE,
    costing_events.COSTING_PPV_UNFAVORABLE_VOIDED_EVENT_TYPE,
    costing_events.COSTING_PPV_FAVORABLE_POSTED_EVENT_TYPE,
    costing_events.COSTING_PPV_FAVORABLE_VOIDED_EVENT_TYPE,
    costing_events.COSTING_REVALUATION_UP_POSTED_EVENT_TYPE,
    costing_events.COSTING_REVALUATION_UP_VOIDED_EVENT_TYPE,
    costing_events.COSTING_REVALUATION_DOWN_POSTED_EVENT_TYPE,
    costing_events.COSTING_REVALUATION_DOWN_VOIDED_EVENT_TYPE,
):
    events.register_event(_costing_event_type, ledger_posting.CostAdjustmentPostingPayload)
    events.subscribe(_costing_event_type, ledger_posting.make_posting_handler(_costing_event_type))

# ADR-017 (Phase 3 Week 17): multi-level BOM, work orders & WIP closed-loop events.
events.register_event(
    mrp_events.MRP_WORK_ORDER_CONFIRMED_EVENT_TYPE,
    mrp_events.WorkOrderConfirmedPayload,
)

events.register_event(
    mrp_events.MRP_MATERIAL_ISSUED_EVENT_TYPE,
    ledger_posting.MaterialIssuedPayload,
)
events.subscribe(
    mrp_events.MRP_MATERIAL_ISSUED_EVENT_TYPE,
    inventory_service.handle_material_issued,
)
events.subscribe(
    mrp_events.MRP_MATERIAL_ISSUED_EVENT_TYPE,
    costing_service.handle_material_issued,
)
events.subscribe(
    mrp_events.MRP_MATERIAL_ISSUED_EVENT_TYPE,
    ledger_posting.make_posting_handler(mrp_events.MRP_MATERIAL_ISSUED_EVENT_TYPE),
)

events.register_event(
    mrp_events.MRP_MATERIAL_RETURNED_EVENT_TYPE,
    ledger_posting.MaterialReturnedPayload,
)
events.subscribe(
    mrp_events.MRP_MATERIAL_RETURNED_EVENT_TYPE,
    inventory_service.handle_material_returned,
)
events.subscribe(
    mrp_events.MRP_MATERIAL_RETURNED_EVENT_TYPE,
    costing_service.handle_material_returned,
)
events.subscribe(
    mrp_events.MRP_MATERIAL_RETURNED_EVENT_TYPE,
    ledger_posting.make_posting_handler(mrp_events.MRP_MATERIAL_RETURNED_EVENT_TYPE),
)

events.register_event(
    mrp_events.MRP_PRODUCTION_RECEIVED_EVENT_TYPE,
    ledger_posting.ProductionReceivedPayload,
)
events.subscribe(
    mrp_events.MRP_PRODUCTION_RECEIVED_EVENT_TYPE,
    inventory_service.handle_production_received,
)
events.subscribe(
    mrp_events.MRP_PRODUCTION_RECEIVED_EVENT_TYPE,
    costing_service.handle_production_received,
)
events.subscribe(
    mrp_events.MRP_PRODUCTION_RECEIVED_EVENT_TYPE,
    ledger_posting.make_posting_handler(mrp_events.MRP_PRODUCTION_RECEIVED_EVENT_TYPE),
)


# ---------------------------------------------------------------------------
# Plugin runtime gate & loader bootstrap (ADR-010 / Week 10 Slice C + ADR-019)
#
# Built-in plugins declare `PLUGIN_MANIFEST` and are bootstrapped via loader
# alongside any installed entry points. Plugin-owned domain events are registered
# first so cross-plugin event subscribers pass loader validation cleanly.
# ---------------------------------------------------------------------------
events.register_event(
    tw_einvoice_events.TW_EINVOICE_ISSUED_EVENT_TYPE,
    tw_einvoice_events.TwEInvoiceIssuedPayload,
)
events.register_event(
    tw_einvoice_events.TW_EINVOICE_VOIDED_EVENT_TYPE,
    tw_einvoice_events.TwEInvoiceVoidedPayload,
)
events.register_event(
    tw_einvoice_events.TW_EINVOICE_ALLOWANCE_ISSUED_EVENT_TYPE,
    tw_einvoice_events.TwEInvoiceAllowanceIssuedPayload,
)
events.register_event(
    tw_einvoice_events.TW_EINVOICE_ALLOWANCE_VOIDED_EVENT_TYPE,
    tw_einvoice_events.TwEInvoiceAllowanceVoidedPayload,
)

BUILTIN_PLUGIN_MANIFESTS = (
    credit_limit.PLUGIN_MANIFEST,
    tw_einvoice_plugin.PLUGIN_MANIFEST,
    tw_tax_plugin.PLUGIN_MANIFEST,
    tw_reports_plugin.PLUGIN_MANIFEST,
)

set_plugin_runtime_gate(plugins_service.execute_with_plugin_gate_unchecked)
set_plugin_http_gate(plugins_service.require_plugin_enabled_and_config_unchecked)
for _plugin_manifest in plugins_loader.bootstrap_plugins(BUILTIN_PLUGIN_MANIFESTS):
    for _plugin_router in _plugin_manifest.routers:
        app.include_router(_plugin_router, prefix="/api/v1")
set_custom_data_validator(customfields_service.validate_and_normalize_custom_data_unchecked)
set_workflow_approval_gate(workflow_service.verify_workflow_approval_unchecked)
set_workflow_target_resolver(workflow_service.resolve_workflow_target_unchecked)
audit_capture.install_orm_audit_listener()
set_audit_sink(audit_capture.record_explicit_audit_event)
set_entity_translation_resolver(i18n_service.resolve_entity_translations_unchecked)
set_global_translation_resolver(i18n_service.resolve_global_translations_unchecked)
set_entity_translation_purger(i18n_service.purge_entity_translations_unchecked)


# ---------------------------------------------------------------------------
# Batch Export Provider Registrations (ADR-013 / Week 13 Slice C)
# ---------------------------------------------------------------------------


async def _export_customers(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.masterdata.models import Customer

    stmt = select(Customer).where(Customer.company_id == company_id).order_by(Customer.code)
    customers = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(c.id),
            "code": c.code,
            "name": c.name,
            "credit_limit": str(c.credit_limit),
            "currency_code": c.currency_code,
            "payment_terms_days": c.payment_terms_days,
            "is_active": c.is_active,
        }
        for c in customers
    ]


async def _export_suppliers(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.masterdata.models import Supplier

    stmt = select(Supplier).where(Supplier.company_id == company_id).order_by(Supplier.code)
    suppliers = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(s.id),
            "code": s.code,
            "name": s.name,
            "currency_code": s.currency_code,
            "payment_terms_days": s.payment_terms_days,
            "is_active": s.is_active,
        }
        for s in suppliers
    ]


async def _export_products(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.masterdata.models import Product

    stmt = select(Product).where(Product.company_id == company_id).order_by(Product.sku)
    products = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(p.id),
            "sku": p.sku,
            "name": p.name,
            "uom_id": str(p.uom_id),
            "list_price": str(p.list_price),
            "standard_cost": str(p.standard_cost),
            "is_active": p.is_active,
        }
        for p in products
    ]


async def _export_accounts(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.masterdata.models import Account

    stmt = select(Account).where(Account.company_id == company_id).order_by(Account.code)
    accounts = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(a.id),
            "code": a.code,
            "name": a.name,
            "type": a.type.value if hasattr(a.type, "value") else str(a.type),
            "is_control": a.is_control,
            "is_active": a.is_active,
        }
        for a in accounts
    ]


async def _export_sales_orders(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.sales.models import SalesOrder

    stmt = (
        select(SalesOrder).where(SalesOrder.company_id == company_id).order_by(SalesOrder.order_no)
    )
    orders = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(o.id),
            "order_no": o.order_no,
            "customer_id": str(o.customer_id),
            "total": str(o.total),
            "currency_code": o.currency_code,
            "status": str(o.status.value if hasattr(o.status, "value") else o.status),
        }
        for o in orders
    ]


async def _export_purchase_orders(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.purchase.models import PurchaseOrder

    stmt = (
        select(PurchaseOrder)
        .where(PurchaseOrder.company_id == company_id)
        .order_by(PurchaseOrder.order_no)
    )
    orders = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(o.id),
            "order_no": o.order_no,
            "supplier_id": str(o.supplier_id),
            "total": str(o.total),
            "currency_code": o.currency_code,
            "status": str(o.status.value if hasattr(o.status, "value") else o.status),
        }
        for o in orders
    ]


async def _export_invoices(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.receivables.models import Invoice

    stmt = select(Invoice).where(Invoice.company_id == company_id).order_by(Invoice.invoice_no)
    invoices = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(i.id),
            "invoice_no": i.invoice_no,
            "customer_id": str(i.customer_id),
            "total": str(i.total),
            "settled_amount": str(i.settled_amount),
            "status": str(i.status.value if hasattr(i.status, "value") else i.status),
            "invoice_date": str(i.invoice_date),
            "due_date": str(i.due_date),
        }
        for i in invoices
    ]


async def _export_payments(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.receivables.models import Payment

    stmt = select(Payment).where(Payment.company_id == company_id).order_by(Payment.payment_no)
    payments = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(p.id),
            "payment_no": p.payment_no,
            "customer_id": str(p.customer_id),
            "amount": str(p.amount),
            "allocated_amount": str(p.allocated_amount),
            "status": str(p.status.value if hasattr(p.status, "value") else p.status),
        }
        for p in payments
    ]


async def _export_vendor_bills(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.payables.models import VendorBill

    stmt = (
        select(VendorBill).where(VendorBill.company_id == company_id).order_by(VendorBill.bill_no)
    )
    bills = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(b.id),
            "bill_no": b.bill_no,
            "order_id": str(b.order_id),
            "supplier_id": str(b.supplier_id),
            "supplier_invoice_no": b.supplier_invoice_no,
            "total": str(b.total),
            "settled_amount": str(b.settled_amount),
            "status": str(b.status.value if hasattr(b.status, "value") else b.status),
            "bill_date": str(b.bill_date),
            "due_date": str(b.due_date),
        }
        for b in bills
    ]


async def _export_vendor_payments(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.payables.models import VendorPayment

    stmt = (
        select(VendorPayment)
        .where(VendorPayment.company_id == company_id)
        .order_by(VendorPayment.payment_no)
    )
    payments = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(p.id),
            "payment_no": p.payment_no,
            "supplier_id": str(p.supplier_id),
            "amount": str(p.amount),
            "allocated_amount": str(p.allocated_amount),
            "status": str(p.status.value if hasattr(p.status, "value") else p.status),
        }
        for p in payments
    ]


async def _export_journal_entries(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.ledger.models import JournalEntry

    stmt = (
        select(JournalEntry)
        .where(JournalEntry.company_id == company_id)
        .order_by(JournalEntry.entry_no)
    )
    entries = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(e.id),
            "entry_no": e.entry_no,
            "entry_date": str(e.entry_date),
        }
        for e in entries
    ]


async def _export_stock_summary(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.inventory.models import StockSummary

    stmt = (
        select(StockSummary)
        .where(StockSummary.company_id == company_id)
        .order_by(StockSummary.product_id)
    )
    items = (await session.scalars(stmt)).all()
    return [
        {
            "product_id": str(s.product_id),
            "on_hand": str(s.on_hand),
        }
        for s in items
    ]


async def _export_cost_adjustments(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.costing.models import CostAdjustment

    stmt = (
        select(CostAdjustment)
        .where(CostAdjustment.company_id == company_id)
        .order_by(CostAdjustment.adjustment_no)
    )
    adjustments = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(a.id),
            "adjustment_no": a.adjustment_no,
            "adjustment_type": str(
                a.adjustment_type.value
                if hasattr(a.adjustment_type, "value")
                else a.adjustment_type
            ),
            "status": str(a.status.value if hasattr(a.status, "value") else a.status),
            "product_id": str(a.product_id),
            "order_id": str(a.order_id) if a.order_id is not None else "",
            "amount": str(a.amount),
            "adjustment_date": str(a.adjustment_date),
            "reason": a.reason,
        }
        for a in adjustments
    ]


async def _export_product_cost_summaries(
    session: AsyncSession, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.modules.costing.models import ProductCostSummary

    stmt = (
        select(ProductCostSummary)
        .where(ProductCostSummary.company_id == company_id)
        .order_by(ProductCostSummary.product_id)
    )
    summaries = (await session.scalars(stmt)).all()
    return [
        {
            "product_id": str(s.product_id),
            "tracked_qty": str(s.tracked_qty),
            "total_cost_value": str(s.total_cost_value),
            "moving_avg_cost": str(s.moving_avg_cost),
        }
        for s in summaries
    ]


async def _export_boms(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.mrp.models import Bom

    stmt = select(Bom).where(Bom.company_id == company_id).order_by(Bom.code)
    boms = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(b.id),
            "code": b.code,
            "product_id": str(b.product_id),
            "output_qty": str(b.output_qty),
            "is_active": b.is_active,
        }
        for b in boms
    ]


async def _export_work_orders(session: AsyncSession, company_id: uuid.UUID) -> list[dict[str, Any]]:
    from app.modules.mrp.models import WorkOrder

    stmt = select(WorkOrder).where(WorkOrder.company_id == company_id).order_by(WorkOrder.wo_no)
    orders = (await session.scalars(stmt)).all()
    return [
        {
            "id": str(o.id),
            "wo_no": o.wo_no,
            "bom_id": str(o.bom_id),
            "product_id": str(o.product_id),
            "planned_qty": str(o.planned_qty),
            "completed_qty": str(o.completed_qty),
            "wip_balance": str(o.wip_balance),
            "status": str(o.status.value if hasattr(o.status, "value") else o.status),
        }
        for o in orders
    ]


def register_default_export_providers() -> None:
    register_export_provider(BatchEntityType.CUSTOMER, _export_customers)
    register_export_provider(BatchEntityType.SUPPLIER, _export_suppliers)
    register_export_provider(BatchEntityType.PRODUCT, _export_products)
    register_export_provider(BatchEntityType.ACCOUNT, _export_accounts)
    register_export_provider(BatchEntityType.SALES_ORDER, _export_sales_orders)
    register_export_provider(BatchEntityType.PURCHASE_ORDER, _export_purchase_orders)
    register_export_provider(BatchEntityType.INVOICE, _export_invoices)
    register_export_provider(BatchEntityType.PAYMENT, _export_payments)
    register_export_provider(BatchEntityType.VENDOR_BILL, _export_vendor_bills)
    register_export_provider(BatchEntityType.VENDOR_PAYMENT, _export_vendor_payments)
    register_export_provider(BatchEntityType.JOURNAL_ENTRY, _export_journal_entries)
    register_export_provider(BatchEntityType.STOCK_SUMMARY, _export_stock_summary)
    register_export_provider(BatchEntityType.COST_ADJUSTMENT, _export_cost_adjustments)
    register_export_provider(BatchEntityType.PRODUCT_COST_SUMMARY, _export_product_cost_summaries)
    register_export_provider(BatchEntityType.BOM, _export_boms)
    register_export_provider(BatchEntityType.WORK_ORDER, _export_work_orders)
    register_export_provider(BatchEntityType.AUDIT_LOG, audit_service.export_audit_logs_for_batch)
    register_export_provider(
        BatchEntityType.ENTITY_TRANSLATION, i18n_service.export_entity_translations_for_batch
    )


register_default_export_providers()
