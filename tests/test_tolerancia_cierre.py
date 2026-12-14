"""Pruebas del Bloque TC: tolerancia de cierre (API y lógica). Datos 100 % de prueba.

- Regla: un turno EMPIEZA dentro de un turno de trabajo (desde <= inicio < hasta) y puede TERMINAR hasta
  CLOSING_GRACE_MIN (30) minutos después del cierre, nunca después de la medianoche.
- Vale en el semanal y en el horario especial (HE), turno 1 y turno 2, con barbero elegido y con "Cualquiera".
- Los bloqueos y los otros turnos se respetan por el tramo completo (también el tramo de más).
- Fixture `api` (conftest.py): SQLite en memoria y, con E3_TEST_PG_URL, también PostgreSQL.
- Negocio de `shop` (test_reserva_3e.py): todos trabajan 10:00-13:00 y 17:00-20:00; Ana hace Corte 30 min,
  Beto Corte 60 min; "ahora" = miércoles 05/06/2030 09:00; DAY = viernes 07/06/2030.
"""
from datetime import time

from app.models import BarberService, WorkingHours
from app.routers.appointments import (CLOSING_GRACE_MIN, DaySchedule, fits_in_working_shifts,
                                      generate_smart_slots_for_shift)
from test_horario_especial import OUTSIDE, add_exception, free, h, saved  # noqa: F401  (h es un fixture)
from test_reserva_3e import ANA, BETO, CORTE, DAY, add_appt, appointments, book, grid, shop  # noqa: F401

BLOCKED = "El barbero no atiende en ese horario."


def test_la_constante_es_30():
    assert CLOSING_GRACE_MIN == 30


# ---------- Ayudas ----------
def set_duration(api, employee_id, minutes, service_id=CORTE):
    db = api.Session()
    db.query(BarberService).filter(BarberService.employee_id == employee_id,
                                   BarberService.service_id == service_id).update({"duration": minutes})
    db.commit()
    db.close()


def set_weekly(api, employee_id, s1, s2=None):
    """El semanal del barbero, todos los días: s1 (y s2 si se da)."""
    def t(hhmm):
        return time.fromisoformat(hhmm) if hhmm else None
    db = api.Session()
    db.query(WorkingHours).filter(WorkingHours.employee_id == employee_id).update({
        "shift1_start": t(s1[0]), "shift1_end": t(s1[1]),
        "shift2_start": t(s2[0]) if s2 else None, "shift2_end": t(s2[1]) if s2 else None})
    db.commit()
    db.close()


# =====================================================================
# Último horario ofrecido y reservable
# =====================================================================
def test_ultimo_horario_08_a_18_con_servicio_de_35(api, shop):
    set_weekly(api, ANA, ("08:00", "18:00"))
    set_duration(api, ANA, 35)
    offered = free(api, ANA)
    assert offered == grid(("08:00", "17:55", 35))
    assert offered[-1] == "17:55" and "18:00" not in offered               # 17:55-18:30: justo la tolerancia
    assert book(api, time="17:55").status_code == 201
    resp = book(api, time="18:00")                                          # empieza al cierre: no
    assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE


def test_mas_de_30_despues_del_cierre_no_aparece_ni_se_reserva(api, shop):
    set_duration(api, BETO, 75)                                             # 10:00, 11:15, 12:30 (→ 13:45)
    assert free(api, BETO) == ["10:00", "11:15", "17:00", "18:15"]          # ni 12:30 ni 19:30
    for start in ("12:30", "19:30", "12:20"):                               # 12:20 → 13:35: 5 min de más
        resp = book(api, employee_id=BETO, time=start)
        assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE
    assert book(api, employee_id=BETO, time="12:15").status_code == 201     # → 13:30: justo el tope
    assert [a[-1] for a in appointments(api)] == ["12:15:00"]


def test_el_hueco_despues_de_un_turno_puede_usar_la_tolerancia(api, shop):
    add_appt(api, ANA, "12:15:00")                                          # 12:15-12:45
    assert free(api, ANA)[:6] == ["10:00", "10:30", "11:00", "11:30", "12:45", "17:00"]   # 12:45 → 13:15
    assert book(api, time="12:45").status_code == 201


# =====================================================================
# El tramo de más no pisa bloqueos ni otros turnos
# =====================================================================
def test_el_tramo_de_mas_no_pisa_un_bloqueo_que_empieza_al_cierre(api, shop):
    add_appt(api, ANA, "12:15:00")
    add_exception(api, ANA, "13:00", "14:00")                               # parcial, empieza justo al cierre
    assert "12:45" not in free(api, ANA)
    resp = book(api, time="12:45")
    assert resp.status_code == 400 and resp.json()["detail"] == BLOCKED
    add_exception(api, BETO, "19:55", "20:30")                              # solo pisa el tramo de más de Beto
    resp = book(api, employee_id=BETO, time="19:00")
    assert resp.status_code == 400 and resp.json()["detail"] == BLOCKED
    assert "19:00" not in free(api, BETO)


def test_el_tramo_de_mas_no_pisa_otro_turno(api, shop, h):
    saved(api, h["ana"], s1=("08:00", "10:00"), s2=("10:00", "12:00"))      # pegados
    add_appt(api, ANA, "10:00:00")                                          # 10:00-10:30 en el turno 2
    assert "09:45" not in free(api, ANA)
    resp = book(api, time="09:45")                                          # 09:45-10:15 pisa el de las 10
    assert resp.status_code == 409
    assert book(api, time="09:30").status_code == 201                       # termina justo a las 10:00


# =====================================================================
# Semanal, especial, turno 1 antes de la siesta y turno 2
# =====================================================================
def test_semanal_turno_1_antes_de_la_siesta_y_turno_2(api, shop):
    assert book(api, time="12:45").status_code == 201                       # turno 1: 12:45-13:15 (siesta 13-17)
    assert book(api, time="19:45").status_code == 201                       # turno 2: 19:45-20:15
    assert book(api, employee_id=BETO, time="12:30").status_code == 201     # 60 min: 12:30-13:30
    resp = book(api, time="20:00")
    assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE


def test_especial_turno_1_y_turno_2(api, shop, h):
    saved(api, h["ana"], s1=("08:00", "11:00"), s2=("15:00", "17:00"))
    set_duration(api, ANA, 35)
    assert free(api, ANA) == grid(("08:00", "10:55", 35), ("15:00", "16:45", 35))   # 10:55 → 11:30
    set_duration(api, ANA, 30)
    assert book(api, time="10:45").status_code == 201                       # turno 1 especial: → 11:15
    assert book(api, time="16:45").status_code == 201                       # turno 2 especial: → 17:15
    for start in ("11:00", "17:00", "12:45"):                               # al cierre / del semanal, no
        resp = book(api, time=start)
        assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE


def test_nunca_pasa_de_la_medianoche(api, shop, h):
    saved(api, h["ana"], s1=("23:00", "23:50"))
    assert free(api, ANA) == ["23:00", "23:30"]                             # 23:30 termina 24:00
    resp = book(api, time="23:45")                                          # terminaría 00:15
    assert resp.status_code == 400 and resp.json()["detail"] == OUTSIDE
    assert book(api, time="23:30").status_code == 201


def test_logica_tope_de_medianoche():
    late = DaySchedule(time(23, 0), time(23, 50))
    assert fits_in_working_shifts(late, time(23, 30), 30)                   # → 24:00
    assert not fits_in_working_shifts(late, time(23, 35), 30)               # → 00:05
    assert generate_smart_slots_for_shift(time(23, 0), time(23, 50), 30, ANA, [], []) == [time(23, 0),
                                                                                         time(23, 30)]
    day = DaySchedule(time(8, 0), time(10, 0))
    assert fits_in_working_shifts(day, time(9, 59), 31)                     # → 10:30: el tope exacto
    assert not fits_in_working_shifts(day, time(9, 59), 32)
    assert not fits_in_working_shifts(day, time(10, 0), 5)                  # empieza al cierre
    assert not fits_in_working_shifts(day, time(7, 55), 30)                 # empieza antes de abrir


# =====================================================================
# Turnos afectados de HE y "Cualquiera"
# =====================================================================
def test_el_conteo_de_afectados_usa_la_tolerancia(api, shop, h):
    add_appt(api, ANA, "10:00:00")                                          # 10:00-10:30
    add_appt(api, BETO, "10:00:00", duration=60)                            # 10:00-11:00
    glob = saved(api, h["dueno"], s1=("08:00", "10:15"), is_global=True)    # tope 10:45
    assert glob["affected_appointments"] == 1                               # solo el de Beto (11:00 > 10:45)
    assert saved(api, h["dueno"], s1=("08:00", "10:30"), is_global=True)["affected_appointments"] == 0
    assert saved(api, h["dueno"], s1=("08:00", "10:00"), is_global=True)["affected_appointments"] == 2


def test_cualquiera_tambien_usa_la_tolerancia(api, shop):
    add_appt(api, ANA, "12:15:00")
    assert "12:45" in free(api)                                             # Ana: 12:45-13:15
    resp = book(api, time="12:45", employee_id=None)                        # Beto (60) se pasaría: va Ana
    assert resp.status_code == 201 and resp.json()["employee_name"] == "Ana"
    resp = book(api, time="12:45", employee_id=None)                        # Ana ocupada, Beto fuera de jornada
    assert resp.status_code == 409
    resp = book(api, time="12:40", employee_id=None)                        # Ana ocupada; Beto → 13:40
    assert resp.status_code == 409
    set_duration(api, ANA, 45)
    resp = book(api, time="19:50", employee_id=None)                        # Ana → 20:35, Beto → 20:50
    assert resp.status_code == 400
    assert resp.json()["detail"] == "No hay ningún barbero disponible en ese horario para ese servicio."
