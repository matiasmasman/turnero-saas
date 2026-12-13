"""
Migración he_special_schedules (Bloque HE): horario especial por fecha.

Uso (con la app PARADA, desde la carpeta del proyecto; lee el .env igual que la app):
    venv/bin/python -m scripts.migrate_he --dry-run   # hace todo, muestra qué haría y deshace (rollback)
    venv/bin/python -m scripts.migrate_he             # la aplica

Qué hace, todo en UNA transacción (si algo falla, no queda nada a medias):
1. Chequeo previo: la migración b4_cancelled_by tiene que estar aplicada.
2. Crea la tabla special_schedules (con sus FKs, CHECKs e índices) si no existe. Si ya existe (base nueva hecha
   con `manage_staff.py init`, que crea las tablas desde el modelo), no la toca.
   - Uno por (fecha, barbero) y uno por (fecha, toda la barbería): dos índices únicos PARCIALES, porque en
     PostgreSQL dos NULL no chocan en un UNIQUE común (employee_id NULL = toda la barbería).
3. No completa nada: la tabla arranca vacía.
4. Verifica que no cambió ningún turno (conteo, suma de precios, servicio/precio/duración/estado/barbero), que
   working_hours y schedule_exceptions tienen las mismas filas, que la tabla está con sus columnas y sus dos
   índices únicos parciales, y que está vacía.
5. Anota la migración en schema_migrations y deja SCHEMA_MIGRATION_APPLIED en security.log.

No borra ni renombra nada. Si ya estaba aplicada, no hace nada y lo dice.
"""
import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:          # también funciona como `python scripts/migrate_he.py`
    sys.path.insert(0, str(ROOT))

from sqlalchemy import insert, inspect, text  # noqa: E402
from sqlalchemy.engine import Connection, Engine  # noqa: E402

from app import models  # noqa: E402
from app.models import utc_now  # noqa: E402
from scripts.migrate_b4 import _applied, _snapshot  # noqa: E402
from scripts.migrate_e3 import MigrationError, _check_engine, _log, make_engine  # noqa: E402

MIGRATION_ID = "he_special_schedules"
REQUIRES = "b4_cancelled_by"
TABLE = models.SpecialSchedule.__table__
COLUMNS = {c.name for c in TABLE.columns}
# índice → (lo que tiene que decir su WHERE). "IS NOT NULL" contiene "IS NULL": por eso se mira cada uno aparte.
UNIQUE_PARTIAL = {"uq_special_schedules_employee": "employee_id IS NOT NULL",
                  "uq_special_schedules_global": "employee_id IS NULL"}
OTHER_TABLES = ["working_hours", "schedule_exceptions"]


def _counts(conn: Connection) -> dict:
    return {t: int(conn.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one()) for t in OTHER_TABLES}


def _index_sql(conn: Connection) -> dict:
    """nombre → definición (CREATE ... INDEX ... WHERE ...) de los índices de special_schedules."""
    if conn.dialect.name == "postgresql":
        rows = conn.execute(text("SELECT indexname, indexdef FROM pg_indexes "
                                 "WHERE schemaname = current_schema() AND tablename = 'special_schedules'"))
    else:
        rows = conn.execute(text("SELECT name, sql FROM sqlite_master "
                                 "WHERE type = 'index' AND tbl_name = 'special_schedules'"))
    return {name: " ".join(str(sql or "").replace("(", " ").replace(")", " ").split()) for name, sql in rows}


def _create_table(conn: Connection) -> bool:
    if inspect(conn).has_table(TABLE.name):
        return False
    models.Base.metadata.create_all(conn, tables=[TABLE])   # tabla + FKs + CHECKs + índices
    return True


def _verify(conn: Connection, before: dict, before_counts: dict) -> None:
    problems = []
    after = _snapshot(conn)
    for key in ("appointments", "price_sum", "cancelled", "groups"):
        if after[key] != before[key]:
            problems.append(f"{key} cambió: antes={before[key]} después={after[key]}")
    after_counts = _counts(conn)
    if after_counts != before_counts:
        problems.append(f"cambiaron otras tablas: antes={before_counts} después={after_counts}")
    insp = inspect(conn)
    if not insp.has_table(TABLE.name):
        problems.append("no existe la tabla special_schedules")
    else:
        missing = sorted(COLUMNS - {c["name"] for c in insp.get_columns(TABLE.name)})
        if missing:
            problems.append(f"faltan columnas: {missing}")
        indexes = _index_sql(conn)
        for name, where in UNIQUE_PARTIAL.items():
            sql = indexes.get(name, "")
            if "UNIQUE" not in sql.upper() or f"WHERE {where}" not in sql:
                problems.append(f"falta el índice único parcial {name} ({where})")
        rows = conn.execute(text("SELECT COUNT(*) FROM special_schedules")).scalar_one()
        if rows:
            problems.append(f"special_schedules ya tiene {rows} filas (¿se cargó a mano?)")
    if problems:
        raise MigrationError("Verificación falló: " + "; ".join(problems))


def migrate(engine: Engine, dry_run: bool = False, out=print) -> dict:
    """Aplica la migración (o la simula con dry_run). Devuelve un resumen solo con conteos."""
    _check_engine(engine)
    started = time.monotonic()
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            if not inspect(conn).has_table("schema_migrations") or not _applied(conn, REQUIRES):
                raise MigrationError(f"Falta la migración {REQUIRES}. Corré primero: "
                                     "venv/bin/python -m scripts.migrate_b4")
            if _applied(conn, MIGRATION_ID):
                trans.rollback()
                out(f"La migración {MIGRATION_ID} ya estaba aplicada. No se hizo nada.")
                return {"status": "already_applied"}

            before = _snapshot(conn)
            before_counts = _counts(conn)
            created = _create_table(conn)
            _verify(conn, before, before_counts)
            conn.execute(insert(models.SchemaMigration.__table__).values(id=MIGRATION_ID, applied_at=utc_now()))

            summary = {
                "status": "dry_run" if dry_run else "applied",
                "migration_id": MIGRATION_ID,
                "dialect": engine.dialect.name,
                "appointments": before["appointments"],
                "table_created": created,
            }
            if dry_run:
                trans.rollback()
            else:
                trans.commit()
        except Exception:
            trans.rollback()
            raise

    summary["duration_ms"] = round((time.monotonic() - started) * 1000)
    _print_summary(summary, out)
    if not dry_run:
        _log("info", "SCHEMA_MIGRATION_APPLIED", f"Migración de esquema {MIGRATION_ID} aplicada", {
            "migration_id": MIGRATION_ID, "dialect": summary["dialect"],
            "table_created": created, "duration_ms": summary["duration_ms"]})
    return summary


def _print_summary(s: dict, out):
    title = "SIMULACIÓN (--dry-run): se deshizo todo, la base quedó igual" if s["status"] == "dry_run" \
        else "MIGRACIÓN APLICADA"
    out(f"== {title} — {s['migration_id']} ({s['dialect']}, {s['duration_ms']} ms)")
    out(f"Turnos: {s['appointments']} (iguales antes y después)")
    out("Tabla special_schedules: " + ("creada (vacía)" if s["table_created"] else "ya estaba (vacía)"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=f"Migración {MIGRATION_ID} (Bloque HE)")
    parser.add_argument("--dry-run", action="store_true", help="hace todo, muestra qué haría y deshace")
    args = parser.parse_args(argv)

    from app.database import SQLALCHEMY_DATABASE_URL   # lee el .env igual que la app
    engine = make_engine(SQLALCHEMY_DATABASE_URL)
    print(f"Base: {engine.url.render_as_string(hide_password=True)}")
    try:
        migrate(engine, dry_run=args.dry_run)
    except MigrationError as e:
        print(f"ABORTADO, no se cambió nada: {e}")
        if not args.dry_run:
            _log("warning", "SCHEMA_MIGRATION_FAILED", f"Migración {MIGRATION_ID} abortada",
                 {"migration_id": MIGRATION_ID, "reason": str(e)[:300]})
        return 1
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
