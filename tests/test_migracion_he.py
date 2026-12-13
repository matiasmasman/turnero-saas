"""Pruebas de la migración he_special_schedules (Bloque HE). Datos 100 % de prueba.

- Base "como producción en v2.2.0" (todas las tablas menos special_schedules; e3a, e3e y b4 aplicadas), en SQLite
  en archivo y, con E3_TEST_PG_URL, en un schema propio de PostgreSQL.
- Plan B: el código de v2.2.0 (19a1e5c) exige "al menos" sus migraciones; con la fila de más y la tabla nueva,
  arranca igual.
"""
import os
import uuid
from datetime import time

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateTable

from app import models
from app.core import schema as schema_guard
from scripts import migrate_he as mig

SECRET_NAME, SECRET_PHONE = "Cliente Secreto", "2619999999"
BEFORE_HE = ["e3a_catalogo", "e3e_service_ids", "b4_cancelled_by"]       # REQUIRED_MIGRATIONS de v2.2.0 (19a1e5c)
TABLE = "special_schedules"


def quiet(*_args):
    pass


def _load_old(engine, applied=tuple(BEFORE_HE)):
    """Todas las tablas del modelo menos special_schedules, con un negocio, un barbero, su semanal, un bloqueo y
    cuatro turnos (dos cancelados)."""
    tables = [t for t in models.Base.metadata.sorted_tables if t.name != TABLE]
    models.Base.metadata.create_all(engine, tables=tables)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO businesses (id, slug, name, active) VALUES (1, 'prueba', 'Negocio', true)"))
        conn.execute(text(
            "INSERT INTO users (id, name, username, hashed_password, role, is_active, duration_corte, "
            "duration_barba, duration_corte_barba, price_corte, price_corte_promo2x, price_corte_vip, price_barba, "
            "price_corte_barba) VALUES (1, 'Dueño', 'dueno', 'x', 'OWNER', true, 30, 15, 45, 1, 1, 1, 1, 1)"))
        conn.execute(text("INSERT INTO working_hours (employee_id, day_of_week, is_working, shift1_start, shift1_end) "
                          "VALUES (1, 0, true, '10:00:00', '13:00:00')"))
        conn.execute(text("INSERT INTO schedule_exceptions (date, reason, employee_id) "
                          "VALUES ('2026-12-24', 'Bloqueo', NULL)"))
        for aid, st in [(1, "confirmed"), (2, "cancelled"), (3, "cancelled"), (4, "confirmed")]:
            conn.execute(text(
                "INSERT INTO appointments (id, client_name, client_phone, service, date, time, duration, price, "
                "status, employee_id) VALUES (:id, :cn, :cp, 'Corte', '2026-11-20', '15:00:00', 30, 1000, :st, 1)"),
                {"id": aid, "cn": SECRET_NAME, "cp": SECRET_PHONE, "st": st})
        for migration_id in applied:
            conn.execute(text("INSERT INTO schema_migrations (id, applied_at) VALUES (:i, CURRENT_TIMESTAMP)"),
                         {"i": migration_id})


@pytest.fixture(params=["sqlite", "postgres"])
def old_db(request, tmp_path):
    admin = None
    if request.param == "postgres":
        url = os.getenv("E3_TEST_PG_URL")
        if not url:
            pytest.skip("sin E3_TEST_PG_URL: se saltean las pruebas en PostgreSQL")
        name = f"t_{uuid.uuid4().hex[:10]}"
        admin = create_engine(url)
        with admin.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {name}"))
        sep = "&" if "?" in url else "?"
        engine = mig.make_engine(f"{url}{sep}options=-csearch_path%3D{name}")
    else:
        engine = mig.make_engine(f"sqlite:///{tmp_path / 'he.db'}")
    _load_old(engine)
    yield engine
    engine.dispose()
    if admin is not None:
        with admin.begin() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '10s'"))
            conn.execute(text(f"DROP SCHEMA {name} CASCADE"))
        admin.dispose()


def has_table(engine):
    return inspect(engine).has_table(TABLE)


def everything(engine):
    with engine.connect() as conn:
        return (conn.execute(text("SELECT id, client_name, client_phone, service, date, time, duration, price, "
                                  "status, employee_id, service_id, cancelled_by_id FROM appointments "
                                  "ORDER BY id")).all(),
                conn.execute(text("SELECT employee_id, day_of_week, is_working FROM working_hours")).all(),
                conn.execute(text("SELECT date, reason, employee_id FROM schedule_exceptions")).all())


def scalar(engine, sql):
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar_one()


def insert_special(engine, employee_id, date="2026-12-24"):
    db = sessionmaker(bind=engine)()
    try:
        db.add(models.SpecialSchedule(business_id=1, date=date, employee_id=employee_id, shift1_start=time(8, 0),
                                      shift1_end=time(18, 0), created_by_id=1))
        db.commit()
    finally:
        db.close()


# =====================================================================
def test_crea_la_tabla_y_no_toca_nada_mas(old_db, events):
    before = everything(old_db)
    assert not has_table(old_db)
    result = mig.migrate(old_db, out=quiet)
    assert result["status"] == "applied" and result["table_created"] is True and result["appointments"] == 4
    assert everything(old_db) == before

    insp = inspect(old_db)
    cols = {c["name"]: c for c in insp.get_columns(TABLE)}
    assert set(cols) == {"id", "business_id", "date", "employee_id", "shift1_start", "shift1_end", "shift2_start",
                         "shift2_end", "created_by_id", "created_at", "updated_at"}
    assert cols["employee_id"]["nullable"] and cols["shift2_start"]["nullable"]
    assert not cols["shift1_start"]["nullable"] and not cols["business_id"]["nullable"]
    if old_db.dialect.name == "postgresql":
        assert cols["created_at"]["type"].timezone is True
    fks = {fk["name"]: (fk["constrained_columns"], fk["referred_table"]) for fk in insp.get_foreign_keys(TABLE)}
    if old_db.dialect.name == "postgresql":                         # SQLite no siempre devuelve el nombre
        assert fks == {"fk_special_schedules_business_id": (["business_id"], "businesses"),
                       "fk_special_schedules_employee_id": (["employee_id"], "users"),
                       "fk_special_schedules_created_by_id": (["created_by_id"], "users")}
    else:
        assert sorted(fks.values()) == [(["business_id"], "businesses"), (["created_by_id"], "users"),
                                        (["employee_id"], "users")]
    with old_db.connect() as conn:
        indexes = mig._index_sql(conn)
    assert "WHERE employee_id IS NOT NULL" in indexes["uq_special_schedules_employee"]
    assert "WHERE employee_id IS NULL" in indexes["uq_special_schedules_global"]

    assert scalar(old_db, f"SELECT COUNT(*) FROM {TABLE}") == 0
    assert scalar(old_db, "SELECT COUNT(*) FROM schema_migrations WHERE id = 'he_special_schedules'") == 1
    assert schema_guard.missing_migrations(old_db) == []
    schema_guard.ensure_schema_ready(old_db)
    [event] = [e for e in events if e["event_type"] == "SCHEMA_MIGRATION_APPLIED"]
    assert event["metadata"]["migration_id"] == "he_special_schedules" and event["metadata"]["table_created"] is True
    assert SECRET_NAME not in str(event) and SECRET_PHONE not in str(event)


def test_en_la_base_migrada_uno_por_fecha_tambien_con_null(old_db):
    mig.migrate(old_db, out=quiet)
    insert_special(old_db, None)
    insert_special(old_db, 1)
    for employee_id in (None, 1):
        with pytest.raises(IntegrityError):
            insert_special(old_db, employee_id)
    insert_special(old_db, None, date="2026-12-31")                 # otra fecha, sí
    assert scalar(old_db, f"SELECT COUNT(*) FROM {TABLE}") == 3


def test_migracion_idempotente(old_db, capsys):
    assert mig.migrate(old_db, out=quiet)["status"] == "applied"
    assert mig.migrate(old_db)["status"] == "already_applied"
    assert "ya estaba aplicada" in capsys.readouterr().out
    assert scalar(old_db, "SELECT COUNT(*) FROM schema_migrations WHERE id = 'he_special_schedules'") == 1


def test_dry_run_no_cambia_nada(old_db, capsys):
    before = everything(old_db)
    result = mig.migrate(old_db, dry_run=True)
    assert result["status"] == "dry_run" and result["table_created"] is True
    assert "SIMULACIÓN" in capsys.readouterr().out
    assert not has_table(old_db)                                    # el CREATE se deshizo
    assert everything(old_db) == before
    assert scalar(old_db, "SELECT COUNT(*) FROM schema_migrations WHERE id = 'he_special_schedules'") == 0


def test_exige_b4(old_db):
    with old_db.begin() as conn:
        conn.execute(text("DELETE FROM schema_migrations WHERE id = 'b4_cancelled_by'"))
    with pytest.raises(mig.MigrationError, match="Falta la migración b4_cancelled_by"):
        mig.migrate(old_db, out=quiet)
    assert not has_table(old_db)


def test_si_la_verificacion_falla_se_deshace_todo(old_db, monkeypatch):
    def broken(conn, before, before_counts):
        assert inspect(conn).has_table(TABLE)                       # la tabla llegó a crearse...
        raise mig.MigrationError("Verificación falló: de prueba")
    monkeypatch.setattr(mig, "_verify", broken)
    with pytest.raises(mig.MigrationError, match="de prueba"):
        mig.migrate(old_db, out=quiet)
    assert not has_table(old_db)                                    # ...y se deshizo
    assert scalar(old_db, "SELECT COUNT(*) FROM schema_migrations WHERE id = 'he_special_schedules'") == 0


def test_si_la_tabla_ya_tiene_filas_aborta(old_db):
    models.Base.metadata.create_all(old_db, tables=[models.SpecialSchedule.__table__])
    insert_special(old_db, None)
    with pytest.raises(mig.MigrationError, match="ya tiene 1 filas"):
        mig.migrate(old_db, out=quiet)
    assert scalar(old_db, "SELECT COUNT(*) FROM schema_migrations WHERE id = 'he_special_schedules'") == 0


def test_si_falta_un_indice_unico_parcial_aborta(old_db):
    """Una tabla hecha a mano sin los índices: un UNIQUE común no alcanzaría (dos NULL no chocan en PG)."""
    with old_db.begin() as conn:
        conn.execute(CreateTable(models.SpecialSchedule.__table__))   # sin índices
    with pytest.raises(mig.MigrationError, match="falta el índice único parcial uq_special_schedules_employee"):
        mig.migrate(old_db, out=quiet)


def test_la_app_no_arranca_sin_he(old_db):
    with pytest.raises(RuntimeError, match="no tiene aplicada la migración he_special_schedules"):
        schema_guard.ensure_schema_ready(old_db)
    with pytest.raises(RuntimeError, match="scripts.migrate_he --dry-run"):
        schema_guard.ensure_schema_ready(old_db)
    mig.migrate(old_db, out=quiet)
    schema_guard.ensure_schema_ready(old_db)


def test_plan_b_v220_arranca_con_la_base_migrada(old_db, monkeypatch):
    """v2.2.0 (19a1e5c) tenía la misma missing_migrations con REQUIRED_MIGRATIONS = BEFORE_HE: exige AL MENOS esas.
    La fila de más (he_special_schedules) y la tabla nueva no le molestan."""
    mig.migrate(old_db, out=quiet)
    insert_special(old_db, None)
    monkeypatch.setattr(schema_guard, "REQUIRED_MIGRATIONS", list(BEFORE_HE))
    assert schema_guard.missing_migrations(old_db) == []
    schema_guard.ensure_schema_ready(old_db)


def test_base_nueva_hecha_con_el_modelo_no_crea_la_tabla(tmp_path):
    """manage_staff init (create_all) ya crea la tabla: la migración solo verifica y se anota."""
    engine = mig.make_engine(f"sqlite:///{tmp_path / 'nueva.db'}")
    models.Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for migration_id in BEFORE_HE:
            conn.execute(text("INSERT INTO schema_migrations (id, applied_at) VALUES (:i, CURRENT_TIMESTAMP)"),
                         {"i": migration_id})
    assert schema_guard.missing_migrations(engine) == ["he_special_schedules"]
    result = mig.migrate(engine, out=quiet)
    assert result["status"] == "applied" and result["table_created"] is False
    schema_guard.ensure_schema_ready(engine)
    engine.dispose()


def test_cli_dry_run_y_aplicar(old_db, monkeypatch, capsys):
    import app.database
    monkeypatch.setattr(app.database, "SQLALCHEMY_DATABASE_URL", old_db.url.render_as_string(hide_password=False))
    assert mig.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Base: ") and "SIMULACIÓN" in out
    assert mig.main([]) == 0
    assert "MIGRACIÓN APLICADA" in capsys.readouterr().out
    assert mig.main([]) == 0
    assert "ya estaba aplicada" in capsys.readouterr().out


def test_cli_muestra_la_base_sin_la_contrasena(monkeypatch, capsys):
    import app.database
    monkeypatch.setattr(app.database, "SQLALCHEMY_DATABASE_URL",
                        "postgresql://usuario:clave-secreta@/base?host=/nonexistent")
    monkeypatch.setattr(mig, "migrate", lambda engine, dry_run=False: {"status": "dry_run"})
    assert mig.main(["--dry-run"]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first.startswith("Base: postgresql+psycopg2://usuario:***@/base")
    assert "clave-secreta" not in first


def test_cli_aborta_con_mensaje(old_db, monkeypatch, capsys, events):
    import app.database
    with old_db.begin() as conn:
        conn.execute(text("DELETE FROM schema_migrations WHERE id = 'b4_cancelled_by'"))
    monkeypatch.setattr(app.database, "SQLALCHEMY_DATABASE_URL", old_db.url.render_as_string(hide_password=False))
    assert mig.main([]) == 1
    assert "ABORTADO, no se cambió nada: Falta la migración b4_cancelled_by" in capsys.readouterr().out
    [event] = [e for e in events if e["event_type"] == "SCHEMA_MIGRATION_FAILED"]
    assert event["metadata"]["migration_id"] == "he_special_schedules"
