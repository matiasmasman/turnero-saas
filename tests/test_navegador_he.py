"""Pruebas de navegador del Bloque HE: horario especial por fecha en "Feriados y Excepciones" y la agenda con un
domingo especial (D1). Playwright + Firefox headless.

- Mismo armado que test_navegador_bloque4.py (de ahí salen el servidor, el navegador y la pestaña): la app corre
  aparte (tests/e2e_server.py, que ahora también aplica migrate_he) con base SQLite y log TEMPORALES, en
  127.0.0.1 y un puerto libre. "Ahora" del negocio congelado: miércoles 05/06/2030 15:00.
- Staff de `manage_staff init`: 1 Maxi (dueño), 2 Juampa, 3 Leo, 4 Pedro. Trabajan de lunes a sábado: el domingo
  09/06/2030 es franco para todos.
- Si Playwright o su Firefox no están instalados, estas pruebas se saltean.
- Capturas: solo si HE_CAPTURAS apunta a una carpeta (por ejemplo ~/he-capturas).
"""
import os
import re
from datetime import time
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="sin Playwright: se saltean las pruebas de navegador")
expect = sync_api.expect

import test_navegador_bloque4 as b4  # noqa: E402
from test_navegador_bloque4 import XSS, browser, server, sin_sockets  # noqa: E402,F401  (fixtures)

from app.models import Appointment, SpecialSchedule, User  # noqa: E402

SHOTS = Path(os.environ["HE_CAPTURAS"]).expanduser() if os.getenv("HE_CAPTURAS") else None
MAXI, JUAMPA, LEO = 1, 2, 3
FRIDAY, SUNDAY = "2030-06-07", "2030-06-09"
LONG_NAME = "Maximiliano Bartolomé de la Santísima Trinidad"


class Tab(b4.Tab):
    def shot(self, name):
        if SHOTS:
            SHOTS.mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)

    def special_screen(self):
        self.page.click("button.control-pill:has-text('Excepciones')")
        expect(self.page.locator("#exceptionsSection")).to_be_visible()
        self.page.click("#excModeSpecial")
        expect(self.page.locator("#specialPane")).to_be_visible()
        expect(self.page.locator("#specialList")).not_to_have_text("Cargando...")
        return self

    def fill_special(self, date=None, s1=("", ""), s2=("", "")):
        if date is not None:
            self.page.fill("#spDate", date)
        for sel, value in zip(("#spS1Start", "#spS1End", "#spS2Start", "#spS2End"), (*s1, *s2)):
            self.page.fill(sel, value)
        return self

    def items(self):
        return self.page.locator("#specialList .special-item")

    def day_titles(self):
        return self.page.locator("#agendaContent .day-title").all_inner_texts()


@pytest.fixture
def tabs(browser, server):  # noqa: F811
    opened = []

    def open_tab(**kwargs):
        tab = Tab(browser, server, **kwargs)
        opened.append(tab)
        return tab

    yield open_tab
    problems = [(t.errors, t.dialogs) for t in opened if t.errors or t.dialogs]
    for t in opened:
        t.close()
    db = server.Session()                       # cada prueba empieza sin turnos ni horarios especiales
    db.query(Appointment).delete()
    db.query(SpecialSchedule).delete()
    db.query(User).filter(User.id == JUAMPA).update({"name": "Juampa"})
    db.commit()
    db.close()
    assert not problems, f"errores de consola o diálogos inesperados: {problems}"


# ---------- Datos directos en la base temporal ----------
def add_special(server, employee_id, date=SUNDAY, s1=(time(10, 0), time(13, 0))):  # noqa: F811
    db = server.Session()
    db.add(SpecialSchedule(business_id=1, date=date, employee_id=employee_id, shift1_start=s1[0],
                           shift1_end=s1[1], created_by_id=MAXI))
    db.commit()
    db.close()


def add_appt(server, employee_id, date, hhmm):  # noqa: F811
    db = server.Session()
    db.add(Appointment(client_name=f"Cliente {hhmm}", client_phone="2610000000", service="Corte", date=date,
                       time=f"{hhmm}:00", duration=30, price=10000, status="confirmed", employee_id=employee_id))
    db.commit()
    db.close()


def specials(server):  # noqa: F811
    db = server.Session()
    try:
        return sorted((s.date, s.employee_id, s.shift1_start.strftime("%H:%M"), s.shift1_end.strftime("%H:%M"),
                       s.shift2_start.strftime("%H:%M") if s.shift2_start else None)
                      for s in db.query(SpecialSchedule))
    finally:
        db.close()


# =====================================================================
# Formulario y lista
# =====================================================================
def test_selector_y_formulario_del_empleado(tabs, server):  # noqa: F811
    tab = tabs().login("juampa")
    page = tab.page
    page.click("button.control-pill:has-text('Excepciones')")
    expect(page.locator("#excBlockPane")).to_be_visible()                     # lo de siempre, primero
    expect(page.locator("#specialPane")).to_be_hidden()
    expect(page.locator("#excModeBlock")).to_have_attribute("aria-selected", "true")
    page.click("#excModeSpecial")
    expect(page.locator("#specialPane")).to_be_visible()
    expect(page.locator("#excBlockPane")).to_be_hidden()
    expect(page.locator("#excModeSpecial")).to_have_class(re.compile(r"\bis-active\b"))
    expect(page.locator("#specialPane .exc-hint")).to_have_text(
        "Ese día se usa este horario en lugar del semanal. Si cargás la misma fecha otra vez, se reemplaza.")
    expect(page.locator("#spGlobalWrapper")).to_be_hidden()                   # "Toda la barbería": solo el dueño
    expect(page.locator("#specialList")).to_have_text("No hay horarios especiales cargados.")
    expect(page.locator("#spSave")).to_have_text("Guardar horario especial")
    tab.shot("he-01-formulario-vacio")

    tab.fill_special(FRIDAY, ("08:00", "12:00"), ("14:00", "18:00"))
    page.click("#spSave")
    expect(page.locator("#spStatus")).to_have_text(
        "Horario especial guardado: Vie 07/06/2030, 08:00 a 12:00 · 14:00 a 18:00 hs.")
    expect(page.locator("#spStatus")).to_have_class(re.compile(r"\bis-ok\b"))
    expect(tab.items()).to_have_count(1)
    item = tab.items().first
    expect(item.locator("strong")).to_have_text("Vie 07/06/2030")
    expect(item.locator(".exc-badge")).to_have_text("08:00 a 12:00 · 14:00 a 18:00 hs")
    expect(item.locator(".sp-who")).to_have_text("• Juampa")
    expect(item.locator(".btn-edit-special")).to_have_text("Editar")
    expect(item.locator(".btn-delete-exc")).to_have_text("Eliminar")
    for sel in ("#spDate", "#spS1Start", "#spS1End", "#spS2Start", "#spS2End"):
        expect(page.locator(sel)).to_have_value("")                         # el formulario quedó limpio
    assert specials(server) == [(FRIDAY, JUAMPA, "08:00", "12:00", "14:00")]
    tab.shot("he-02-lista-despues-de-guardar")

    page.reload()                                                             # recuerda la pestaña elegida
    page.click("button.control-pill:has-text('Excepciones')")
    expect(page.locator("#specialPane")).to_be_visible()
    expect(tab.items()).to_have_count(1)


def test_editar_reemplaza_y_cancelar_edicion(tabs, server):  # noqa: F811
    add_special(server, JUAMPA, date=FRIDAY, s1=(time(8, 0), time(12, 0)))
    tab = tabs().login("juampa").special_screen()
    page = tab.page
    tab.items().first.locator(".btn-edit-special").click()
    expect(page.locator("#spDate")).to_have_value(FRIDAY)
    expect(page.locator("#spDate")).to_be_disabled()                          # D8: la fecha queda fija
    expect(page.locator("#spS1Start")).to_have_value("08:00")
    expect(page.locator("#spS1End")).to_have_value("12:00")
    expect(page.locator("#spEditing")).to_contain_text("Editando el horario especial del Vie 07/06/2030 (Juampa)")
    expect(page.locator("#spCancelEdit")).to_be_visible()
    tab.shot("he-03-editando")

    page.click("#spCancelEdit")                                               # cancelar: vuelve a vacío
    expect(page.locator("#spDate")).to_be_enabled()
    expect(page.locator("#spDate")).to_have_value("")
    expect(page.locator("#spEditing")).to_be_hidden()

    tab.items().first.locator(".btn-edit-special").click()
    tab.fill_special(None, ("09:00", "11:00"), ("16:00", "19:00"))
    page.click("#spSave")
    expect(page.locator("#spStatus")).to_have_text(
        "Horario especial reemplazado: Vie 07/06/2030, 09:00 a 11:00 · 16:00 a 19:00 hs.")
    expect(tab.items()).to_have_count(1)
    expect(tab.items().first.locator(".exc-badge")).to_have_text("09:00 a 11:00 · 16:00 a 19:00 hs")
    assert specials(server) == [(FRIDAY, JUAMPA, "09:00", "11:00", "16:00")]

    tab.fill_special(FRIDAY, ("10:00", "11:00"))                              # la misma fecha otra vez: reemplaza
    page.click("#spSave")
    expect(page.locator("#spStatus")).to_have_text("Horario especial reemplazado: Vie 07/06/2030, 10:00 a 11:00 hs.")
    assert specials(server) == [(FRIDAY, JUAMPA, "10:00", "11:00", None)]


def test_eliminar_con_confirmacion(tabs, server):  # noqa: F811
    add_special(server, JUAMPA, date=FRIDAY)
    tab = tabs().login("juampa").special_screen()
    page = tab.page
    tab.items().first.locator(".btn-delete-exc").click()                      # se rechaza el confirm: no borra
    assert tab.dialogs == ["¿Querés eliminar este horario especial?"]
    tab.dialogs.clear()
    expect(tab.items()).to_have_count(1)
    tab.accept = True
    tab.items().first.locator(".btn-delete-exc").click()
    expect(page.locator("#specialList")).to_have_text("No hay horarios especiales cargados.")
    expect(page.locator("#spStatus")).to_have_text("Horario especial eliminado.")
    assert specials(server) == []


def test_el_dueno_carga_el_de_toda_la_barberia_y_el_empleado_lo_ve(tabs, server):  # noqa: F811
    tab = tabs().login("maxi").special_screen()
    page = tab.page
    expect(page.locator("#spGlobalWrapper")).to_be_visible()
    expect(page.locator("#spGlobalWrapper")).to_have_text("Toda la barbería")
    tab.fill_special(SUNDAY, ("10:00", "14:00"))
    page.check("#spGlobal")
    tab.shot("he-04-dueno-toda-la-barberia")
    page.click("#spSave")
    expect(tab.items()).to_have_count(1)
    expect(tab.items().first.locator("strong")).to_have_text("Dom 09/06/2030")
    expect(tab.items().first.locator(".sp-who")).to_have_text("• Toda la barbería")
    expect(tab.items().first.locator("button")).to_have_count(2)
    assert specials(server) == [(SUNDAY, None, "10:00", "14:00", None)]
    tab.shot("he-05-lista-dueno")

    emp = tabs().login("juampa").special_screen()
    expect(emp.items()).to_have_count(1)
    expect(emp.items().first.locator(".sp-who")).to_have_text("• Toda la barbería")
    expect(emp.items().first.locator("button")).to_have_count(0)            # el empleado no lo edita ni borra
    emp.shot("he-06-lista-empleado-con-global")


def test_el_dueno_borra_el_de_otro_pero_no_lo_edita(tabs, server):  # noqa: F811
    add_special(server, LEO, date=FRIDAY)
    tab = tabs().login("maxi").special_screen()
    item = tab.items().first
    expect(item.locator(".sp-who")).to_have_text("• Leo")
    expect(item.locator(".btn-edit-special")).to_have_count(0)
    tab.accept = True
    item.locator(".btn-delete-exc").click()
    expect(tab.page.locator("#specialList")).to_have_text("No hay horarios especiales cargados.")
    assert specials(server) == []


def test_aviso_de_turnos_afectados(tabs, server):  # noqa: F811
    add_appt(server, JUAMPA, FRIDAY, "17:00")
    add_appt(server, JUAMPA, FRIDAY, "10:30")
    tab = tabs().login("juampa").special_screen()
    page = tab.page
    tab.accept = True
    tab.fill_special(FRIDAY, ("08:00", "12:00"))
    page.click("#spSave")
    status = page.locator("#spStatus")
    expect(status).to_have_class(re.compile(r"\bis-warn\b"))
    expect(status).to_have_text("Horario especial guardado: Vie 07/06/2030, 08:00 a 12:00 hs.\n"
                                "Atención: hay 1 turno(s) confirmado(s) fuera de este horario. "
                                "Revisá la agenda para avisarles por WhatsApp.")
    assert tab.expected_dialogs == ["Horario especial guardado. Atención: hay 1 turno(s) confirmado(s) fuera de "
                                    "este horario. Revisá la agenda para avisarles por WhatsApp."]
    tab.shot("he-07-aviso-afectados")

    tab.items().first.locator(".btn-delete-exc").click()                      # al borrar vuelve el semanal: 0
    expect(status).to_have_text("Horario especial eliminado.")
    db = server.Session()
    assert [a.status for a in db.query(Appointment)] == ["confirmed", "confirmed"]   # no se canceló nada
    db.close()


def test_errores_en_el_formulario(tabs, server):  # noqa: F811
    tab = tabs().login("juampa").special_screen()
    page = tab.page
    status = page.locator("#spStatus")
    page.click("#spSave")
    expect(status).to_have_text("Elegí la fecha.")
    tab.fill_special(FRIDAY, ("12:00", "10:00"))
    page.click("#spSave")
    expect(status).to_have_text("Turno 1: 'Desde' tiene que ser antes que 'Hasta'.")
    tab.fill_special(FRIDAY, ("08:00", "12:00"), ("11:00", "14:00"))
    page.click("#spSave")
    expect(status).to_have_text("El turno 2 tiene que empezar cuando termina el turno 1 o después.")
    tab.fill_special(FRIDAY, ("08:00", "12:00"), ("15:00", ""))
    page.click("#spSave")
    expect(status).to_have_text("Turno 2: completá 'Desde' y 'Hasta', o dejá los dos vacíos.")
    tab.fill_special("2030-06-04", ("08:00", "12:00"))                       # lo rechaza el servidor (422)
    page.click("#spSave")
    expect(status).to_have_text("La fecha ya pasó.")
    expect(status).to_have_class(re.compile(r"\bis-error\b"))
    tab.shot("he-08-error-del-servidor")
    assert specials(server) == []
    tab.errors = [e for e in tab.errors if "422" not in e]                    # el 422 que Firefox anota


def test_el_nombre_del_barbero_se_ve_como_texto(tabs, server):  # noqa: F811
    db = server.Session()
    db.query(User).filter(User.id == JUAMPA).update({"name": XSS})
    db.commit()
    db.close()
    add_special(server, JUAMPA, date=FRIDAY)
    tab = tabs().login("maxi").special_screen()
    expect(tab.items().first.locator(".sp-who")).to_have_text(f"• {XSS}")
    assert tab.page.locator("#specialList img").count() == 0


def test_celular_360_sin_scroll_horizontal(tabs, server):  # noqa: F811
    db = server.Session()
    db.query(User).filter(User.id == JUAMPA).update({"name": LONG_NAME})
    db.commit()
    db.close()
    add_special(server, JUAMPA, date=FRIDAY)
    add_special(server, None, date=SUNDAY)
    tab = tabs(width=360, height=800).login("maxi").special_screen()
    expect(tab.items()).to_have_count(2)
    tab.no_horizontal_scroll()
    assert inputs_outside(tab, "specialForm") == []
    tab.shot("he-09-celular-360")
    tab.page.click("#excModeBlock")                                           # el de bloquear, igual
    assert inputs_outside(tab, "exceptionForm") == []


def inputs_outside(tab, form_id):
    """Los campos visibles que se salen (aunque sea 1 px) del recuadro del formulario."""
    return tab.page.evaluate("""(id) => {
        const box = document.getElementById(id).getBoundingClientRect();
        return [...document.querySelectorAll('#' + id + ' input')].filter(i => i.offsetParent)
            .filter(i => i.getBoundingClientRect().right > box.right || i.getBoundingClientRect().left < box.left)
            .map(i => i.id); }""", form_id)


# =====================================================================
# D1: un domingo con horario especial se ve en la agenda
# =====================================================================
def test_d1_empleado_ve_el_domingo_especial_con_su_turno(tabs, server):  # noqa: F811
    add_special(server, None)
    add_appt(server, JUAMPA, SUNDAY, "11:00")
    tab = tabs().login("juampa")
    titles = tab.day_titles()
    assert titles[-1].startswith("Domingo 09/06"), titles
    expect(tab.page.locator(".day-group").last.locator(".appointment-item")).to_have_count(1)
    tab.shot("he-10-agenda-empleado-domingo")


def test_d1_dueno_sin_y_con_todo_el_local(tabs, server):  # noqa: F811
    add_special(server, None)
    add_appt(server, JUAMPA, SUNDAY, "11:00")
    tab = tabs().login("maxi")
    page = tab.page
    assert tab.day_titles()[-1].startswith("Domingo 09/06")                  # el global también es del dueño
    expect(page.locator(".day-group").last).to_contain_text("Sin turnos reservados")   # el turno es de Juampa
    page.check("#onlyMineCheck")                                              # "Todo el Local"
    assert tab.day_titles()[-1].startswith("Domingo 09/06")
    expect(page.locator(".day-group").last.locator(".appointment-item")).to_have_count(1)
    tab.shot("he-11-agenda-dueno-todo-el-local")


def test_d1_sin_especial_ni_turnos_el_domingo_no_se_ve(tabs, server):  # noqa: F811
    for user in ("juampa", "maxi"):
        tab = tabs().login(user)
        assert not any(t.startswith("Domingo") for t in tab.day_titles())


def test_d1_el_especial_de_un_barbero_solo_se_lo_muestra_a_el(tabs, server):  # noqa: F811
    add_special(server, JUAMPA)
    assert tabs().login("juampa").day_titles()[-1].startswith("Domingo 09/06")
    assert not any(t.startswith("Domingo") for t in tabs().login("leo").day_titles())
    maxi = tabs().login("maxi")
    assert not any(t.startswith("Domingo") for t in maxi.day_titles())       # sin "Todo el Local": solo lo suyo
    maxi.page.check("#onlyMineCheck")
    assert maxi.day_titles()[-1].startswith("Domingo 09/06")


def test_d1_un_turno_en_un_dia_franco_se_ve_aunque_no_haya_especial(tabs, server):  # noqa: F811
    add_appt(server, JUAMPA, SUNDAY, "11:00")
    tab = tabs().login("juampa")
    assert tab.day_titles()[-1].startswith("Domingo 09/06")


def test_d1_al_guardar_el_especial_la_agenda_lo_muestra_sin_volver_a_entrar(tabs, server):  # noqa: F811
    tab = tabs().login("maxi")
    assert not any(t.startswith("Domingo") for t in tab.day_titles())
    tab.special_screen().fill_special(SUNDAY, ("10:00", "14:00"))
    tab.page.check("#spGlobal")
    tab.page.click("#spSave")
    expect(tab.items()).to_have_count(1)
    tab.page.click("#exceptionsSection button.control-pill:has-text('Turnos')")
    expect(tab.page.locator("#agendaContent .day-title").last).to_contain_text("Domingo 09/06")
