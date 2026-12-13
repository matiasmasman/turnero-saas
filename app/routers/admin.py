import calendar
from typing import Annotated, List, Optional, Literal
from datetime import timedelta
from fastapi import APIRouter, HTTPException, Depends, Path, status, Query, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import or_
from app import catalog
from app.catalog import current_business_id
from app.database import get_db
from app.models import (User, UserRole, Appointment, WorkingHours, ScheduleException, SpecialSchedule, WaNotification,
                        utc_now)
from app.routers.appointments import STAFF_ROLES, _lock_barbers, appointments_outside
from app.schemas import (
    UserResponse,
    AppointmentResponse,
    WorkingHoursUpdate,
    WorkingHoursResponse,
    ExceptionCreate,
    ExceptionResponse,
    ChartPointItem,
    MetricsResponse,
    SpecialScheduleSave,
    SpecialScheduleOut,
    SpecialScheduleSaved,
    SpecialScheduleDeleted,
)
from app.dependencies import get_staff
from app.core.request_info import log_extra
from app.core.telemetry import sec_logger

router = APIRouter(prefix="/admin", tags=["Administración (Staff y Dueño)"])

# Ids de la URL: enteros de 1 a 2^31-1, como ItemId en catalog.py (más grande, PostgreSQL daría 500 en vez de 404/422)
ItemId = Annotated[int, Path(ge=1, le=2_147_483_647)]

def _time_str_to_minutes(t_str: str) -> int:
    parts = t_str.strip().split(":")
    return int(parts[0]) * 60 + int(parts[1])

@router.get("/me", response_model=UserResponse)
def get_current_staff_profile(current_user: User = Depends(get_staff)):
    return current_user

@router.get("/working-days")
def get_working_days_config(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    my_schedule = db.query(WorkingHours).filter(
        WorkingHours.employee_id == current_user.id
    ).all()

    if my_schedule:
        my_days = [s.day_of_week for s in my_schedule if s.is_working]
    else:
        my_days = [0, 1, 2, 3, 4, 5]

    if current_user.role == UserRole.OWNER:
        active_users = db.query(User).filter(
            User.role.in_([UserRole.EMPLOYEE, UserRole.OWNER]),
            User.is_active == True
        ).all()

        team_days_set = set()
        for u in active_users:
            u_sched = db.query(WorkingHours).filter(WorkingHours.employee_id == u.id).all()
            if u_sched:
                for s in u_sched:
                    if s.is_working:
                        team_days_set.add(s.day_of_week)
            else:
                team_days_set.update([0, 1, 2, 3, 4, 5])

        team_days = sorted(list(team_days_set))
    else:
        team_days = sorted(my_days)

    # Bloque HE (D1): fechas desde hoy con un horario especial que aplica (el propio o el de toda la barbería;
    # para el dueño con "Todo el local", el de cualquiera). La agenda muestra esos días aunque no estén en el semanal.
    today_str = catalog.now_local().date().isoformat()
    special_rows = db.query(SpecialSchedule.date, SpecialSchedule.employee_id).filter(
        SpecialSchedule.business_id == current_business_id(current_user),
        SpecialSchedule.date >= today_str,
    ).all()
    my_special = sorted({d for d, emp in special_rows if emp is None or emp == current_user.id})
    team_special = sorted({d for d, _ in special_rows}) if current_user.role == UserRole.OWNER else my_special

    return {
        "my_working_days": sorted(my_days),
        "team_working_days": team_days,
        "my_special_dates": my_special,
        "team_special_dates": team_special,
    }

# ==========================================
# ENDPOINTS DE AGENDA Y HORARIOS
# ==========================================

# "Ahora" del negocio para la agenda (Bloque 4, #46): va en un header para no cambiar la forma de la respuesta
# (sigue siendo una lista de turnos). Hora local del negocio, sin zona, como date/time de los turnos.
BUSINESS_NOW_HEADER = "X-Business-Now"


@router.get("/appointments", response_model=list[AppointmentResponse])
def get_staff_appointments(
    request: Request,
    response: Response,
    current_user: User = Depends(get_staff),
    db: Session = Depends(get_db)
):
    response.headers[BUSINESS_NOW_HEADER] = catalog.now_local().isoformat(timespec="seconds")
    query = db.query(Appointment)

    if current_user.role == UserRole.EMPLOYEE:
        query = query.filter(Appointment.employee_id == current_user.id)
    
    appointments = query.order_by(Appointment.date.asc(), Appointment.time.asc()).all()

    for appt in appointments:
        appt.employee_name = appt.employee.name if appt.employee else "Sin asignar"
    
    sec_logger.info(
        f"Agenda consultada por {current_user.username}",
        extra=log_extra(request, current_user.id, "AGENDA_VIEWED", {"role": current_user.role.value}),
    )
    
    return appointments

ALREADY_CANCELLED = "Ese turno ya estaba cancelado."


@router.delete("/appointments/{appointment_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_appointment(
    appointment_id: ItemId,
    request: Request,
    current_user: User = Depends(get_staff),
    db: Session = Depends(get_db)
):
    """Cancela el turno (Bloque 4): NO lo borra. Queda status='cancelled' con quién y cuándo, y el horario se
    libera (todo lo que bloquea o cuenta turnos mira solo los 'confirmed'). Anula los avisos de WhatsApp
    pendientes del turno, igual que la cancelación por WhatsApp. No le avisa al cliente (Entrega 2).
    Permisos de siempre: el dueño, cualquier turno; el barbero, solo los suyos (si no, 404)."""
    query = db.query(Appointment).filter(Appointment.id == appointment_id)
    
    if current_user.role == UserRole.EMPLOYEE:
        query = query.filter(Appointment.employee_id == current_user.id)
    
    appointment = query.first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Turno no encontrado o sin permisos")
    employee_id = appointment.employee_id

    # UPDATE condicionado a 'confirmed': si dos cancelan a la vez (o el cliente por WhatsApp), solo uno gana.
    # En PostgreSQL el segundo espera el bloqueo de la fila y, al seguir, ya no la encuentra 'confirmed'.
    changed = db.query(Appointment).filter(
        Appointment.id == appointment_id, Appointment.status == "confirmed"
    ).update({"status": "cancelled", "cancelled_by_id": current_user.id, "cancelled_at": utc_now()},
             synchronize_session=False)
    if not changed:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ALREADY_CANCELLED)

    voided = db.query(WaNotification).filter(
        WaNotification.appointment_id == appointment_id, WaNotification.status == "pending"
    ).update({"status": "cancelled", "last_error": "turno cancelado desde el panel"}, synchronize_session=False)
    db.commit()
    
    sec_logger.info(
        f"Turno {appointment_id} cancelado por {current_user.username}",
        extra=log_extra(request, current_user.id, "APPOINTMENT_CANCELLED", {
            "appointment_id": appointment_id,
            "source": "panel",                  # la del cliente por WhatsApp es WA_APPOINTMENT_CANCELLED
            "employee_id": employee_id,         # el barbero del turno (el que cancela es actor_id)
            "notifications_voided": voided,
        }),
    )
    return

@router.get("/schedule", response_model=List[WorkingHoursResponse])
def get_my_schedule(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    schedule = db.query(WorkingHours).filter(WorkingHours.employee_id == current_user.id).all()
    return schedule

@router.post("/schedule")
def update_my_schedule(
    schedule_data: WorkingHoursUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    db.query(WorkingHours).filter(WorkingHours.employee_id == current_user.id).delete()
    
    new_records = []
    for day_data in schedule_data.schedule:
        new_record = WorkingHours(
            employee_id=current_user.id,
            day_of_week=day_data.day_of_week,
            is_working=day_data.is_working,
            shift1_start=day_data.shift1_start,
            shift1_end=day_data.shift1_end,
            shift2_start=day_data.shift2_start,
            shift2_end=day_data.shift2_end
        )
        db.add(new_record)
        new_records.append(new_record)
    
    db.commit()

    sec_logger.info(
        f"Horarios laborales actualizados por {current_user.username}",
        extra=log_extra(request, current_user.id, "SCHEDULE_UPDATED", {}),
    )
    
    return {"message": "Horarios actualizados correctamente"}

# ==========================================
# ENDPOINTS DE FERIADOS Y EXCEPCIONES
# ==========================================

@router.get("/exceptions", response_model=List[ExceptionResponse])
def get_exceptions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    today_str = catalog.now_local().date().isoformat()   # hoy en hora del negocio (3f)
    query = db.query(ScheduleException).filter(ScheduleException.date >= today_str)

    if current_user.role == UserRole.EMPLOYEE:
        query = query.filter(
            or_(
                ScheduleException.employee_id == current_user.id,
                ScheduleException.employee_id.is_(None)
            )
        )

    exceptions = query.order_by(ScheduleException.date.asc(), ScheduleException.start_time.asc()).all()

    result = []
    for exc in exceptions:
        if exc.employee_id is None:
            emp_name = "Toda la Barbería"
        else:
            emp_name = exc.employee.name if exc.employee else "Barbero"

        result.append(ExceptionResponse(
            id=exc.id,
            date=exc.date,
            start_time=exc.start_time,
            end_time=exc.end_time,
            reason=exc.reason,
            employee_id=exc.employee_id,
            employee_name=emp_name
        ))

    return result

@router.post("/exceptions", response_model=ExceptionResponse, status_code=status.HTTP_201_CREATED)
def create_exception(
    payload: ExceptionCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    target_employee_id = current_user.id

    if payload.is_global:
        if current_user.role != UserRole.OWNER:
            sec_logger.warning(
                f"Violación RBAC: Empleado {current_user.username} intentó crear un bloqueo global",
                extra=log_extra(request, current_user.id, "RBAC_VIOLATION_GLOBAL_EXCEPTION", {"date": payload.date}),
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo el dueño puede bloquear toda la barbería."
            )
        target_employee_id = None

    duplicate_query = db.query(ScheduleException).filter(
        ScheduleException.date == payload.date,
        ScheduleException.employee_id == target_employee_id,
        ScheduleException.start_time == payload.start_time,
        ScheduleException.end_time == payload.end_time
    ).first()

    if duplicate_query:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe un bloqueo idéntico programado para esa fecha y horario."
        )

    new_exc = ScheduleException(
        date=payload.date,
        start_time=payload.start_time,
        end_time=payload.end_time,
        reason="Bloqueo",
        employee_id=target_employee_id
    )
    db.add(new_exc)
    db.commit()
    db.refresh(new_exc)

    appt_query = db.query(Appointment).filter(
        Appointment.date == payload.date,
        Appointment.status == "confirmed"
    )
    if target_employee_id is not None:
        appt_query = appt_query.filter(Appointment.employee_id == target_employee_id)

    existing_appts = appt_query.all()
    affected = 0
    for appt in existing_appts:
        if not payload.start_time or not payload.end_time:
            affected += 1
        else:
            exc_start_min = _time_str_to_minutes(payload.start_time)
            exc_end_min = _time_str_to_minutes(payload.end_time)
            appt_start_min = _time_str_to_minutes(appt.time)
            appt_dur = appt.duration if getattr(appt, "duration", None) else 30
            appt_end_min = appt_start_min + appt_dur

            if appt_start_min < exc_end_min and appt_end_min > exc_start_min:
                affected += 1

    emp_name = "Toda la Barbería" if target_employee_id is None else current_user.name

    sec_logger.info(
        f"Excepción de horario creada por {current_user.username} para el {payload.date}",
        extra=log_extra(request, current_user.id, "EXCEPTION_CREATED", {
            "exception_id": new_exc.id,
            "date": payload.date,
            "start_time": payload.start_time,
            "end_time": payload.end_time,
            "is_global": payload.is_global,
            "affected_appointments": affected
        }),
    )

    return ExceptionResponse(
        id=new_exc.id,
        date=new_exc.date,
        start_time=new_exc.start_time,
        end_time=new_exc.end_time,
        reason=new_exc.reason,
        employee_id=new_exc.employee_id,
        employee_name=emp_name,
        affected_appointments=affected
    )

@router.delete("/exceptions/{exception_id}", status_code=status.HTTP_200_OK)
def delete_exception(
    exception_id: ItemId,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    exc = db.query(ScheduleException).filter(ScheduleException.id == exception_id).first()
    if not exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Excepción no encontrada."
        )

    if current_user.role == UserRole.EMPLOYEE and exc.employee_id != current_user.id:
        sec_logger.warning(
            f"Intento IDOR: {current_user.username} intentó borrar la excepción {exception_id} ajena",
            extra=log_extra(request, current_user.id, "IDOR_ATTEMPT_EXCEPTION_DELETE",
                            {"target_exception_id": exception_id, "owner_id": exc.employee_id}),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tenés permisos para eliminar el bloqueo de otro barbero o de toda la barbería."
        )

    db.delete(exc)
    db.commit()

    sec_logger.info(
        f"Excepción {exception_id} eliminada por {current_user.username}",
        extra=log_extra(request, current_user.id, "EXCEPTION_DELETED", {"exception_id": exception_id, "date": exc.date}),
    )

    return {"message": "Excepción eliminada correctamente"}

# ==========================================
# HORARIO ESPECIAL POR FECHA (Bloque HE)
# Reemplaza el horario semanal de ese día: el de un barbero o el de toda la barbería (employee_id NULL).
# Prioridad en la reserva: el del barbero > el de toda la barbería > el semanal (appointments.effective_schedule).
# Permisos como /exceptions: el barbero maneja y ve lo suyo y ve el de toda la barbería; el dueño ve todo, maneja
# lo suyo y el de toda la barbería, y puede borrar el de otro barbero.
# ==========================================
ALL_SHOP = "Toda la barbería"
SAVE_RACE = "Se guardó otro horario especial para esa fecha al mismo tiempo. Probá de nuevo."


def _hhmm(t):
    return t.strftime("%H:%M") if t is not None else None


def _special_out(row: SpecialSchedule, user: User, cls=SpecialScheduleOut, **extra):
    is_owner = user.role == UserRole.OWNER
    is_global = row.employee_id is None
    mine = row.employee_id == user.id
    return cls(
        id=row.id, date=row.date,
        shift1_start=_hhmm(row.shift1_start), shift1_end=_hhmm(row.shift1_end),
        shift2_start=_hhmm(row.shift2_start), shift2_end=_hhmm(row.shift2_end),
        employee_id=row.employee_id,
        employee_name=ALL_SHOP if is_global else (row.employee.name if row.employee else "Barbero"),
        is_global=is_global,
        can_edit=mine or (is_global and is_owner),          # guardar siempre es "lo mío" o "toda la barbería"
        can_delete=mine or is_owner,                        # el dueño además borra el de otro barbero
        **extra,
    )


def _lock_for(db: Session, employee_id):
    """Bloquea (PostgreSQL) las filas de los barberos a los que les cambia el horario: ese barbero, o todos los
    activos si es de toda la barbería. Es el mismo bloqueo, en el mismo orden, que toma la reserva: un guardado y
    una reserva del mismo barbero no se cruzan (el conteo de afectados es exacto) y dos guardados de la misma
    fecha van uno detrás del otro (el segundo reemplaza al primero)."""
    if employee_id is not None:
        ids = [employee_id]
    else:
        ids = [u for (u,) in db.query(User.id).filter(User.is_active.is_(True), User.role.in_(STAFF_ROLES))]
    if ids:
        _lock_barbers(db, ids)


def _rbac_global(request: Request, user: User, action: str, date_str: str):
    sec_logger.warning(
        f"Violación RBAC: {user.username} intentó {action} un horario especial de toda la barbería",
        extra=log_extra(request, user.id, "RBAC_VIOLATION_GLOBAL_SPECIAL_SCHEDULE",
                        {"action": action, "date": date_str}),
    )
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                         detail="Solo el dueño puede cargar o borrar el horario especial de toda la barbería.")


@router.get("/special-schedules", response_model=List[SpecialScheduleOut])
def list_special_schedules(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    today_str = catalog.now_local().date().isoformat()
    query = db.query(SpecialSchedule).filter(SpecialSchedule.business_id == current_business_id(current_user),
                                             SpecialSchedule.date >= today_str)
    if current_user.role == UserRole.EMPLOYEE:
        query = query.filter(or_(SpecialSchedule.employee_id == current_user.id,
                                 SpecialSchedule.employee_id.is_(None)))
    rows = query.order_by(SpecialSchedule.date.asc(), SpecialSchedule.employee_id.isnot(None),
                          SpecialSchedule.employee_id.asc()).all()
    return [_special_out(row, current_user) for row in rows]


@router.put("/special-schedules", response_model=SpecialScheduleSaved)
def save_special_schedule(
    payload: SpecialScheduleSave,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    """Guarda el horario especial de una fecha. Si ya había uno para esa fecha (del mismo barbero, o de toda la
    barbería), lo reemplaza: mismo id, horas nuevas."""
    if payload.is_global and current_user.role != UserRole.OWNER:
        raise _rbac_global(request, current_user, "guardar", payload.date)
    target = None if payload.is_global else current_user.id
    business_id = current_business_id(current_user)
    s1, e1, s2, e2 = payload.times()

    def upsert():
        _lock_for(db, target)
        row = db.query(SpecialSchedule).filter(
            SpecialSchedule.business_id == business_id, SpecialSchedule.date == payload.date,
            SpecialSchedule.employee_id.is_(None) if target is None else SpecialSchedule.employee_id == target,
        ).first()
        replaced = row is not None
        if row is None:
            row = SpecialSchedule(business_id=business_id, date=payload.date, employee_id=target,
                                  created_by_id=current_user.id)
            db.add(row)
        row.shift1_start, row.shift1_end, row.shift2_start, row.shift2_end = s1, e1, s2, e2
        db.flush()
        return row, replaced

    try:
        try:
            row, replaced = upsert()
        except IntegrityError:
            # Otro guardado de la misma fecha entró entre medio (en SQLite no hay bloqueo de filas):
            # se vuelve a intentar una vez y ahora se encuentra su fila y se reemplaza.
            db.rollback()
            row, replaced = upsert()
        affected = appointments_outside(db, business_id, payload.date, target)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SAVE_RACE)
    db.refresh(row)

    sec_logger.info(
        f"Horario especial guardado por {current_user.username} para el {payload.date}",
        extra=log_extra(request, current_user.id, "SPECIAL_SCHEDULE_SAVED", {
            "special_schedule_id": row.id,
            "date": row.date,
            "shift1": f"{_hhmm(s1)}-{_hhmm(e1)}",
            "shift2": f"{_hhmm(s2)}-{_hhmm(e2)}" if s2 else None,
            "is_global": target is None,
            "employee_id": target,
            "replaced": replaced,
            "affected_appointments": affected,
        }),
    )
    return _special_out(row, current_user, SpecialScheduleSaved, replaced=replaced, affected_appointments=affected)


@router.delete("/special-schedules/{special_id}", response_model=SpecialScheduleDeleted)
def delete_special_schedule(
    special_id: ItemId,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    business_id = current_business_id(current_user)
    row = db.query(SpecialSchedule).filter(SpecialSchedule.id == special_id,
                                           SpecialSchedule.business_id == business_id).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Horario especial no encontrado.")

    if current_user.role != UserRole.OWNER:
        if row.employee_id is None:
            raise _rbac_global(request, current_user, "borrar", row.date)
        if row.employee_id != current_user.id:
            sec_logger.warning(
                f"Intento IDOR: {current_user.username} intentó borrar el horario especial {special_id} ajeno",
                extra=log_extra(request, current_user.id, "IDOR_ATTEMPT_SPECIAL_SCHEDULE_DELETE",
                                {"target_special_schedule_id": special_id, "owner_id": row.employee_id}),
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="No tenés permisos para eliminar el horario especial de otro barbero.")

    target, date_str = row.employee_id, row.date
    _lock_for(db, target)
    deleted = db.query(SpecialSchedule).filter(SpecialSchedule.id == special_id).delete(synchronize_session=False)
    if not deleted:                       # lo borró otro mientras esperábamos el bloqueo
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Horario especial no encontrado.")
    affected = appointments_outside(db, business_id, date_str, target)
    db.commit()

    sec_logger.info(
        f"Horario especial {special_id} eliminado por {current_user.username}",
        extra=log_extra(request, current_user.id, "SPECIAL_SCHEDULE_DELETED", {
            "special_schedule_id": special_id,
            "date": date_str,
            "is_global": target is None,
            "employee_id": target,
            "affected_appointments": affected,
        }),
    )
    return SpecialScheduleDeleted(message="Horario especial eliminado.", affected_appointments=affected)

# ==========================================
# ENDPOINT DE MÉTRICAS Y FACTURACIÓN
# ==========================================

@router.get("/metrics", response_model=MetricsResponse)
def get_metrics(
    request: Request,
    period: Literal["today", "week", "month"] = Query("month", description="Período: today, week o month"),
    employee_id: Optional[int] = Query(None, ge=1, description="Filtro de barbero (Solo propio ID o None para Todo el Local)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_staff)
):
    # 1. Regla de privacidad y Anti-IDOR:
    # Ningún usuario (ni siquiera el dueño) puede pedir métricas individuales de otro barbero.
    if employee_id is not None and employee_id != current_user.id:
        sec_logger.warning(
            f"Intento de acceso a métricas individuales ajenas por {current_user.username} (target ID {employee_id})",
            extra=log_extra(request, current_user.id, "IDOR_ATTEMPT_METRICS_ACCESS",
                            {"target_employee_id": employee_id, "period": period, "role": current_user.role.value}),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo podés consultar tus propias métricas individuales o el total del local."
        )

    if current_user.role == UserRole.EMPLOYEE:
        effective_employee_id = current_user.id
    else:
        # Si es OWNER: employee_id == current_user.id (Mis Métricas) o None (Todo el Local)
        effective_employee_id = employee_id

    # 2. Rango de fechas en formato ISO (YYYY-MM-DD), con el "ahora" del negocio (3f), no el del servidor
    now_dt = catalog.now_local()
    today = now_dt.date()
    today_str = today.isoformat()
    now_minutes = now_dt.hour * 60 + now_dt.minute

    if period == "today":
        start_date = today
        end_date = today
    elif period == "week":
        start_date = today - timedelta(days=today.weekday())
        end_date = start_date + timedelta(days=6)
    else:
        start_date = today.replace(day=1)
        last_day = calendar.monthrange(today.year, today.month)[1]
        end_date = today.replace(day=last_day)

    start_date_str = start_date.isoformat()
    end_date_str = end_date.isoformat()

    # 3. Consulta de turnos confirmados en el período (exclusivamente de barberos activos)
    query = db.query(Appointment).join(
        User, Appointment.employee_id == User.id
    ).filter(
        User.is_active == True,
        Appointment.date >= start_date_str,
        Appointment.date <= end_date_str,
        Appointment.status == "confirmed"
    )

    if effective_employee_id is not None:
        query = query.filter(Appointment.employee_id == effective_employee_id)

    appointments = query.all()

    # 4. Cálculo de KPIs y clasificación para gráficos
    total_appointments = len(appointments)
    completed_appointments = 0
    pending_appointments = 0
    real_revenue = 0
    pending_revenue = 0

    enriched_appts = []
    for appt in appointments:
        appt_start_min = _time_str_to_minutes(appt.time) if appt.time else 0
        is_completed = (appt.date < today_str) or (appt.date == today_str and appt_start_min <= now_minutes)
        appt_price = getattr(appt, "price", 0) or 0

        if is_completed:
            completed_appointments += 1
            real_revenue += appt_price
        else:
            pending_appointments += 1
            pending_revenue += appt_price

        enriched_appts.append({
            "date": appt.date,
            "start_min": appt_start_min,
            "price": appt_price,
            "is_completed": is_completed
        })

    total_revenue = real_revenue + pending_revenue

    # 5. Armado de serie temporal para el gráfico de barras
    chart_series: List[ChartPointItem] = []

    if period == "today":
        time_blocks = [
            ("Mañana", "08 a 12h", 0, 12 * 60 + 59),
            ("Mediodía", "13 a 15h", 13 * 60, 15 * 60 + 59),
            ("Tarde", "16 a 19h", 16 * 60, 19 * 60 + 59),
            ("Noche", "20 a 23h", 20 * 60, 23 * 60 + 59),
        ]
        for label, sublabel, min_start, min_end in time_blocks:
            b_real = sum(a["price"] for a in enriched_appts if min_start <= a["start_min"] <= min_end and a["is_completed"])
            b_pend = sum(a["price"] for a in enriched_appts if min_start <= a["start_min"] <= min_end and not a["is_completed"])
            b_cnt = sum(1 for a in enriched_appts if min_start <= a["start_min"] <= min_end)
            chart_series.append(ChartPointItem(
                label=label,
                sublabel=sublabel,
                real_revenue=b_real,
                pending_revenue=b_pend,
                total_revenue=b_real + b_pend,
                appointments=b_cnt
            ))

    elif period == "week":
        day_labels = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
        for i in range(7):
            d_obj = start_date + timedelta(days=i)
            d_iso = d_obj.isoformat()
            d_sub = f"{d_obj.day:02d}/{d_obj.month:02d}"
            b_real = sum(a["price"] for a in enriched_appts if a["date"] == d_iso and a["is_completed"])
            b_pend = sum(a["price"] for a in enriched_appts if a["date"] == d_iso and not a["is_completed"])
            b_cnt = sum(1 for a in enriched_appts if a["date"] == d_iso)
            chart_series.append(ChartPointItem(
                label=day_labels[i],
                sublabel=d_sub,
                real_revenue=b_real,
                pending_revenue=b_pend,
                total_revenue=b_real + b_pend,
                appointments=b_cnt
            ))

    else:  # month (agrupado en semanas del mes)
        last_day_num = end_date.day
        week_ranges = [
            ("Sem 1", 1, 7),
            ("Sem 2", 8, 14),
            ("Sem 3", 15, 21),
            ("Sem 4", 22, 28),
        ]
        if last_day_num > 28:
            week_ranges.append(("Sem 5", 29, last_day_num))

        for label, d_start, d_end in week_ranges:
            sublabel = f"{d_start:02d}-{d_end:02d}"
            b_real = 0
            b_pend = 0
            b_cnt = 0
            for a in enriched_appts:
                day_num = int(a["date"].split("-")[2])
                if d_start <= day_num <= d_end:
                    b_cnt += 1
                    if a["is_completed"]:
                        b_real += a["price"]
                    else:
                        b_pend += a["price"]

            chart_series.append(ChartPointItem(
                label=label,
                sublabel=sublabel,
                real_revenue=b_real,
                pending_revenue=b_pend,
                total_revenue=b_real + b_pend,
                appointments=b_cnt
            ))

    sec_logger.info(
        f"Métricas consultadas por {current_user.username} ({period})",
        extra=log_extra(request, current_user.id, "METRICS_VIEWED", {
            "period": period,
            "filter_employee_id": effective_employee_id
        }),
    )

    return MetricsResponse(
        period=period,
        start_date=start_date_str,
        end_date=end_date_str,
        filter_employee_id=effective_employee_id,
        total_appointments=total_appointments,
        completed_appointments=completed_appointments,
        pending_appointments=pending_appointments,
        real_revenue=real_revenue,
        pending_revenue=pending_revenue,
        total_revenue=total_revenue,
        chart_series=chart_series
    )