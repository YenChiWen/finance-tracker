from logging.config import fileConfig

from alembic import context

from app import models  # noqa: F401  載入模型讓 autogenerate 看得到
from app.db import Base, get_engine

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_online() -> None:
    connectable = config.attributes.get("connection") or get_engine()
    if hasattr(connectable, "connect"):
        with connectable.connect() as connection:
            _run(connection)
    else:
        _run(connectable)


def _run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,  # SQLite 改欄位需要 batch 模式
    )
    with context.begin_transaction():
        context.run_migrations()


run_migrations_online()
