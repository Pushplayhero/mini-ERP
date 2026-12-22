"""platform_i18n: multi-language translation tables, locale defaults, and permissions (ADR-022)

Revision ID: b7c8d9e0f1a2
Revises: a6b7c8d9e0f1
Create Date: 2026-12-22 15:25:00.000000

Adds:
- Forced-RLS tenant-scoped table `entity_translations` (`57 -> 58` forced-RLS tables)
- Global reference translation table `global_translations` (`uom`, `currency`)
- `companies.default_locale` (`NOT NULL DEFAULT 'en'`) and `users.preferred_locale` (`NULL`)
- Seeds permissions `platform.i18n.read`, `platform.i18n.manage`, and
  `platform.i18n.global_manage` (`104 -> 107` total permissions), granted to `admin`
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7c8d9e0f1a2"
down_revision: str | None = "a6b7c8d9e0f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSIONS_CATALOG: list[dict[str, str]] = [
    {
        "code": "platform.i18n.read",
        "description": "View tenant-scoped entity translations.",
    },
    {
        "code": "platform.i18n.manage",
        "description": "Create, update, and delete tenant-scoped entity translations.",
    },
    {
        "code": "platform.i18n.global_manage",
        "description": "Manage global reference data translations (uom, currency) via CLI.",
    },
]


def upgrade() -> None:
    permissions_table = sa.table(
        "permissions",
        sa.column("code", sa.String),
        sa.column("description", sa.String),
    )
    role_permissions_table = sa.table(
        "role_permissions",
        sa.column("role_code", sa.String),
        sa.column("permission_code", sa.String),
    )
    op.bulk_insert(permissions_table, PERMISSIONS_CATALOG)
    op.bulk_insert(
        role_permissions_table,
        [{"role_code": "admin", "permission_code": item["code"]} for item in PERMISSIONS_CATALOG],
    )

    op.add_column(
        "companies",
        sa.Column(
            "default_locale",
            sa.String(length=16),
            server_default=sa.text("'en'"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_companies_default_locale_valid",
        "companies",
        "default_locale IN ('en', 'zh-TW')",
    )

    op.add_column(
        "users",
        sa.Column("preferred_locale", sa.String(length=16), nullable=True),
    )
    op.create_check_constraint(
        "ck_users_preferred_locale_valid",
        "users",
        "preferred_locale IS NULL OR preferred_locale IN ('en', 'zh-TW')",
    )

    op.create_table(
        "entity_translations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("entity_id", sa.UUID(), nullable=False),
        sa.Column("field_name", sa.String(length=64), nullable=False),
        sa.Column("locale", sa.String(length=16), nullable=False),
        sa.Column("translated_value", sa.String(length=500), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            "entity_type IN ('customer', 'supplier', 'product', 'account', "
            "'custom_field_definition', 'bom')",
            name="ck_entity_translations_entity_type_valid",
        ),
        sa.CheckConstraint(
            "(entity_type IN ('customer', 'supplier', 'product', 'account') "
            "AND field_name = 'name') OR "
            "(entity_type = 'custom_field_definition' AND field_name = 'label') OR "
            "(entity_type = 'bom' AND field_name = 'notes')",
            name="ck_entity_translations_field_name_valid",
        ),
        sa.CheckConstraint(
            "locale IN ('en', 'zh-TW')",
            name="ck_entity_translations_locale_valid",
        ),
        sa.CheckConstraint(
            "length(btrim(translated_value)) > 0",
            name="ck_entity_translations_value_nonempty",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "company_id",
            "entity_type",
            "entity_id",
            "field_name",
            "locale",
            name="uq_entity_translations_key",
        ),
    )
    op.create_index(
        "ix_entity_translations_lookup",
        "entity_translations",
        ["company_id", "entity_type", "field_name", "locale", "entity_id"],
        unique=False,
    )

    op.execute(sa.text("REVOKE ALL ON TABLE entity_translations FROM mini_erp_app"))
    op.execute(
        sa.text("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE entity_translations TO mini_erp_app")
    )
    op.execute(sa.text("ALTER TABLE entity_translations ENABLE ROW LEVEL SECURITY"))
    op.execute(sa.text("ALTER TABLE entity_translations FORCE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            "CREATE POLICY tenant_isolation_policy ON entity_translations "
            "FOR ALL "
            "USING (company_id = app_current_company_id()) "
            "WITH CHECK (company_id = app_current_company_id())"
        )
    )

    op.create_table(
        "global_translations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("entity_type", sa.String(length=32), nullable=False),
        sa.Column("entity_key", sa.String(length=32), nullable=False),
        sa.Column("field_name", sa.String(length=32), nullable=False),
        sa.Column("locale", sa.String(length=16), nullable=False),
        sa.Column("translated_value", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "entity_type IN ('uom', 'currency')",
            name="ck_global_translations_entity_type_valid",
        ),
        sa.CheckConstraint(
            "field_name = 'name'",
            name="ck_global_translations_field_name_valid",
        ),
        sa.CheckConstraint(
            "length(btrim(entity_key)) > 0",
            name="ck_global_translations_entity_key_nonempty",
        ),
        sa.CheckConstraint(
            "locale IN ('en', 'zh-TW')",
            name="ck_global_translations_locale_valid",
        ),
        sa.CheckConstraint(
            "length(btrim(translated_value)) > 0",
            name="ck_global_translations_value_nonempty",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "entity_type",
            "entity_key",
            "field_name",
            "locale",
            name="uq_global_translations_key",
        ),
    )
    op.create_index(
        "ix_global_translations_lookup",
        "global_translations",
        ["entity_type", "field_name", "locale", "entity_key"],
        unique=False,
    )
    op.execute(sa.text("REVOKE ALL ON TABLE global_translations FROM mini_erp_app"))
    op.execute(
        sa.text("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE global_translations TO mini_erp_app")
    )


def downgrade() -> None:
    op.execute(sa.text("REVOKE ALL ON TABLE global_translations FROM mini_erp_app"))
    op.drop_index("ix_global_translations_lookup", table_name="global_translations")
    op.drop_table("global_translations")

    op.execute(sa.text("DROP POLICY IF EXISTS tenant_isolation_policy ON entity_translations"))
    op.execute(sa.text("ALTER TABLE entity_translations NO FORCE ROW LEVEL SECURITY"))
    op.execute(sa.text("ALTER TABLE entity_translations DISABLE ROW LEVEL SECURITY"))
    op.execute(sa.text("REVOKE ALL ON TABLE entity_translations FROM mini_erp_app"))
    op.drop_index("ix_entity_translations_lookup", table_name="entity_translations")
    op.drop_table("entity_translations")

    op.drop_constraint("ck_users_preferred_locale_valid", "users", type_="check")
    op.drop_column("users", "preferred_locale")

    op.drop_constraint("ck_companies_default_locale_valid", "companies", type_="check")
    op.drop_column("companies", "default_locale")

    role_permissions_table = sa.table(
        "role_permissions",
        sa.column("role_code", sa.String),
        sa.column("permission_code", sa.String),
    )
    permissions_table = sa.table(
        "permissions",
        sa.column("code", sa.String),
    )
    codes = [item["code"] for item in PERMISSIONS_CATALOG]
    op.execute(
        role_permissions_table.delete().where(role_permissions_table.c.permission_code.in_(codes))
    )
    op.execute(permissions_table.delete().where(permissions_table.c.code.in_(codes)))
