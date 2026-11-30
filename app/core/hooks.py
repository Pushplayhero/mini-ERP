"""Minimal hook registry — ADR-006 Decision 1 + Consensus Revision R3.

Mirrors `app.core.events`'s style deliberately (module-level private dict +
module-level functions, not a class instance) — same reasoning as that
module's docstring: `app.main` (and, per ADR-006, `app.plugins.*`) just does
`from app.core import hooks` and calls `hooks.register(...)`.

**Hooks vs. events — two mechanisms, kept conceptually distinct on purpose**
(ADR-006 Decision 1, Option B explicitly rejected): `app.core.events`
announces facts that already happened, durably (outboxed, replayable).
A hook point is the opposite kind of thing — a synchronous, in-process
veto/augment point invoked *before* a state transition is allowed to
happen, never durably recorded, never replayed. Reusing the event bus for
"sales.order.confirming" would put a maybe-never-happened veto question
into the same durable log as facts, which is meaningless (or actively
misleading) to a future replay/webhook consumer. So: events = "what
happened", hooks = "should this be allowed to happen" — two mechanisms,
each honest about what it is.

**Execution semantics**: handlers for a given `hook_name` run sequentially,
in registration order, inside the caller's existing transaction/session —
nothing here opens a savepoint or catches exceptions on the caller's
behalf. A handler exception propagates unchanged (fail-closed): the calling
service function's transaction is expected to abort, exactly like an
`app.core.events` subscriber exception aborts a `publish()` call. A hook
point with zero registered handlers is a **silent no-op** — the calling
module (`sales`, here) must never need to know or care whether anything is
listening; that indifference is the entire point of "customize without
forking the core" (see `app/plugins/README.md`).

**Trust model** (master-plan §10.3): hook handlers are admin-installed,
trusted, in-process Python code — no sandboxing, no resource limits, no
signature verification. A hook that wants to reject a business operation
must raise an `app.core.exceptions.AppError` subclass so the existing
exception handlers in `app.main` map it to a proper HTTP status; a plugin
raising a bare `Exception` is a plugin bug and surfaces as an honest 500.

`unregister`/`reset` ship from day one (ADR-006 R3) — an append-only
registry makes the "pull the plugin out and prove the decoupling" test
(the ADR's central demonstration) unwritable.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugins import get_plugin_runtime_gate, parse_semver


@dataclass(frozen=True)
class HookContext:
    """The minimum a hook handler needs to veto or augment an in-flight operation.

    Deliberately a plain frozen dataclass, not a pydantic model: unlike an
    `app.core.events` payload, a `HookContext` never crosses a
    serialization boundary (it is never outboxed, replayed, or sent over
    HTTP) — it is built and consumed entirely in-process, within the same
    call stack, so pydantic's validation/serialization machinery would add
    nothing here. Frozen so a handler cannot mutate the context out from
    under later handlers in the same `run()` call — a handler that wants to
    affect the operation raises (veto) rather than silently edits shared
    state.

    Week 4 has exactly one hook point (`sales.order.validate_confirm`), so
    every field below is what that point's one consumer
    (`app.plugins.credit_limit.check_credit_limit`) needs: which company/
    order/customer this is, and the order total the credit check sums
    against. Future hook points are expected to define their own, more
    specific context types rather than keep widening this one — this shape
    is Week 4's, not a permanent "the" hook context for all future points.
    """

    company_id: uuid.UUID
    order_id: uuid.UUID
    order_no: str | None
    customer_id: uuid.UUID
    total: Decimal
    supplier_id: uuid.UUID | None = None
    product_id: uuid.UUID | None = None
    invoice_id: uuid.UUID | None = None
    invoice_no: str | None = None


HookHandler = Callable[[AsyncSession, HookContext], Awaitable[None]]

# ---------------------------------------------------------------------------
# Registry (module-level state, mirroring app.core.events's style)
# ---------------------------------------------------------------------------

_handlers: dict[str, list[HookHandler]] = {}
_hook_specs: dict[str, str] = {}


def define_hook_point(hook_name: str, version: str) -> None:
    """Declare a versioned hook point contract (ADR-010).

    Validates `version` as strict SemVer and registers `hook_name` into `_hook_specs`.
    Static definitions survive `reset()` calls so test suites do not wipe module-level declarations.
    """
    parse_semver(version)
    _hook_specs[hook_name] = version


def get_hook_point_version(hook_name: str) -> str | None:
    """Return the declared SemVer version of `hook_name`, or None if undefined."""
    return _hook_specs.get(hook_name)


def defined_hook_points() -> Mapping[str, str]:
    """Return a read-only mapping of all declared hook points and their versions."""
    return dict(_hook_specs)


def register(hook_name: str, fn: HookHandler) -> None:
    """Register `fn` to run (in registration order) whenever `hook_name` fires."""
    _handlers.setdefault(hook_name, []).append(fn)


def unregister(hook_name: str, fn: HookHandler) -> None:
    """Remove every registration of `fn` from `hook_name`'s handler list (ADR-006 R3).

    Silently no-ops if `hook_name` has no registered handlers, or if `fn`
    was never registered for it — same "discard, don't punish an
    already-true postcondition" choice as `app.core.events.unregister`,
    documented once there.

    Diff-review fix: removes *every* occurrence of `fn`, not just the
    first. `list.remove()` only strips one match, so if `fn` had somehow
    been registered twice, a single `unregister` call used to leave it
    still active — silently contradicting this function's own documented
    postcondition ("this is not listening"). No normal path double-
    registers (`app.main` registers the credit-limit plugin exactly once,
    at import time), but nothing enforced that invariant either, and the
    postcondition should hold regardless of how many times something was
    registered.
    """
    handlers = _handlers.get(hook_name)
    if handlers is None:
        return
    _handlers[hook_name] = [h for h in handlers if h != fn]


def reset() -> None:
    """Clear every registered handler for every hook point (test-only, ADR-006 R3).

    Not called by any application code path — `app.main` registers the
    credit-limit plugin once at import time and that registration is meant
    to live for the process's whole lifetime. Tests that call this must
    save/restore around it if other tests in the same session depend on a
    real registration surviving (see `tests/core/test_hooks.py`'s fixture).
    """
    _handlers.clear()


async def run(hook_name: str, session: AsyncSession, context: HookContext) -> None:
    """Call every handler registered for `hook_name`, in registration order.

    No handlers registered -> no-op (the calling module never needs to know
    whether anything is listening). Any handler exception propagates
    unchanged — fail-closed, no handler's exception is ever caught here on
    the caller's behalf.

    If a handler carries `__plugin_name__` and `PluginRuntimeGate` is wired
    (ADR-010 Decisions 2 & 4), the execution is passed through the gate to
    evaluate tenant enablement and inject validated plugin configuration.
    """
    gate = get_plugin_runtime_gate()
    for handler in _handlers.get(hook_name, []):
        plugin_name = getattr(handler, "__plugin_name__", None)
        if plugin_name is not None and gate is not None:

            async def _invoke(h: HookHandler = handler) -> None:
                await h(session, context)

            await gate(session, plugin_name, _invoke)
        else:
            await handler(session, context)
