"""platform_audit: immutable audit_logs table, trigger, RLS, and permission (ADR-020)

Revision ID: f5a6b7c8d9e0
Revises: e4f5a6b7c8d9
Create Date: 2026-12-02 09:30:00.000000

Creates:
- Single-tenant table `audit_logs` with CHECK constraints and 3 composite indexes
- Database-level immutability trigger `trg_audit_logs_immutable` (`BEFORE UPDATE OR DELETE`)
- Least-privilege grants for `mini_erp_app` (`SELECT, INSERT` only — `UPDATE`/`DELETE` revoked)
- Forced PostgreSQL Row-Level Security (`tenant_isolation_policy`, `54 -> 55` tables)
- Seeds permission `platform.audit.read` (`101 -> 102`) granted to `admin`
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f5a6b7c8d9e0"
down_revision: str | None = "e4f5a6b7c8d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSIONS_CATALOG: list[dict[str, str]] = [
    {
        "code": "platform.audit.read",
        "description": "View and export immutable audit trail logs in the active company.",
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

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("actor_id", sa.UUID(), nullable=True),
        sa.Column(
            "actor_is_system",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("session_id", sa.UUID(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.Column("request_id", sa.String(length=128), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("entity_id", sa.String(length=128), nullable=False),
        sa.Column("before_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("record_hash", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "source IN ('orm', 'service', 'auth', 'cli')",
            name="ck_audit_logs_source_valid",
        ),
        sa.CheckConstraint(
            "length(btrim(action)) > 0",
            name="ck_audit_logs_action_nonempty",
        ),
        sa.CheckConstraint(
            "length(btrim(entity_type)) > 0",
            name="ck_audit_logs_entity_type_nonempty",
        ),
        sa.CheckConstraint(
            "length(btrim(entity_id)) > 0",
            name="ck_audit_logs_entity_id_nonempty",
        ),
        sa.CheckConstraint(
            "record_hash ~ '^[0-9a-f]{64}$'",
            name="ck_audit_logs_record_hash_hex64",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_audit_logs_company_occurred_at",
        "audit_logs",
        ["company_id", sa.text("occurred_at DESC"), sa.text("id DESC")],
        unique=False,
    )
    op.create_index(
        "ix_audit_logs_company_entity",
        "audit_logs",
        ["company_id", "entity_type", "entity_id", sa.text("occurred_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_audit_logs_company_actor",
        "audit_logs",
        ["company_id", "actor_id", sa.text("occurred_at DESC")],
        unique=False,
    )

    op.execute(
        sa.text(
            """
            CREATE FUNCTION audit_block_mutation() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION
                    'audit_logs is append-only and immutable (attempted % on %)',
                    TG_OP, TG_TABLE_NAME;
                RETURN NULL;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER trg_audit_logs_immutable
            BEFORE UPDATE OR DELETE ON audit_logs
            FOR EACH ROW EXECUTE FUNCTION audit_block_mutation();
            """
        )
    )

    op.execute(sa.text("REVOKE ALL ON TABLE audit_logs FROM mini_erp_app"))
    op.execute(sa.text("GRANT SELECT, INSERT ON TABLE audit_logs TO mini_erp_app"))
    op.execute(sa.text("ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY"))
    op.execute(sa.text("ALTER TABLE audit_logs FORCE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            "CREATE POLICY tenant_isolation_policy ON audit_logs "
            "FOR ALL "
            "USING (company_id = app_current_company_id()) "
            "WITH CHECK (company_id = app_current_company_id())"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON audit_logs"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS audit_block_mutation()"))
    op.execute(sa.text("DROP POLICY IF EXISTS tenant_isolation_policy ON audit_logs"))
    op.execute(sa.text("ALTER TABLE audit_logs NO FORCE ROW LEVEL SECURITY"))
    op.execute(sa.text("ALTER TABLE audit_logs DISABLE ROW LEVEL SECURITY"))
    op.execute(sa.text("REVOKE ALL ON TABLE audit_logs FROM mini_erp_app"))

    op.drop_index("ix_audit_logs_company_actor", table_name="audit_logs")
    op.drop_index("ix_audit_logs_company_entity", table_name="audit_logs")
    op.drop_index("ix_audit_logs_company_occurred_at", table_name="audit_logs")
    op.drop_table("audit_logs")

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
