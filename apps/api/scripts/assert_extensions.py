"""Verify the extension set for the applied VentureOS migration."""
import os

from sqlalchemy import create_engine

BASE_EXTENSIONS = {"btree_gist", "citext", "pgcrypto", "pg_trgm"}


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as conn:
        heads = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()
        extensions = set(conn.exec_driver_sql(
            "SELECT extname FROM pg_extension WHERE extname <> 'plpgsql'"
        ).scalars())

    if len(heads) != 1:
        raise SystemExit(f"Expected one migration head, found {heads}")
    expected = BASE_EXTENSIONS if heads[0] in {"0001", "0001_outbox", "0001_observability", "0001_retention"} else BASE_EXTENSIONS | {"vector"}
    if extensions != expected:
        raise SystemExit(f"Expected {sorted(expected)}, found {sorted(extensions)}")


if __name__ == "__main__":
    main()
