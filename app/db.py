from sqlmodel import Session, SQLModel, create_engine

from .config import settings

_engine = None


def get_engine():
    global _engine
    if _engine is None:
        settings.ensure_dirs()
        _engine = create_engine(
            f"sqlite:///{settings.data_dir / 'app.db'}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        from . import models  # noqa: F401  (registers tables)

        SQLModel.metadata.create_all(_engine)
        _add_missing_columns(_engine)
        with _engine.connect() as c:
            c.exec_driver_sql("PRAGMA journal_mode=WAL")
    return _engine


def _add_missing_columns(engine) -> None:
    """Light migration: add columns that newer versions of the models define."""
    from sqlalchemy import inspect

    insp = inspect(engine)
    with engine.begin() as c:
        for table in SQLModel.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {col["name"] for col in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'
                default = getattr(col.default, "arg", None) if col.default is not None else None
                if isinstance(default, bool):
                    ddl += f" DEFAULT {int(default)}"
                elif isinstance(default, (int, float)):
                    ddl += f" DEFAULT {default}"
                elif isinstance(default, str):
                    ddl += " DEFAULT '" + default.replace("'", "''") + "'"
                c.exec_driver_sql(ddl)


def reset_engine() -> None:
    """Used by tests after changing settings.data_dir."""
    global _engine
    if _engine is not None:
        _engine.dispose()
    _engine = None


def get_session():
    with Session(get_engine()) as session:
        yield session
