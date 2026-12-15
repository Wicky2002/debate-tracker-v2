import argparse

from sqlalchemy import inspect
from sqlmodel import Session, SQLModel

from app.core.config import settings
from app.db.seed import seed as seed_data
from app.db.session import engine
from app.services.finance import ensure_default_categories


def create() -> None:
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        added = ensure_default_categories(session)
    print(f"Tables created. {added} default finance categories added.")


def indexes() -> None:
    """Adds any model index missing from the existing tables (`create_all` never does).
    Create-if-not-exists, so it is safe to re-run; it never drops or alters anything."""
    existing = set(inspect(engine).get_table_names())
    created = 0
    for table in SQLModel.metadata.sorted_tables:
        if table.name not in existing:
            continue
        have = {ix["name"] for ix in inspect(engine).get_indexes(table.name)}
        for index in table.indexes:
            if index.name in have:
                continue
            index.create(bind=engine, checkfirst=True)
            created += 1
    print(f"{created} index(es) created.")


# The BP release changes one existing table, which `create_all` can't do: `tournament` gets a
# `format` column, and its slug becomes unique per Tabbycat site instead of globally. Labels are
# the enum member *names* (how SQLModel stores enums). One transaction, safe to re-run.
BP_FORMAT_SQL = [
    """
    DO $$ BEGIN
        CREATE TYPE debateformat AS ENUM ('TWO_TEAM', 'BP');
    EXCEPTION WHEN duplicate_object THEN NULL;
    END $$
    """,
    "ALTER TABLE tournament ADD COLUMN IF NOT EXISTS format debateformat NOT NULL DEFAULT 'TWO_TEAM'",
    "DROP INDEX IF EXISTS ix_tournament_slug",
    "CREATE INDEX IF NOT EXISTS ix_tournament_slug ON tournament (slug)",
    """
    DO $$ BEGIN
        ALTER TABLE tournament ADD CONSTRAINT uq_tournament_source UNIQUE NULLS NOT DISTINCT (base_url, slug);
    EXCEPTION WHEN duplicate_object OR duplicate_table THEN NULL;
    END $$
    """,
    # The BP league: league tournaments and adjustments say which league they belong to.
    "ALTER TABLE leaguetournament ADD COLUMN IF NOT EXISTS format debateformat NOT NULL DEFAULT 'TWO_TEAM'",
    "ALTER TABLE leagueadjustment ADD COLUMN IF NOT EXISTS format debateformat NOT NULL DEFAULT 'TWO_TEAM'",
]


def bp_format() -> None:
    """Brings an existing database up to the BP release: the `tournament` changes above, then
    `create_all` for the new BP tables. Run it before deploying the code that needs them."""
    if engine.dialect.name != "postgresql":
        raise SystemExit("bp-format is for an existing Postgres database; SQLite is created fresh by `create`.")
    with engine.begin() as conn:
        conn.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
        for statement in BP_FORMAT_SQL:
            conn.exec_driver_sql(statement)
    SQLModel.metadata.create_all(engine)
    print("tournament.format, league formats and per-site slug uniqueness in place; BP tables created.")


def drop() -> None:
    if engine.dialect.name == "postgresql":
        # `drop_all` only knows tables whose models are loaded, so a leftover table with an FK
        # into one of ours (or a native enum type) makes it fail or linger. Wipe the schema.
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA public CASCADE")
            conn.exec_driver_sql("CREATE SCHEMA public")
        print("Schema dropped and recreated.")
        return
    SQLModel.metadata.drop_all(engine)
    print("Tables dropped.")


def truncate() -> None:
    table_names = [t.name for t in SQLModel.metadata.sorted_tables]
    if not table_names:
        print("No tables to truncate.")
        return
    with engine.begin() as conn:
        if settings.database_url.startswith("sqlite"):
            for name in table_names:
                conn.exec_driver_sql(f'DELETE FROM "{name}"')
        else:
            quoted = ", ".join(f'"{name}"' for name in table_names)
            conn.exec_driver_sql(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE")
    print("Tables truncated.")


def seed() -> None:
    with Session(engine) as session:
        seed_data(session)
    print("Sample data seeded.")


def reset() -> None:
    drop()
    create()
    seed()


COMMANDS = {
    "create": create,
    "indexes": indexes,
    "bp-format": bp_format,
    "drop": drop,
    "truncate": truncate,
    "seed": seed,
    "reset": reset,
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Database maintenance commands.")
    parser.add_argument("command", choices=sorted(COMMANDS))
    args = parser.parse_args()
    COMMANDS[args.command]()


if __name__ == "__main__":
    main()
