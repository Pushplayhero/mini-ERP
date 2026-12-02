"""Alembic async migration environment.

The database URL is always taken from `app.core.settings.get_settings()`
(env var `DATABASE_URL` / `.env`), never hardcoded in `alembic.ini` — one
source of truth shared with the running application.
"""

import asyncio
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Ensure the project root (parent of this alembic/ directory) is importable
# regardless of the current working directory the `alembic` CLI is invoked
# from — the package is not necessarily `pip install -e`'d.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.db import Base  # noqa: E402
from app.core.settings import get_settings  # noqa: E402

# Import every module's models so their tables register on Base.metadata
# before autogenerate/upgrade run. Week 1: masterdata. Week 2: + ledger.
# Week 5: + inventory (sales models are not yet imported here — a pre-Week-5
# gap in autogenerate coverage only, harmless for plain `upgrade`/`downgrade`
# since those replay hand-written migration scripts rather than diffing
# `Base.metadata`; out of this week's scope to backfill).
from app.modules.inventory import models as inventory_models  # noqa: E402, F401
from app.modules.ledger import models as ledger_models  # noqa: E402, F401
from app.modules.masterdata import models as masterdata_models  # noqa: E402, F401
from app.platform.audit import models as audit_models  # noqa: E402, F401
from app.platform.customfields import models as customfields_models  # noqa: E402, F401
from app.platform.plugins import models as plugins_models  # noqa: E402, F401
from app.platform.workflow import models as workflow_models  # noqa: E402, F401
from app.plugins.tw_einvoice import models as tw_einvoice_models  # noqa: E402, F401
from app.plugins.tw_reports import models as tw_reports_models  # noqa: E402, F401
from app.plugins.tw_tax import models as tw_tax_models  # noqa: E402, F401

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Override the .ini's sqlalchemy.url with the application's single source of
# truth for the DB connection.
config.set_main_option("sqlalchemy.url", get_settings().database_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (emits SQL, no DB connection)."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async Engine and associate a connection with the context."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
