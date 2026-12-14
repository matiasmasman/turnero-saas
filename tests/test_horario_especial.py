"""Pruebas del Bloque HE: horario especial por fecha (API y lógica). Datos 100 % de prueba.

- Fixture `api` (conftest.py): SQLite en memoria y, con E3_TEST_PG_URL, también PostgreSQL.
- Negocio de `shop` (test_reserva_3e.py): todos trabajan todos los días 10:00-13:00 y 17:00-20:00; "ahora" es el
  miércoles 05/06/2030 09:00. Ana hace Corte 30 min; Beto, Corte 60 min; el dueño, Barba 20 min.
- Prioridad: el del barbero > el de toda la barbería > el semanal. Los bloqueos se aplican encima.
- Las pruebas de dos pedidos a la vez corren solo en PostgreSQL (SQLite no bloquea filas).
"""
import threading
import time as time_mod
from datetime import time

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import Appointment, ScheduleException, SpecialSchedule, User, WorkingHours
from test_bloque3 import log, of  # noqa: F401  (log es un fixture)
from test_reserva_3e import (ANA, ANA_CORTE, BARBA, BETO, BETO_CORTE, CLIENT, CORTE, DAY, DUENO, add_appt, book,  # noqa: F401
                             grid, shop, slots)

SUNDAY = "2030-06-09"
TODAY = "2030-06-05"
URL = "/admin/special-schedules"
OUTSIDE = "Ese horario está fuera de la jornada del barbero."


# ---------- Ayudas ----------
def headers(user_id, role):
    from app.core.security import create_access_token
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user_id), 'role': role})}"}


@pytest.fixture
def h(shop):
    return {"dueno": headers(DUENO, "owner"), "ana": headers(ANA, "employee"), "beto": headers(BETO, "employee")}


def save(api, who, date=DAY, s1=("08:00", "12:00"), s2=None, is_global=False, **extra):
    body = {"date": date, "shift1_start": s1[0], "shift1_end": s1[1], "is_global": is_global, **extra}
    if s2 is not None:
        body["shift2_start"], body["shift2_end"] = s2
    return api.client.put(URL, json=body, headers=who)


def saved(api, who, **kwargs):
    resp = save(api, who, **kwargs)
    assert resp.status_code == 200, resp.text
    return resp.json()


def rows(api):
    """Las filas de special_schedules como (fecha, barbero, t1 desde, t1 hasta, t2 desde, t2 hasta)."""
    def hhmm(t):
        return t.strftime("%H:%M") if t else None
    db = api.Session()
    try:
        found = [(r.date, r.employee_id, hhmm(r.shift1_start), hhmm(r.shift1_end), hhmm(r.shift2_start),
                  hhmm(r.shift2_end)) for r in db.query(SpecialSchedule)]
    finally:
        db.close()
    return sorted(found, key=lambda row: (row[0], row[1] or 0))


def free(api, employee_id=None, day=DAY, service_id=CORTE):
    resp = slots(api, service_id=service_id, employee_id=employee_id, day=day)
    assert resp.status_code == 200, resp.text
    return resp.json()


def not_working(api, employee_id, day_of_week):
    db = api.Session()
    db.query(WorkingHours).filter(WorkingHours.employee_id == employee_id,
                                  WorkingHours.day_of_week == day_of_week).update({"is_working": False})
    db.commit()
    db.close()


def add_exception(api, employee_id, start=None, end=None, day=DAY):
    db = api.Session()
    db.add(ScheduleException(date=day, start_time=start, end_time=end, reason="Bloqueo", employee_id=employee_id))
    db.commit()
    db.close()


# =====================================================================
# Prioridades: el del barbero > el de toda la barbería > el semanal
# =====================================================================
def test_sin_especial_queda_el_semanal(api, h):
    assert free(api, ANA) == ANA_CORTE


def test_prioridades(api, h):
    saved(api, h["dueno"], s1=("08:00", "10:00"), is_global=True)          # toda la barbería
    assert free(api, ANA) == grid(("08:00", "09:30", 30))                  # reemplaza el semanal de Ana
    assert free(api, BETO) == grid(("08:00", "09:00", 60))
    saved(api, h["ana"], s1=("14:00", "16:00"))                            # el de Ana le gana al global
    assert free(api, ANA) == grid(("14:00", "15:30", 30))
    assert free(api, BETO) == grid(("08:00", "09:00", 60))                 # Beto sigue con el global
    assert free(api) == sorted(set(grid(("14:00", "15:30", 30)) + grid(("08:00", "09:00", 60))))
    assert free(api, ANA, day="2030-06-08") == ANA_CORTE                   # otra fecha: el semanal


def test_el_especial_del_barbero_sin_global(api, h):
    saved(api, h["beto"], s1=("08:00", "11:00"), s2=("15:00", "17:00"))
    assert free(api, BETO) == grid(("08:00", "10:00", 60), ("15:00", "16:00", 60))
    assert free(api, ANA) == ANA_CORTE                                     # a Ana no le cambia nada


def test_toda_la_barberia_vale_aunque_ese_dia_no_trabajen(api, h):
    for emp in (ANA, BETO):
        not_working(api, emp, 6)                                           # domingo franco
    assert free(api, ANA, day=SUNDAY) == [] and free(api, day=SUNDAY) == []
    assert book(api, date=SUNDAY, time="10:00").status_code == 400
    saved(api, h["dueno"], date=SUNDAY, s1=("09:00", "11:00"), is_global=True)
    assert free(api, ANA, day=SUNDAY) == grid(("09:00", "10:30", 30))
    assert free(api, day=SUNDAY) == grid(("09:00", "10:30", 30))           # "Cualquiera" (Ana y Beto)
    assert free(api, BETO, day=SUNDAY) == ["09:00", "10:00"]
    resp = book(api, date=SUNDAY, time="09:00", employee_id=None)
    assert resp.status_code == 201, resp.text


def test_los_bloqueos_se_aplican_encima(api, h):
    saved(api, h["ana"], s1=("08:00", "12:00"))
    add_exception(api, ANA, "09:00", "10:00")                              # bloqueo parcial de Ana
    assert free(api, ANA) == ["08:00", "08:30", "10:00", "10:30", "11:00", "11:30"]
    assert book(api, time="09:00").status_code == 400
    add_exception(api, None)                                               # bloqueo de día completo de todos
    assert free(api, ANA) == [] and free(api) == []
    assert book(api, time="08:00").status_code == 400


def test_reserva_fuera_del_especial_rechazada(api, h):
    saved(api, h["ana"], s1=("08:00", "12:00"))
    resp = book(api, time="17:00")                                         # del semanal, ya no
    assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE
    resp = book(api, time="12:00")                                         # empieza al cierre (Bloque TC)
    assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE
    assert book(api, time="08:00").status_code == 201                      # antes de las 10, sí


def test_turnos_pegados_un_turno_puede_cruzar_la_union_con_la_tolerancia(api, h):
    """D3 con el Bloque TC: turnos pegados (08:00-10:00 y 10:00-12:00) siguen siendo dos turnos, pero un servicio
    de 60 min a las 09:30 ahora SÍ entra: empieza antes del cierre del turno 1 y termina 10:30, dentro de los
    30 min de tolerancia. El tramo de más (10:00-10:30) se respeta como cualquier otro: no se puede pisar."""
    saved(api, h["beto"], s1=("08:00", "10:00"), s2=("10:00", "12:00"))
    assert free(api, BETO) == ["08:00", "09:00", "10:00", "11:00"]         # la grilla no cambia
    assert book(api, employee_id=BETO, time="09:30").status_code == 201     # termina 10:30: dentro de la tolerancia
    assert free(api, BETO) == ["08:00", "10:30", "11:30"]                   # 11:30 termina 12:30 (tolerancia)
    assert book(api, employee_id=BETO, time="09:00").status_code == 409     # pisa el de las 09:30
    assert book(api, employee_id=BETO, time="10:00").status_code == 409     # pisa el tramo de más (10:00-10:30)
    assert book(api, employee_id=BETO, time="10:30").status_code == 201
    resp = book(api, employee_id=BETO, time="11:35")                         # terminaría 12:35: más de 30 min
    assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE


def test_de_otro_negocio_no_cuenta(api, h):
    from app.models import Business  # noqa: F401  (el negocio 2 lo crea `shop`)
    db = api.Session()
    db.add(SpecialSchedule(business_id=2, date=DAY, employee_id=None, shift1_start=time(6, 0),
                           shift1_end=time(7, 0), created_by_id=DUENO))
    db.commit()
    other_id = db.query(SpecialSchedule.id).scalar()
    db.close()
    assert free(api, ANA) == ANA_CORTE                                     # la reserva es del negocio 1
    assert api.client.get(URL, headers=h["dueno"]).json() == []
    assert api.client.delete(f"{URL}/{other_id}", headers=h["dueno"]).status_code == 404


# =====================================================================
# Guardar = reemplazar
# =====================================================================
def test_guardar_y_reemplazar(api, h):
    first = saved(api, h["ana"], s1=("08:00", "12:00"))
    assert first["replaced"] is False and first["affected_appointments"] == 0
    assert {k: first[k] for k in ("date", "shift1_start", "shift1_end", "shift2_start", "shift2_end",
                                  "employee_id", "employee_name", "is_global", "can_edit", "can_delete")} == {
        "date": DAY, "shift1_start": "08:00", "shift1_end": "12:00", "shift2_start": None, "shift2_end": None,
        "employee_id": ANA, "employee_name": "Ana", "is_global": False, "can_edit": True, "can_delete": True}
    second = saved(api, h["ana"], s1=("09:00", "11:00"), s2=("15:00", "18:00"))
    assert second["replaced"] is True and second["id"] == first["id"]
    third = saved(api, h["ana"], s1=("07:00", "08:00"))                    # sin turno 2: se borra el turno 2
    assert third["id"] == first["id"] and third["shift2_start"] is None
    assert rows(api) == [(DAY, ANA, "07:00", "08:00", None, None)]


def test_reemplazar_el_de_toda_la_barberia(api, h):
    first = saved(api, h["dueno"], is_global=True)
    mine = saved(api, h["dueno"])                                          # el propio del dueño es otro
    second = saved(api, h["dueno"], s1=("10:00", "11:00"), is_global=True)
    assert second["replaced"] is True and second["id"] == first["id"] and mine["id"] != first["id"]
    assert second["employee_name"] == "Toda la barbería" and second["employee_id"] is None
    assert rows(api) == [(DAY, None, "10:00", "11:00", None, None), (DAY, DUENO, "08:00", "12:00", None, None)]


def test_los_indices_unicos_con_null(api, h):
    """En PostgreSQL un UNIQUE común deja pasar dos NULL: los índices parciales no."""
    def insert(employee_id):
        db = api.Session()
        try:
            db.add(SpecialSchedule(business_id=1, date=DAY, employee_id=employee_id, shift1_start=time(8, 0),
                                   shift1_end=time(9, 0), created_by_id=DUENO))
            db.commit()
        finally:
            db.close()
    insert(None)
    insert(ANA)
    insert(BETO)
    for employee_id in (None, ANA):
        with pytest.raises(IntegrityError):
            insert(employee_id)
    assert len(rows(api)) == 3


@pytest.mark.parametrize("values", [
    dict(shift1_start=time(9, 0), shift1_end=time(9, 0)),                                     # desde = hasta
    dict(shift1_start=time(9, 0), shift1_end=time(10, 0), shift2_start=time(11, 0)),          # turno 2 a medias
    dict(shift1_start=time(9, 0), shift1_end=time(10, 0), shift2_start=time(9, 30), shift2_end=time(11, 0)),
    dict(shift1_start=time(9, 0), shift1_end=time(10, 0), shift2_start=time(12, 0), shift2_end=time(11, 0)),
])
def test_los_check_de_la_tabla(api, h, values):
    db = api.Session()
    try:
        db.add(SpecialSchedule(business_id=1, date=DAY, employee_id=ANA, created_by_id=ANA, **values))
        with pytest.raises(IntegrityError):
            db.commit()
    finally:
        db.rollback()
        db.close()


def test_si_el_guardado_choca_dos_veces_responde_409(api, h, monkeypatch):
    import app.routers.admin as admin

    def always_taken(db, employee_id):
        raise IntegrityError("INSERT", {}, Exception("duplicada"))
    monkeypatch.setattr(admin, "_lock_for", always_taken)
    resp = save(api, h["ana"])
    assert resp.status_code == 409 and resp.json()["detail"] == admin.SAVE_RACE
    assert rows(api) == []


# =====================================================================
# Permisos y listado
# =====================================================================
def test_solo_el_dueno_guarda_el_de_toda_la_barberia(api, h, log):
    resp = save(api, h["ana"], is_global=True)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Solo el dueño puede cargar o borrar el horario especial de toda la barbería."
    assert rows(api) == []
    [event] = of(log, "RBAC_VIOLATION_GLOBAL_SPECIAL_SCHEDULE")
    assert event["actor_id"] == ANA and event["metadata"] == {"action": "guardar", "date": DAY}
    assert event["level"] == "WARNING" and event["ip_address"]


def test_borrar_permisos_e_idor(api, h, log):
    global_id = saved(api, h["dueno"], is_global=True)["id"]
    ana_id = saved(api, h["ana"])["id"]
    beto_id = saved(api, h["beto"])["id"]

    resp = api.client.delete(f"{URL}/{global_id}", headers=h["ana"])      # el global: solo el dueño
    assert resp.status_code == 403
    [event] = of(log, "RBAC_VIOLATION_GLOBAL_SPECIAL_SCHEDULE")
    assert event["metadata"] == {"action": "borrar", "date": DAY}

    resp = api.client.delete(f"{URL}/{beto_id}", headers=h["ana"])        # el de otro barbero: IDOR
    assert resp.status_code == 403
    assert resp.json()["detail"] == "No tenés permisos para eliminar el horario especial de otro barbero."
    [event] = of(log, "IDOR_ATTEMPT_SPECIAL_SCHEDULE_DELETE")
    assert event["actor_id"] == ANA
    assert event["metadata"] == {"target_special_schedule_id": beto_id, "owner_id": BETO}
    assert len(rows(api)) == 3

    assert api.client.delete(f"{URL}/{ana_id}", headers=h["ana"]).status_code == 200     # el propio, sí
    assert api.client.delete(f"{URL}/{beto_id}", headers=h["dueno"]).status_code == 200  # el dueño, el de otro
    assert api.client.delete(f"{URL}/{global_id}", headers=h["dueno"]).status_code == 200
    assert rows(api) == []
    assert api.client.delete(f"{URL}/{global_id}", headers=h["dueno"]).status_code == 404
    assert api.client.delete(f"{URL}/999999", headers=h["dueno"]).status_code == 404


@pytest.mark.parametrize("bad_id", ["0", "-1", "abc", "2147483648"])
def test_ids_invalidos(api, h, bad_id):
    assert api.client.delete(f"{URL}/{bad_id}", headers=h["dueno"]).status_code == 422


def test_sin_sesion_401(api, h):
    assert api.client.get(URL).status_code == 401
    assert api.client.put(URL, json={}).status_code == 401
    assert api.client.delete(f"{URL}/1").status_code == 401


def test_listado_por_rol_y_desde_hoy(api, h):
    saved(api, h["dueno"], date=SUNDAY, s1=("09:00", "11:00"), is_global=True)
    saved(api, h["beto"], date=TODAY, s1=("08:00", "09:00"))
    saved(api, h["ana"], date=SUNDAY)
    saved(api, h["ana"], date=TODAY)
    saved(api, h["dueno"], date=TODAY, is_global=True)
    db = api.Session()                                                     # uno de ayer: no se lista
    db.add(SpecialSchedule(business_id=1, date="2030-06-04", employee_id=ANA, shift1_start=time(8, 0),
                           shift1_end=time(9, 0), created_by_id=ANA))
    db.commit()
    db.close()

    def listed(who):
        resp = api.client.get(URL, headers=who)
        assert resp.status_code == 200
        return [(s["date"], s["employee_name"], s["can_edit"], s["can_delete"]) for s in resp.json()]

    assert listed(h["ana"]) == [                                           # lo suyo + lo de toda la barbería
        (TODAY, "Toda la barbería", False, False), (TODAY, "Ana", True, True),
        (SUNDAY, "Toda la barbería", False, False), (SUNDAY, "Ana", True, True)]
    assert listed(h["dueno"]) == [                                         # todo; el de otro solo se borra
        (TODAY, "Toda la barbería", True, True), (TODAY, "Ana", False, True), (TODAY, "Beto", False, True),
        (SUNDAY, "Toda la barbería", True, True), (SUNDAY, "Ana", False, True)]
    assert listed(h["beto"]) == [(TODAY, "Toda la barbería", False, False), (TODAY, "Beto", True, True),
                                 (SUNDAY, "Toda la barbería", False, False)]


def test_el_nombre_del_barbero_va_tal_cual(api, h):
    """El nombre lo escribe una persona: la API lo devuelve como texto (el panel lo muestra con textContent)."""
    db = api.Session()
    db.query(User).filter(User.id == ANA).update({"name": "<img src=x onerror=alert(1)>"})
    db.commit()
    db.close()
    saved(api, h["ana"])
    assert api.client.get(URL, headers=h["dueno"]).json()[0]["employee_name"] == "<img src=x onerror=alert(1)>"


def test_working_days_trae_las_fechas_especiales(api, h):
    saved(api, h["dueno"], date=SUNDAY, is_global=True)
    saved(api, h["beto"], date="2030-06-10")
    saved(api, h["ana"], date="2030-06-11")
    ana = api.client.get("/admin/working-days", headers=h["ana"]).json()
    assert ana["my_special_dates"] == ana["team_special_dates"] == [SUNDAY, "2030-06-11"]
    dueno = api.client.get("/admin/working-days", headers=h["dueno"]).json()
    assert dueno["my_special_dates"] == [SUNDAY]
    assert dueno["team_special_dates"] == [SUNDAY, "2030-06-10", "2030-06-11"]
    assert dueno["my_working_days"] == list(range(7))                     # lo de antes, igual


# =====================================================================
# Validaciones
# =====================================================================
@pytest.mark.parametrize("changes, message", [
    ({"date": "2030-02-30"}, "ese día no existe"),
    ({"date": "2030-6-7"}, "AAAA-MM-DD"),
    ({"date": "07/06/2030"}, "AAAA-MM-DD"),
    ({"date": "2030-06-04"}, "La fecha ya pasó."),
    ({"date": "2031-06-06"}, "hasta 365 días"),
    ({"shift1_start": "8:00"}, "HH:MM"),
    ({"shift1_start": "08:00:00"}, "HH:MM"),
    ({"shift1_end": "24:00"}, "HH:MM"),
    ({"shift1_start": "08:07"}, "múltiplos de 5"),
    ({"shift1_start": "12:00", "shift1_end": "12:00"}, "Turno 1"),
    ({"shift1_start": "13:00", "shift1_end": "12:00"}, "Turno 1"),
    ({"shift2_start": "15:00"}, "Turno 2: completá"),
    ({"shift2_end": "15:00"}, "Turno 2: completá"),
    ({"shift2_start": "11:00", "shift2_end": "14:00"}, "después"),       # se solapa con el turno 1 (08-12)
    ({"shift2_start": "07:00", "shift2_end": "07:30"}, "después"),       # antes del turno 1
    ({"shift2_start": "15:00", "shift2_end": "14:00"}, "Turno 2: 'Desde'"),
    ({"shift2_start": "15:00", "shift2_end": "15:03"}, "múltiplos de 5"),
])
def test_validaciones(api, h, changes, message):
    body = {"date": DAY, "shift1_start": "08:00", "shift1_end": "12:00", "is_global": False, **changes}
    resp = api.client.put(URL, json=body, headers=h["ana"])
    assert resp.status_code == 422, resp.text
    assert message in str(resp.json()["detail"])
    assert rows(api) == []


@pytest.mark.parametrize("extra", [{"employee_id": BETO}, {"business_id": 2}, {"id": 1}])
def test_no_se_aceptan_campos_de_mas(api, h, extra):
    assert save(api, h["ana"], **extra).status_code == 422
    assert rows(api) == []


@pytest.mark.parametrize("body", [
    {"date": DAY, "shift1_start": "08:00", "is_global": False},              # falta el hasta
    {"date": DAY, "shift1_start": 800, "shift1_end": "12:00"},               # no es texto
    {"shift1_start": "08:00", "shift1_end": "12:00"},                        # falta la fecha
])
def test_faltan_datos(api, h, body):
    assert api.client.put(URL, json=body, headers=h["ana"]).status_code == 422


def test_bordes_que_valen(api, h):
    assert save(api, h["ana"], date=TODAY).status_code == 200                       # hoy
    assert save(api, h["ana"], date="2031-06-05").status_code == 200                # justo 365 días
    resp = save(api, h["ana"], date="2030-06-12", s1=("08:00", "12:00"), s2=("12:00", "14:00"))   # pegados (D3)
    assert resp.status_code == 200 and resp.json()["shift2_start"] == "12:00"
    resp = save(api, h["ana"], date="2030-06-13", s2=("", ""))                      # turno 2 vacío
    assert resp.status_code == 200 and resp.json()["shift2_start"] is None
    resp = save(api, h["ana"], date="2030-06-14", s1=("00:00", "23:55"))
    assert resp.status_code == 200


# =====================================================================
# Turnos afectados (no se cancela nada)
# =====================================================================
def test_afectados_al_guardar_y_al_borrar(api, h):
    add_appt(api, ANA, "10:00:00")
    add_appt(api, ANA, "17:00:00")
    add_appt(api, ANA, "18:00:00", status="cancelled")                       # los cancelados no cuentan
    add_appt(api, BETO, "17:00:00", duration=60)

    ana = saved(api, h["ana"], s1=("08:00", "12:00"))
    assert ana["affected_appointments"] == 1                                 # el de las 17 de Ana
    replaced = saved(api, h["ana"], s1=("08:00", "10:00"))                   # 10:00 empieza al cierre: no entra
    assert replaced["affected_appointments"] == 2

    glob = saved(api, h["dueno"], s1=("09:00", "12:00"), is_global=True)
    assert glob["affected_appointments"] == 1                                # el de Beto; Ana tiene el suyo

    resp = api.client.delete(f"{URL}/{replaced['id']}", headers=h["ana"])    # Ana vuelve al global 09-12
    assert resp.status_code == 200
    assert resp.json() == {"message": "Horario especial eliminado.", "affected_appointments": 1}

    resp = api.client.delete(f"{URL}/{glob['id']}", headers=h["dueno"])      # vuelve el semanal: entran todos
    assert resp.json()["affected_appointments"] == 0

    db = api.Session()
    assert sorted(a.status for a in db.query(Appointment)) == ["cancelled", "confirmed", "confirmed", "confirmed"]
    db.close()


def test_afectados_el_propio_cuando_hay_global(api, h):
    add_appt(api, ANA, "17:00:00")
    saved(api, h["dueno"], s1=("16:00", "20:00"), is_global=True)
    assert saved(api, h["ana"], s1=("08:00", "12:00"))["affected_appointments"] == 1
    db = api.Session()
    ana_special = db.query(SpecialSchedule.id).filter(SpecialSchedule.employee_id == ANA).scalar()
    db.close()
    assert api.client.delete(f"{URL}/{ana_special}", headers=h["dueno"]).json()["affected_appointments"] == 0


# =====================================================================
# Eventos (security.log): sin datos de clientes
# =====================================================================
def test_eventos_al_guardar_y_al_borrar(api, h, log):
    add_appt(api, ANA, "17:00:00")
    first = saved(api, h["ana"], s1=("08:00", "12:00"))
    saved(api, h["ana"], s1=("08:00", "12:00"), s2=("13:00", "15:00"))
    glob = saved(api, h["dueno"], date=SUNDAY, s1=("09:00", "11:00"), is_global=True)
    api.client.delete(f"{URL}/{first['id']}", headers=h["dueno"])

    events = of(log, "SPECIAL_SCHEDULE_SAVED")
    assert [e["metadata"] for e in events] == [
        {"special_schedule_id": first["id"], "date": DAY, "shift1": "08:00-12:00", "shift2": None,
         "is_global": False, "employee_id": ANA, "replaced": False, "affected_appointments": 1},
        {"special_schedule_id": first["id"], "date": DAY, "shift1": "08:00-12:00", "shift2": "13:00-15:00",
         "is_global": False, "employee_id": ANA, "replaced": True, "affected_appointments": 1},
        {"special_schedule_id": glob["id"], "date": SUNDAY, "shift1": "09:00-11:00", "shift2": None,
         "is_global": True, "employee_id": None, "replaced": False, "affected_appointments": 0},
    ]
    assert [e["actor_id"] for e in events] == [ANA, ANA, DUENO]
    assert all(e["level"] == "INFO" and e["ip_address"] and e["request_id"] for e in events)
    [deleted] = of(log, "SPECIAL_SCHEDULE_DELETED")
    assert deleted["actor_id"] == DUENO and deleted["metadata"] == {
        "special_schedule_id": first["id"], "date": DAY, "is_global": False, "employee_id": ANA,
        "affected_appointments": 0}
    text = repr(log)
    assert CLIENT["client_name"] not in text and "Otro Cliente" not in text and "261000000" not in text


# =====================================================================
# Dos pedidos a la vez (PostgreSQL)
# =====================================================================
def _at_the_same_time(api, calls, delays=None):
    start = threading.Barrier(len(calls))
    results = [None] * len(calls)

    def run(i, call):
        start.wait()
        if delays:
            time_mod.sleep(delays[i])
        results[i] = call()
    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "un pedido quedó trabado"
    return results


def _pg_only(api):
    if api.dialect != "postgresql":
        pytest.skip("el bloqueo de filas es de PostgreSQL; en SQLite (solo desarrollo) no hay")


@pytest.mark.parametrize("is_global", [False, True])
def test_dos_guardados_a_la_vez_de_la_misma_fecha_dejan_una_fila(api, h, monkeypatch, is_global):
    """El primero bloquea al barbero (o a todos) y tarda; el segundo espera, ve la fila y la reemplaza."""
    _pg_only(api)
    import app.routers.admin as admin
    original = admin._lock_for

    def slow(db, employee_id):
        original(db, employee_id)
        time_mod.sleep(0.5)
    monkeypatch.setattr(admin, "_lock_for", slow)
    who = h["dueno"] if is_global else h["ana"]
    results = _at_the_same_time(api, [lambda: save(api, who, s1=("08:00", "09:00"), is_global=is_global),
                                      lambda: save(api, who, s1=("10:00", "11:00"), is_global=is_global)])
    assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
    assert sorted(r.json()["replaced"] for r in results) == [False, True]
    assert len({r.json()["id"] for r in results}) == 1
    assert len(rows(api)) == 1


def test_una_reserva_y_un_guardado_a_la_vez_el_conteo_la_ve(api, h, monkeypatch):
    """La reserva bloquea a Ana y tarda; el guardado (que bloquea a Ana) espera a que termine y cuenta su turno."""
    _pg_only(api)
    import app.routers.appointments as appointments_router
    original = appointments_router.has_appointment_overlap

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        time_mod.sleep(0.6)
        return result
    monkeypatch.setattr(appointments_router, "has_appointment_overlap", slow)
    booking, saving = _at_the_same_time(api, [lambda: book(api, time="17:00"),
                                              lambda: save(api, h["ana"], s1=("08:00", "12:00"))],
                                        delays=[0, 0.2])
    assert booking.status_code == 201, booking.text
    assert saving.status_code == 200 and saving.json()["affected_appointments"] == 1


# =====================================================================
# Panel (controles estáticos; el navegador de verdad está en test_navegador_he.py)
# =====================================================================
def _frontend():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    return ((root / "frontend/js/panel.js").read_text(encoding="utf-8"),
            (root / "frontend/panel.html").read_text(encoding="utf-8"))


def test_el_bloque_del_panel_no_usa_innerhtml_ni_onclick():
    js, _ = _frontend()
    block = js[js.index("// HORARIO ESPECIAL POR FECHA (Bloque HE)"):]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "onclick"):
        assert sink not in block, sink
    assert "who.textContent = '• ' + String(sp.employee_name);" in block
    assert "date.textContent = formatSpecialDate(sp.date);" in block
    assert "hours.textContent = specialHoursText(sp);" in block
    assert "row.dataset.id = String(Number(sp.id));" in block


def test_el_formulario_del_panel():
    _, html = _frontend()
    pane = html[html.index('<div id="specialPane"'):html.index("<!-- MÉTRICAS Y FACTURACIÓN -->")]
    assert ">Bloquear horario</button>" in html and ">Horario especial</button>" in html
    for field in ("spS1Start", "spS1End", "spS2Start", "spS2End"):
        assert f'<input type="time" id="{field}" step="300"' in pane
    assert "Ese día se usa este horario en lugar del semanal. Si cargás la misma fecha otra vez, se reemplaza." in pane
    assert "<span>Toda la barbería</span>" in pane and "Guardar horario especial" in pane
    assert "Próximos horarios especiales" in pane
    assert html.index('id="exceptionForm"') < html.index('id="specialPane"')      # "Bloquear horario" queda igual


def test_la_agenda_tiene_en_cuenta_los_dias_especiales():
    js, _ = _frontend()
    assert "if (!onlyToday && !isAgendaDay(dayInfo, activeWorkingDays, extraDates)) return;" in js
    assert "d => d.dateStr >= todayStr && isAgendaDay(d, activeWorkingDays, extraDates)" in js
    assert "if (firstClock && businessClock) currentWeekOffset = 0;" in js
