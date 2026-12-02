"""Operator CLI for verifying integrity and archiving immutable audit logs (ADR-020).

Entry points:
    `uv run python -m app.cli.manage_audit verify-integrity`
    `    (--company-code <C> | --company-id <ID> | --all-companies)`
    `uv run python -m app.cli.manage_audit export-archive`
    `    (--company-code <C> | --company-id <ID>) --output <PATH>`
    `    [--format jsonl|csv] [--from <ISO>] [--to <ISO>] [--include-bom]`
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

# Side-effecting import: wires composition root and audit listeners
from app import main as _app_main  # noqa: F401
from app.core.authorization import ActorContext, actor_context
from app.core.db import dispose_engine, get_session_factory
from app.core.exceptions import (
    ActionDeniedError,
    DomainValidationError,
    NotFoundError,
)
from app.core.tenancy import company_context
from app.modules.masterdata import service as masterdata_service
from app.platform.audit import service as audit_service
from app.platform.audit.schemas import AuditIntegrityReport

AUDIT_CLI_ACTOR = ActorContext(
    user_id=uuid.UUID("00000000-0000-0000-0000-000000000017"),
    permission_codes=frozenset({"platform.audit.read"}),
    is_system_actor=True,
)


async def _resolve_company_id(
    session: AsyncSession,
    *,
    company_code: str | None = None,
    company_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, str]:
    if company_code is None and company_id is None:
        raise DomainValidationError("Either --company-code or --company-id must be provided.")
    cleaned_code = company_code.strip() if company_code is not None else None
    if company_code is not None and not cleaned_code:
        raise DomainValidationError("Company code must not be empty.")

    if company_id is not None:
        company = await masterdata_service.load_company_unchecked(session, company_id)
        if cleaned_code is not None and company.code != cleaned_code:
            raise DomainValidationError(
                f"Company ID {company_id} has code {company.code!r}, which does not match "
                f"provided code {cleaned_code!r}."
            )
        return company.id, company.code

    assert cleaned_code is not None
    companies = await masterdata_service.list_companies_unchecked(session)
    for c in companies:
        if c.code == cleaned_code:
            return c.id, c.code
    raise NotFoundError("Company", cleaned_code)


async def verify_audit_integrity(
    *,
    company_code: str | None = None,
    company_id: uuid.UUID | None = None,
    all_companies: bool = False,
    session: AsyncSession | None = None,
) -> list[AuditIntegrityReport]:
    """Run SHA-256 `record_hash` verification across one or all tenants."""
    if all_companies and (company_code is not None or company_id is not None):
        raise DomainValidationError("Cannot combine --all-companies with company_code/company_id.")
    if not all_companies and company_code is None and company_id is None:
        raise DomainValidationError("Provide --company-code, --company-id, or --all-companies.")

    async def _run(s: AsyncSession, *, rollback_per_company: bool) -> list[AuditIntegrityReport]:
        if all_companies:
            companies = await masterdata_service.list_companies_unchecked(s)
            targets = sorted(((c.id, c.code) for c in companies), key=lambda item: item[1])
        else:
            cid, ccode = await _resolve_company_id(
                s, company_code=company_code, company_id=company_id
            )
            targets = [(cid, ccode)]

        reports: list[AuditIntegrityReport] = []
        for cid, _ccode in targets:
            with actor_context(AUDIT_CLI_ACTOR), company_context(cid):
                reports.append(await audit_service.verify_company_audit_integrity(s))
            if rollback_per_company:
                await s.rollback()
        return reports

    if session is not None:
        return await _run(session, rollback_per_company=False)
    async with get_session_factory()() as db_session:
        return await _run(db_session, rollback_per_company=True)


async def export_audit_archive(
    *,
    output_path: Path,
    company_code: str | None = None,
    company_id: uuid.UUID | None = None,
    fmt: str = "jsonl",
    occurred_from: datetime | None = None,
    occurred_to: datetime | None = None,
    include_bom: bool = False,
    max_rows: int = 100_000,
    session: AsyncSession | None = None,
) -> tuple[int, str]:
    """Export audit records atomically to `output_path` and return `(row_count, sha256_hex)`."""
    norm_fmt = fmt.strip().lower()
    if norm_fmt not in {"jsonl", "csv"}:
        raise DomainValidationError("--format must be 'jsonl' or 'csv'.")
    if output_path.is_dir():
        raise DomainValidationError(f"Output path {output_path} is a directory.")
    if output_path.is_symlink():
        raise DomainValidationError(f"Refusing to overwrite symlink output path {output_path}.")

    async def _run(s: AsyncSession) -> tuple[str, int]:
        cid, _ = await _resolve_company_id(s, company_code=company_code, company_id=company_id)
        with actor_context(AUDIT_CLI_ACTOR), company_context(cid):
            return await audit_service.export_audit_logs_with_count(
                s,
                occurred_from=occurred_from,
                occurred_to=occurred_to,
                fmt=norm_fmt,
                include_bom=include_bom,
                max_rows=max_rows,
            )

    if session is not None:
        content, row_count = await _run(session)
    else:
        async with get_session_factory()() as db_session:
            content, row_count = await _run(db_session)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = content.encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(raw_bytes)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return row_count, digest


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError as exc:
        raise DomainValidationError(f"Invalid ISO datetime {raw!r}: {exc}") from exc


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify integrity and export archives of immutable audit logs."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_verify = sub.add_parser("verify-integrity", help="Verify record_hash integrity per company.")
    p_verify.add_argument("--company-code", help="Target company code.")
    p_verify.add_argument("--company-id", type=uuid.UUID, help="Target company UUID.")
    p_verify.add_argument("--all-companies", action="store_true", help="Verify all companies.")

    p_export = sub.add_parser("export-archive", help="Export immutable audit logs to file.")
    p_export.add_argument("--company-code", help="Target company code.")
    p_export.add_argument("--company-id", type=uuid.UUID, help="Target company UUID.")
    p_export.add_argument("--output", required=True, type=Path, help="Destination archive file.")
    p_export.add_argument(
        "--format", dest="fmt", default="jsonl", choices=["jsonl", "csv"], help="Archive format."
    )
    p_export.add_argument("--from", dest="occurred_from", help="Lower ISO-8601 timestamp bound.")
    p_export.add_argument("--to", dest="occurred_to", help="Upper ISO-8601 timestamp bound.")
    p_export.add_argument(
        "--include-bom", action="store_true", help="Prepend UTF-8 BOM when exporting CSV."
    )
    p_export.add_argument(
        "--max-rows", type=int, default=100_000, help="Maximum rows allowed in a single archive."
    )

    return parser.parse_args(argv)


async def _main(argv: list[str] | None = None, *, dispose: bool = True) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.subcommand == "verify-integrity":
            reports = await verify_audit_integrity(
                company_code=args.company_code,
                company_id=args.company_id,
                all_companies=args.all_companies,
            )
            has_corruption = False
            for r in reports:
                print(
                    f"company={r.company_id} checked={r.total_checked} "
                    f"valid={r.valid_count} corrupted={len(r.corrupted_ids)}"
                )
                if r.corrupted_ids:
                    has_corruption = True
                    print(
                        f"  corrupted_ids={','.join(str(x) for x in r.corrupted_ids)}",
                        file=sys.stderr,
                    )
            return 1 if has_corruption else 0

        if args.subcommand == "export-archive":
            row_count, digest = await export_audit_archive(
                output_path=args.output,
                company_code=args.company_code,
                company_id=args.company_id,
                fmt=args.fmt,
                occurred_from=_parse_iso_dt(args.occurred_from),
                occurred_to=_parse_iso_dt(args.occurred_to),
                include_bom=args.include_bom,
                max_rows=args.max_rows,
            )
            print(
                f"Exported {row_count} audit row(s) to {args.output} "
                f"(format={args.fmt}, sha256={digest})"
            )
            return 0

        print(f"Unknown subcommand: {args.subcommand}", file=sys.stderr)
        return 1
    except (
        DomainValidationError,
        ValidationError,
        NotFoundError,
        ActionDeniedError,
        OSError,
        ValueError,
    ) as exc:
        print(f"manage_audit error: {exc}", file=sys.stderr)
        return 1
    finally:
        if dispose:
            await dispose_engine()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
