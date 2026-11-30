from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    """Naive UTC — однаково поводиться в SQLite і PostgreSQL."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        kwargs: dict = {"connect_args": {"check_same_thread": False}}
        if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
            kwargs["poolclass"] = StaticPool
        return create_engine(url, **kwargs)
    return create_engine(url, pool_pre_ping=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    from . import models  # noqa: F401  (реєстрація моделей)

    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    ensure_default_warehouse(engine)


DEFAULT_WAREHOUSE_NAME = "Основний склад"


def ensure_default_warehouse(engine: Engine) -> None:
    """Є хоча б один склад і один «основний»; товари й накладні без складу (старі дані) переходять на основний."""
    from .models import Invoice, Product, Warehouse

    with Session(engine) as s:
        default = s.query(Warehouse).filter(Warehouse.is_default.is_(True), Warehouse.active.is_(True)).first()
        if default is None:
            default = s.query(Warehouse).filter(Warehouse.active.is_(True)).order_by(Warehouse.id).first()
            if default is None:
                default = Warehouse(name=DEFAULT_WAREHOUSE_NAME)
                s.add(default)
            default.is_default = True
            s.flush()
        for model in (Product, Invoice):
            s.query(model).filter(model.warehouse_id.is_(None)).update({"warehouse_id": default.id}, synchronize_session=False)
        s.commit()


def add_missing_columns(engine: Engine) -> list[str]:
    """Легка «міграція»: додає в існуючі таблиці нові необов'язкові колонки, щоб оновлення не вимагало видаляти базу.

    Лише додавання nullable-колонок. Складніші зміни схеми — через Alembic (у планах).
    """
    added: list[str] = []
    insp = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        existing = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing or not col.nullable:
                continue
            ddl = f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(dialect=engine.dialect)}'
            with engine.begin() as conn:
                conn.execute(text(ddl))
            added.append(f"{table.name}.{col.name}")
    return added
