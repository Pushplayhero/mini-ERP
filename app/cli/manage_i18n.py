"""CLI tool for managing global and tenant-scoped i18n translations (ADR-022 / Phase 5C).

Global reference translations (`uom`, `currency`) are CLI-only (mirroring
`app.cli.manage_reference_data`). Tenant entity translations are also manageable
from HTTP (`/api/v1/i18n/translations`) or via this operator CLI.

Entry points:
    uv run python -m app.cli.manage_i18n set-global --entity-type currency \\
        --key TWD --locale zh-TW --value 新台幣
    uv run python -m app.cli.manage_i18n list-global [--entity-type currency] [--locale zh-TW]
    uv run python -m app.cli.manage_i18n delete-global --entity-type currency \\
        --key TWD --locale zh-TW
    uv run python -m app.cli.manage_i18n set-entity --company-id <UUID> \\
        --entity-type account --entity-id <UUID> --field name --locale zh-TW --value 現金
    uv run python -m app.cli.manage_i18n list-entity --company-id <UUID> \\
        [--entity-type account] [--locale zh-TW]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorization import ActorContext, actor_context
from app.core.db import dispose_engine, get_session_factory
from app.core.exceptions import (
    ActionDeniedError,
    ConflictError,
    DomainValidationError,
    NotFoundError,
)
from app.core.i18n import GlobalTranslatableEntityType, TranslatableEntityType
from app.core.tenancy import company_context
from app.platform.i18n import service as i18n_service
from app.platform.i18n.schemas import (
    EntityTranslationBulkUpsert,
    EntityTranslationUpsertItem,
    GlobalTranslationUpsertItem,
)

I18N_ADMIN_ACTOR = ActorContext(
    user_id=uuid.UUID("00000000-0000-0000-0000-000000000009"),
    permission_codes=frozenset(
        {
            "platform.i18n.read",
            "platform.i18n.manage",
            "platform.i18n.global_manage",
        }
    ),
    is_system_actor=True,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage mini-ERP i18n translations.")
    sub = parser.add_subparsers(dest="command", required=True)

    set_g = sub.add_parser("set-global", help="Create or update a global reference translation.")
    set_g.add_argument(
        "--entity-type", required=True, choices=[e.value for e in GlobalTranslatableEntityType]
    )
    set_g.add_argument("--key", required=True, help="Reference code (e.g. TWD, EA).")
    set_g.add_argument("--field", default="name", help="Field name (default: name).")
    set_g.add_argument("--locale", required=True, help="Target locale (en, zh-TW).")
    set_g.add_argument("--value", required=True, help="Translated display value.")

    list_g = sub.add_parser("list-global", help="List global reference translations.")
    list_g.add_argument(
        "--entity-type", choices=[e.value for e in GlobalTranslatableEntityType], default=None
    )
    list_g.add_argument("--key", default=None)
    list_g.add_argument("--locale", default=None)

    del_g = sub.add_parser("delete-global", help="Delete a global reference translation.")
    del_g.add_argument(
        "--entity-type", required=True, choices=[e.value for e in GlobalTranslatableEntityType]
    )
    del_g.add_argument("--key", required=True)
    del_g.add_argument("--field", default="name")
    del_g.add_argument("--locale", required=True)

    set_e = sub.add_parser("set-entity", help="Create or update a tenant entity translation.")
    set_e.add_argument("--company-id", required=True, type=uuid.UUID)
    set_e.add_argument(
        "--entity-type", required=True, choices=[e.value for e in TranslatableEntityType]
    )
    set_e.add_argument("--entity-id", required=True, type=uuid.UUID)
    set_e.add_argument("--field", required=True, help="Translatable field (name, label, notes).")
    set_e.add_argument("--locale", required=True, help="Target locale (en, zh-TW).")
    set_e.add_argument("--value", required=True, help="Translated display value.")

    list_e = sub.add_parser("list-entity", help="List tenant entity translations.")
    list_e.add_argument("--company-id", required=True, type=uuid.UUID)
    list_e.add_argument(
        "--entity-type", choices=[e.value for e in TranslatableEntityType], default=None
    )
    list_e.add_argument("--entity-id", type=uuid.UUID, default=None)
    list_e.add_argument("--field", default=None)
    list_e.add_argument("--locale", default=None)

    return parser


async def _dispatch(args: argparse.Namespace, session: AsyncSession) -> None:
    with actor_context(I18N_ADMIN_ACTOR):
        if args.command == "set-global":
            row = await i18n_service.upsert_global_translation(
                session,
                GlobalTranslationUpsertItem(
                    entity_type=GlobalTranslatableEntityType(args.entity_type),
                    entity_key=args.key,
                    field_name=args.field,
                    locale=args.locale,
                    translated_value=args.value,
                ),
            )
            print(
                f"Saved global translation: {row.entity_type}:{row.entity_key}"
                f".{row.field_name} [{row.locale}] = {row.translated_value}"
            )
        elif args.command == "list-global":
            rows = await i18n_service.list_global_translations(
                session,
                entity_type=(
                    GlobalTranslatableEntityType(args.entity_type) if args.entity_type else None
                ),
                entity_key=args.key,
                locale=args.locale,
            )
            for row in rows:
                print(
                    f"{row.entity_type}:{row.entity_key}.{row.field_name} "
                    f"[{row.locale}] = {row.translated_value}"
                )
        elif args.command == "delete-global":
            await i18n_service.delete_global_translation(
                session,
                GlobalTranslatableEntityType(args.entity_type),
                args.key,
                args.locale,
                field_name=args.field,
            )
            print(f"Deleted global translation: {args.entity_type}:{args.key} [{args.locale}]")
        elif args.command == "set-entity":
            with company_context(args.company_id):
                entity_rows = await i18n_service.upsert_entity_translations(
                    session,
                    EntityTranslationBulkUpsert(
                        items=[
                            EntityTranslationUpsertItem(
                                entity_type=TranslatableEntityType(args.entity_type),
                                entity_id=args.entity_id,
                                field_name=args.field,
                                locale=args.locale,
                                translated_value=args.value,
                            )
                        ]
                    ),
                )
            item = entity_rows[0]
            print(
                f"Saved entity translation: id={item.id} {item.entity_type}:{item.entity_id}"
                f".{item.field_name} [{item.locale}] = {item.translated_value}"
            )
        elif args.command == "list-entity":
            with company_context(args.company_id):
                entity_list = await i18n_service.list_entity_translations(
                    session,
                    entity_type=(
                        TranslatableEntityType(args.entity_type) if args.entity_type else None
                    ),
                    entity_id=args.entity_id,
                    field_name=args.field,
                    locale=args.locale,
                )
            for item in entity_list:
                print(
                    f"{item.id} {item.entity_type}:{item.entity_id}.{item.field_name} "
                    f"[{item.locale}] = {item.translated_value}"
                )


async def _main(
    argv: list[str] | None = None,
    *,
    session: AsyncSession | None = None,
    dispose: bool = True,
) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1

    try:
        if session is not None:
            await _dispatch(args, session)
        else:
            session_factory = get_session_factory()
            async with session_factory() as db_session:
                await _dispatch(args, db_session)
    except (
        ConflictError,
        DomainValidationError,
        ValidationError,
        NotFoundError,
        ActionDeniedError,
        ValueError,
    ) as exc:
        print(f"manage_i18n error: {exc}", file=sys.stderr)
        return 1
    finally:
        if session is None and dispose:
            await dispose_engine()
    return 0


def main() -> int:
    return asyncio.run(_main())


if __name__ == "__main__":
    raise SystemExit(main())
