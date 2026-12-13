const API_URL = window.location.origin.includes('file://') 
    ? 'http://127.0.0.1:8000' 
    : window.location.origin;
let allAppointmentsCache = [];
let currentUser = null;
let currentWeekOffset = 0;
let workingDaysConfig = {
    my_working_days: [0, 1, 2, 3, 4, 5],
    team_working_days: [0, 1, 2, 3, 4, 5],
    my_special_dates: [],                   // Bloque HE: fechas con horario especial (se muestran en la agenda)
    team_special_dates: []
};

let currentMetricsPeriod = 'month';
let currentMetricsEmployeeId = '';
let metricsBarbersLoaded = false;

function formatLocalDate(d) {
    const year = d.getFullYear();
    const month = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${year}-${month}-${day}`;
}

// "Ahora" del negocio (Bloque 4, #46): lo manda el servidor en el header X-Business-Now de GET /admin/appointments
// (hora local del negocio, sin zona: "2026-11-18T14:05:00"). Se guarda junto con performance.now() para que siga
// corriendo entre una carga y otra. Sin ese dato (antes de la primera carga), se usa la hora del navegador.
let businessClock = null;

function setBusinessClock(header) {
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})$/.exec(String(header || ''));
    if (!m) return;
    const [, y, mo, d, h, mi, se] = m.map(Number);
    businessClock = { utcMs: Date.UTC(y, mo - 1, d, h, mi, se), at: performance.now() };
}

// Un Date con los campos (año, mes, día, hora, minuto) del negocio. Las cuentas se hacen en UTC para que un
// cambio de horario del navegador no corra la hora.
function businessNow() {
    if (!businessClock) return new Date();
    const t = new Date(businessClock.utcMs + (performance.now() - businessClock.at));
    return new Date(t.getUTCFullYear(), t.getUTCMonth(), t.getUTCDate(), t.getUTCHours(), t.getUTCMinutes(), t.getUTCSeconds());
}

function formatARS(amount) {
    return '$' + Number(amount || 0).toLocaleString('es-AR');
}

function formatCompactARS(amount) {
    const n = Number(amount || 0);
    if (n === 0) return '$0';
    if (n >= 1000000) return '$' + (n / 1000000).toFixed(1).replace('.0', '') + 'M';
    if (n >= 1000) return '$' + Math.round(n / 1000) + 'k';
    return '$' + n;
}

document.addEventListener('DOMContentLoaded', async () => {
    document.getElementById('metricsBarberFilter')?.addEventListener('change', (e) => {
        currentMetricsEmployeeId = e.target.value;
        loadMetricsData();
    });

    const token = localStorage.getItem('access_token');
    if (token) {
        await initSession(token);
    }

    const excDateInput = document.getElementById('excDate');
    if (excDateInput) {
        const today = formatLocalDate(new Date());
        excDateInput.min = today;
        excDateInput.value = today;
    }

    document.getElementById('onlyTodayCheck')?.addEventListener('change', (e) => {
        if (e.target.checked) {
            currentWeekOffset = 0;
        }
        renderAgenda(allAppointmentsCache);
    });

    document.getElementById('onlyMineCheck')?.addEventListener('change', () => {
        renderAgenda(allAppointmentsCache);
    });
});

async function initSession(token) {
    const ok = await loadCurrentUser(token);
    if (ok === 'expired') return sessionExpired();
    if (!ok) return logout();
    await loadWorkingDaysConfig(token);
    showDashboard();
    await fetchAppointments(token);
}

async function loadCurrentUser(token) {
    try {
        const res = await fetch(`${API_URL}/admin/me`, {
            headers: { 'Authorization': `Bearer ${token}` }
        });
        if (res.status === 401) return 'expired';
        if (!res.ok) return false;

        currentUser = await res.json();

        const userBadge = document.getElementById('loggedUserName');
        if (userBadge && currentUser.name) {
            userBadge.textContent = currentUser.name;
            userBadge.style.display = 'inline-flex';
        }

        const isOwner = String(currentUser.role || '').toLowerCase() === 'owner';
        const onlyMineControl = document.getElementById('onlyMineControl');
        const onlyMineCheck = document.getElementById('onlyMineCheck');

        if (onlyMineControl) {
            if (isOwner) {
                onlyMineControl.hidden = false;
                onlyMineControl.style.setProperty('display', 'inline-flex', 'important');
            } else {
                onlyMineControl.hidden = true;
                onlyMineControl.style.setProperty('display', 'none', 'important');
            }
        }
        if (onlyMineCheck) {
            onlyMineCheck.checked = false;
        }

        if (isOwner && !currentMetricsEmployeeId) {
            currentMetricsEmployeeId = String(currentUser.id);
        }

        return true;
    } catch (e) {
        console.error("Error obteniendo perfil:", e);
        return false;
    }
}

async function loadWorkingDaysConfig(token) {
    try {
        const res = await fetch(`${API_URL}/admin/working-days`, {
            headers: { 'Authorization': `Bearer ${token}` }
        });
        if (res.status === 401) return sessionExpired();
        if (res.ok) {
            workingDaysConfig = await res.json();
        }
    } catch (e) {
        console.error("Error obteniendo días laborales:", e);
    }
}

// ==========================================
// NAVEGACIÓN DE SEMANAS (LUNES A DOMINGO)
// ==========================================

function getWeekDaysArray(weekOffset = 0) {
    const now = businessNow();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const currentDayIndex = (today.getDay() + 6) % 7;

    const monday = new Date(today);
    monday.setDate(today.getDate() - currentDayIndex + (weekOffset * 7));

    const days = [];
    for (let i = 0; i < 7; i++) {
        const d = new Date(monday);
        d.setDate(monday.getDate() + i);
        days.push({
            dateObj: d,
            dateStr: formatLocalDate(d),
            dayOfWeek: i
        });
    }
    return days;
}

function getActiveWorkingDays() {
    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const showAllShop = document.getElementById('onlyMineCheck')?.checked;
    return (isOwner && showAllShop)
        ? workingDaysConfig.team_working_days
        : workingDaysConfig.my_working_days;
}

// Los turnos que se ven en la agenda: el dueño sin "Todo el local" ve solo los suyos.
function visibleAppointments(appointments) {
    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const showAllShop = document.getElementById('onlyMineCheck')?.checked;
    return (isOwner && !showAllShop && currentUser)
        ? appointments.filter(app => app.employee_id === currentUser.id)
        : appointments;
}

// Bloque HE (D1): fechas que se muestran aunque ese día de la semana no esté en el horario semanal:
// las que tienen un horario especial que aplica y las que tienen turnos (por ejemplo, un domingo especial).
function getExtraAgendaDates() {
    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const showAllShop = document.getElementById('onlyMineCheck')?.checked;
    const special = (isOwner && showAllShop)
        ? workingDaysConfig.team_special_dates
        : workingDaysConfig.my_special_dates;
    const dates = new Set(Array.isArray(special) ? special.map(String) : []);
    visibleAppointments(allAppointmentsCache || []).forEach(app => dates.add(String(app.date)));
    return dates;
}

function isAgendaDay(dayInfo, activeWorkingDays, extraDates) {
    return activeWorkingDays.includes(dayInfo.dayOfWeek) || extraDates.has(dayInfo.dateStr);
}

function getMinWeekOffset(activeWorkingDays, onlyToday) {
    if (onlyToday) return 0;

    const todayStr = formatLocalDate(businessNow());
    const currentWeekDays = getWeekDaysArray(0);
    const extraDates = getExtraAgendaDates();

    const hasRemainingWorkingDays = currentWeekDays.some(
        d => d.dateStr >= todayStr && isAgendaDay(d, activeWorkingDays, extraDates)
    );

    return hasRemainingWorkingDays ? 0 : 1;
}

function changeWeek(delta) {
    const onlyTodayCheck = document.getElementById('onlyTodayCheck');
    const activeWorkingDays = getActiveWorkingDays();

    if (delta > 0 && onlyTodayCheck && onlyTodayCheck.checked) {
        onlyTodayCheck.checked = false;
    }

    const minOffset = getMinWeekOffset(activeWorkingDays, onlyTodayCheck?.checked);
    const nextOffset = currentWeekOffset + delta;

    if (nextOffset < minOffset) return;

    currentWeekOffset = nextOffset;
    renderAgenda(allAppointmentsCache);
}

function resetToCurrentWeek() {
    const onlyToday = document.getElementById('onlyTodayCheck')?.checked;
    const activeWorkingDays = getActiveWorkingDays();
    currentWeekOffset = getMinWeekOffset(activeWorkingDays, onlyToday);
    renderAgenda(allAppointmentsCache);
}

// ==========================================
// LOGIN Y CARGA DE TURNOS
// ==========================================

// Mensajes del login: dentro del formulario (#loginError), con textContent. Sin alert().
const LOGIN_MESSAGES = {
    expired: 'Tu sesión venció. Entrá de nuevo.',
    429: 'Demasiados intentos. Probá de nuevo en unos minutos.',
    403: 'Esta cuenta está desactivada.',
    bad: 'Usuario o contraseña incorrectos.',
    network: 'No se pudo conectar con el servidor. Probá de nuevo.',
};

function showLoginMessage(text) {
    const el = document.getElementById('loginError');
    if (!el) return;
    el.textContent = text || '';
    el.hidden = !text;
}

// Al cargar: si venimos de una sesión vencida, se avisa una sola vez
(function showPendingLoginNotice() {
    let notice = null;
    try {
        notice = sessionStorage.getItem('login_notice');
        sessionStorage.removeItem('login_notice');
    } catch (e) { /* sin sessionStorage: no hay aviso, igual queda el login */ }
    if (notice === 'expired') showLoginMessage(LOGIN_MESSAGES.expired);
})();

document.getElementById('loginForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    showLoginMessage('');
    const formData = new URLSearchParams();
    formData.append('username', document.getElementById('username').value);
    formData.append('password', document.getElementById('password').value);

    try {
        const response = await fetch(`${API_URL}/auth/login`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: formData
        });
        if (response.ok) {
            const data = await response.json();
            localStorage.setItem('access_token', data.access_token);
            await initSession(data.access_token);
        } else if (response.status === 429) {
            showLoginMessage(LOGIN_MESSAGES[429]);
        } else if (response.status === 403) {
            showLoginMessage(LOGIN_MESSAGES[403]);
        } else {
            showLoginMessage(LOGIN_MESSAGES.bad);
        }
    } catch (error) {
        showLoginMessage(LOGIN_MESSAGES.network);
    }
});

async function fetchAppointments(token) {
    try {
        const response = await fetch(`${API_URL}/admin/appointments`, {
            headers: { 'Authorization': `Bearer ${token}` }
        });
        if (response.status === 401) return sessionExpired();
        // Otro error (500, 502...): se avisa y la sesión sigue (#49). Solo el 401 manda al login.
        if (!response.ok) return showAgendaError();
        const appointments = await response.json();
        const firstClock = !businessClock;
        setBusinessClock(response.headers.get('X-Business-Now'));
        // La primera vez que llega la hora del negocio, la semana se vuelve a elegir con ESA hora: antes se dibujó
        // con la del navegador (showDashboard), que puede ser otro día (por ejemplo, un domingo que salta a la
        // semana siguiente).
        if (firstClock && businessClock) currentWeekOffset = 0;
        allAppointmentsCache = appointments;
        renderAgenda(appointments);
    } catch (error) {
        showAgendaError();                      // sin conexión o respuesta que no es JSON
    }
}

function showAgendaError() {
    document.getElementById('agendaContent').textContent = 'Error al cargar.';
}

// Estado para mostrar (Bloque 4). "Completado" no está en la base: es un turno confirmado que ya terminó
// (inicio + duración) según la hora del negocio.
const APPT_ORDER = { upcoming: 0, completed: 1, cancelled: 2 };

function startMinutes(app) {
    const [h, m] = String(app.time).split(':').map(Number);
    return (h * 60) + m;
}

function appointmentState(app, todayStr, nowMinutes) {
    if (app.status === 'cancelled') return 'cancelled';
    const end = startMinutes(app) + (Number(app.duration) || 30);
    if (app.date < todayStr || (app.date === todayStr && end <= nowMinutes)) return 'completed';
    return 'upcoming';
}

// Escapa TODO lo que viene del servidor antes de meterlo en innerHTML (anti-XSS). Los números van con Number().
// tests/test_bloque3.py controla que en panel.js ningún dato del servidor entre crudo a un template.
function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function renderAgenda(appointments) {
    const container = document.getElementById('agendaContent');
    container.innerHTML = '';

    const onlyToday = document.getElementById('onlyTodayCheck')?.checked;
    const now = businessNow();
    const todayStr = formatLocalDate(now);
    const nowMinutes = (now.getHours() * 60) + now.getMinutes();

    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const activeWorkingDays = getActiveWorkingDays();

    const minOffset = getMinWeekOffset(activeWorkingDays, onlyToday);
    if (currentWeekOffset < minOffset) {
        currentWeekOffset = minOffset;
    }

    const weekDays = getWeekDaysArray(currentWeekOffset);
    const mondayObj = weekDays[0].dateObj;
    const sundayObj = weekDays[6].dateObj;

    const formatShort = (d) => `${String(d.getDate()).padStart(2, '0')}/${String(d.getMonth() + 1).padStart(2, '0')}`;
    const subtitleEl = document.getElementById('weekSubtitle');
    if (subtitleEl) {
        subtitleEl.textContent = `SEMANA DEL ${formatShort(mondayObj)} AL ${formatShort(sundayObj)}`;
    }

    const prevBtn = document.getElementById('prevWeekBtn');
    if (prevBtn) prevBtn.disabled = (currentWeekOffset <= minOffset);

    const resetBtn = document.getElementById('resetWeekBtn');
    if (resetBtn) {
        resetBtn.style.display = (currentWeekOffset > minOffset) ? 'inline-block' : 'none';
    }

    const filteredAppts = visibleAppointments(appointments);
    const extraDates = getExtraAgendaDates();

    const groupedByDate = {};
    filteredAppts.forEach(app => {
        if (!groupedByDate[app.date]) groupedByDate[app.date] = [];
        groupedByDate[app.date].push(app);
    });

    const diasSemanaNombres = ['Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo'];
    let visibleDaysCount = 0;

    weekDays.forEach(dayInfo => {
        const { dateObj, dateStr, dayOfWeek } = dayInfo;

        if (dateStr < todayStr) return;
        if (onlyToday && dateStr !== todayStr) return;
        if (!onlyToday && !isAgendaDay(dayInfo, activeWorkingDays, extraDates)) return;

        visibleDaysCount++;
        const isToday = (dateStr === todayStr);
        const dayLabel = `${diasSemanaNombres[dayOfWeek]} ${formatShort(dateObj)}${isToday ? ' (Hoy)' : ''}`;
        // Dentro del día: primero los que vienen, después los completados y al final los cancelados (cada grupo por hora)
        const dayApps = (groupedByDate[dateStr] || [])
            .map(app => ({ app, state: appointmentState(app, todayStr, nowMinutes) }))
            .sort((a, b) => (APPT_ORDER[a.state] - APPT_ORDER[b.state]) || (startMinutes(a.app) - startMinutes(b.app)));

        let dayHtml = `
        <div class="day-group">
            <div class="day-title ${isToday ? 'day-title-today' : ''}">${dayLabel}</div>
            <div class="day-appointments-box">
        `;

        if (dayApps.length === 0) {
            dayHtml += `
                <div class="empty-day-row">
                    Sin turnos reservados
                </div>
            `;
        } else {
            dayApps.forEach(({ app, state }) => {
                const durationMin = Number(app.duration) || 30;
                const totalEndMinutes = startMinutes(app) + durationMin;
                const endH = Math.floor(totalEndMinutes / 60) % 24;
                const endM = totalEndMinutes % 60;
                const endTime = `${String(endH).padStart(2, '0')}:${String(endM).padStart(2, '0')}`;

                const barberBadge = (isOwner && app.employee_name)
                    ? `<span class="barber-tag">${escapeHtml(app.employee_name)}</span>`
                    : '';
                const isCancelled = state === 'cancelled';
                const isCompleted = state === 'completed';
                const safePhone = String(app.client_phone || '').replace(/\D/g, '');
                const safeId = Number(app.id);

                // Precio final congelado al reservar y, si tuvo, el descuento: solo lectura (3f).
                // Los dos vienen de la base: van por escapeHtml. Turnos viejos sin descuento: solo el precio.
                const discountName = String(app.discount_name || '').trim();
                const priceText = formatARS(app.price) + (discountName ? ` · ${discountName}` : '');
                const priceBadgeHtml = `<span class="price-tag">${escapeHtml(priceText)}</span>`;

                // Cancelado: sin precio (3f) y con quién lo canceló. Sin nombre = lo canceló el cliente por WhatsApp.
                const cancelledText = app.cancelled_by_name
                    ? `Cancelado por ${escapeHtml(app.cancelled_by_name)}`
                    : 'Canceló por WhatsApp';
                const statusHtml = isCancelled
                    ? `<span class="cancelled-tag">${cancelledText}</span>`
                    : (isCompleted ? '<span class="completed-tag">Completado</span>' : '') + priceBadgeHtml;
                const stateClass = isCancelled ? 'appt-cancelled' : (isCompleted ? 'appt-completed' : '');

                dayHtml += `
                    <div class="appointment-item ${stateClass}">
                        <div class="appt-details">
                            <h3 class="appt-time">${escapeHtml(String(app.time).substring(0, 5))} - ${endTime}</h3>
                            <div class="name">${escapeHtml(app.client_name)}</div>
                            <div class="service-meta">
                                <span class="service">${escapeHtml(app.service)}</span>
                                ${statusHtml}
                                ${barberBadge}
                            </div>
                        </div>
                        <div class="appt-actions">
                            <button class="btn-wpp" onclick="abrirWpp('${safePhone}')">WhatsApp</button>
                            ${isCancelled ? '' : `<button class="btn-cancel" onclick="cancelarTurno(${safeId})">Cancelar</button>`}
                        </div>
                    </div>
                `;
            });
        }

        dayHtml += `
            </div>
        </div>`;
        container.innerHTML += dayHtml;
    });

    if (visibleDaysCount === 0) {
        container.innerHTML = '<p style="color:#64748b; text-align:center; padding: 20px 0;">No hay días laborables configurados para mostrar.</p>';
    }
}

function abrirWpp(phone) {
    window.open(`https://wa.me/549${phone}`, '_blank');
}

async function cancelarTurno(id) {
    if (!confirm('¿Seguro que querés cancelar este turno? No se puede deshacer y el cliente no recibe aviso: avisale vos por WhatsApp.')) return;

    const token = localStorage.getItem('access_token');
    try {
        const response = await fetch(`${API_URL}/admin/appointments/${id}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${token}` }
        });
        if (response.status === 401) return sessionExpired();
        if (response.ok) {
            fetchAppointments(token);
        } else if (response.status === 409) {
            alert('Ese turno ya estaba cancelado.');   // lo canceló otro (o el cliente) mientras tanto
            fetchAppointments(token);
        } else {
            alert('No se pudo cancelar el turno.');
        }
    } catch (err) {
        alert('Error de conexión.');
    }
}

function hideAllSections() {
    document.getElementById('loginSection').style.display = 'none';
    document.getElementById('dashboardSection').style.display = 'none';
    document.getElementById('servicesSection').style.display = 'none';
    document.getElementById('scheduleSection').style.display = 'none';
    document.getElementById('exceptionsSection').style.display = 'none';
    document.getElementById('metricsSection').style.display = 'none';
}

function showDashboard() {
    hideAllSections();
    document.getElementById('dashboardSection').style.display = 'block';
    document.getElementById('logoutBtn').style.display = 'block';
    if (allAppointmentsCache.length >= 0 && currentUser) {
        renderAgenda(allAppointmentsCache);
    }
}

function logout() {
    localStorage.removeItem('access_token');
    currentUser = null;
    window.location.reload();
}

// La API dijo 401 (token vencido, inválido o de antes del cambio a 24 h): al login, con aviso.
function sessionExpired() {
    try {
        sessionStorage.setItem('login_notice', 'expired');
    } catch (e) { /* sin sessionStorage: vuelve al login sin el aviso */ }
    logout();
}

// ==========================================
// VISTA MÉTRICAS Y FACTURACIÓN
// ==========================================

async function showMetrics() {
    hideAllSections();
    document.getElementById('metricsSection').style.display = 'block';

    const token = localStorage.getItem('access_token');
    if (!currentUser && token) {
        await loadCurrentUser(token);
    }

    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const barberSelect = document.getElementById('metricsBarberFilter');

    if (barberSelect) {
        barberSelect.style.display = isOwner ? 'inline-block' : 'none';
    }

    if (isOwner && !metricsBarbersLoaded) {
        loadBarbersForMetricsFilter();
    }

    await loadMetricsData();
}

function loadBarbersForMetricsFilter() {
    const barberSelect = document.getElementById('metricsBarberFilter');
    if (!barberSelect || !currentUser) return;

    barberSelect.innerHTML = '';

    // 1. Por defecto: únicamente las métricas propias del dueño (Maxi)
    const ownerOpt = document.createElement('option');
    ownerOpt.value = String(currentUser.id);
    ownerOpt.textContent = `💈 ${currentUser.name} (Mis Métricas)`;
    barberSelect.appendChild(ownerOpt);

    // 2. Opción global de todo el local (sin desglose individual de empleados)
    const allOpt = document.createElement('option');
    allOpt.value = 'all';
    allOpt.textContent = '🏢 Todo el Local';
    barberSelect.appendChild(allOpt);

    if (!currentMetricsEmployeeId) {
        currentMetricsEmployeeId = String(currentUser.id);
    }
    barberSelect.value = currentMetricsEmployeeId;
    metricsBarbersLoaded = true;
}

function changeMetricsPeriod(period) {
    currentMetricsPeriod = period;
    document.querySelectorAll('.period-btn').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.period === period);
    });
    loadMetricsData();
}

async function loadMetricsData() {
    const token = localStorage.getItem('access_token');
    if (!token) return;

    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const params = new URLSearchParams({ period: currentMetricsPeriod });

    // Si es dueño y eligió sus propias métricas, envía su ID; si eligió 'all', pide Todo el Local
    if (isOwner && currentMetricsEmployeeId && currentMetricsEmployeeId !== 'all') {
        params.append('employee_id', currentMetricsEmployeeId);
    }

    try {
        const res = await fetch(`${API_URL}/admin/metrics?${params.toString()}`, {
            headers: { 'Authorization': `Bearer ${token}` }
        });

        if (res.status === 401) return sessionExpired();
        if (!res.ok) {
            console.error("Error obteniendo métricas:", res.status);
            return;
        }

        const data = await res.json();
        renderMetricsDashboard(data);
    } catch (err) {
        console.error("Error de conexión al cargar métricas:", err);
    }
}

function renderMetricsDashboard(data) {
    const formatDateDMY = (isoStr) => {
        const [y, m, d] = isoStr.split('-');
        return `${d}/${m}/${y}`;
    };

    const rangeEl = document.getElementById('metricsDateRange');
    if (rangeEl) {
        rangeEl.textContent = (data.start_date === data.end_date)
            ? `HOY (${formatDateDMY(data.start_date)})`
            : `DEL ${formatDateDMY(data.start_date)} AL ${formatDateDMY(data.end_date)}`;
    }

    document.getElementById('kpiTotalRevenue').textContent = formatARS(data.total_revenue);
    document.getElementById('kpiRealRevenue').textContent = `Cobrado: ${formatARS(data.real_revenue)}`;
    document.getElementById('kpiPendingRevenue').textContent = `En agenda: ${formatARS(data.pending_revenue)}`;

    document.getElementById('kpiTotalAppts').textContent = data.total_appointments;
    document.getElementById('kpiApptsDetail').textContent =
        `${data.completed_appointments} completados · ${data.pending_appointments} pendientes`;

    renderRevenueBarChart(data.chart_series || []);
    renderDonutCharts(data);
}

function renderRevenueBarChart(series) {
    const container = document.getElementById('revenueBarChart');
    if (!container) return;

    if (!series.length) {
        container.innerHTML = '<p class="empty-exceptions">Sin datos para graficar en este período.</p>';
        return;
    }

    const maxRevenue = Math.max(...series.map(item => item.total_revenue), 1);

    container.innerHTML = series.map(item => {
        const totalPct = item.total_revenue > 0
            ? Math.max(Math.round((item.total_revenue / maxRevenue) * 100), 8)
            : 0;
        const realSharePct = item.total_revenue > 0
            ? Math.round((item.real_revenue / item.total_revenue) * 100)
            : 0;
        const pendingSharePct = 100 - realSharePct;

        return `
            <div class="bar-col">
                <div class="bar-top-value">${formatCompactARS(item.total_revenue)}</div>
                <div class="bar-track-vertical">
                    <div class="bar-stack" style="height: ${totalPct}%;">
                        <div class="bar-segment-pending" style="height: ${pendingSharePct}%;" title="En agenda: ${formatARS(item.pending_revenue)}"></div>
                        <div class="bar-segment-real" style="height: ${realSharePct}%;" title="Cobrado: ${formatARS(item.real_revenue)}"></div>
                    </div>
                </div>
                <div class="bar-bottom-label">${escapeHtml(item.label)}</div>
                <div class="bar-bottom-sub">${Number(item.appointments) || 0} t.</div>
            </div>
        `;
    }).join('');
}

function renderDonutCharts(data) {
    const container = document.getElementById('donutsContainer');
    if (!container) return;

    const revPct = data.total_revenue > 0
        ? Math.round((data.real_revenue / data.total_revenue) * 100)
        : 0;

    const apptPct = data.total_appointments > 0
        ? Math.round((data.completed_appointments / data.total_appointments) * 100)
        : 0;

    container.innerHTML = `
        <div class="donut-box">
            <svg viewBox="0 0 36 36" class="donut-svg">
                <path class="donut-ring"
                    d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831" />
                <path class="donut-segment-emerald"
                    stroke-dasharray="${revPct}, 100"
                    d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831" />
                <text x="18" y="20.5" class="donut-center-text">${revPct}%</text>
            </svg>
            <div class="donut-info">
                <span class="donut-title">Caja Cobrada</span>
                <span class="donut-sub">${formatARS(data.real_revenue)} de ${formatARS(data.total_revenue)}</span>
            </div>
        </div>

        <div class="donut-box">
            <svg viewBox="0 0 36 36" class="donut-svg">
                <path class="donut-ring"
                    d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831" />
                <path class="donut-segment-violet"
                    stroke-dasharray="${apptPct}, 100"
                    d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831" />
                <text x="18" y="20.5" class="donut-center-text">${apptPct}%</text>
            </svg>
            <div class="donut-info">
                <span class="donut-title">Turnos Completados</span>
                <span class="donut-sub">${Number(data.completed_appointments) || 0} de ${Number(data.total_appointments) || 0} turnos</span>
            </div>
        </div>
    `;
}

// ==========================================
// VISTA SERVICIOS (CATÁLOGO Y DESCUENTOS DEL DUEÑO + MIS SERVICIOS DE CADA BARBERO)
// "Servicios del local" y "Descuentos" están en js/owner-catalog.js (loadOwnerCatalog, solo dueño)
// "Mis servicios" está en js/my-services.js (loadMyServices)
// ==========================================

async function showServices() {
    hideAllSections();
    document.getElementById('servicesSection').style.display = 'block';

    const token = localStorage.getItem('access_token');
    if (!currentUser && token) {
        await loadCurrentUser(token);
    }

    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const empNavPills = document.getElementById('empServicesNavPills');

    ['ownerServicesCard', 'ownerDiscountsCard'].forEach(id => {
        const card = document.getElementById(id);
        if (card) card.hidden = !isOwner;
    });
    if (empNavPills) {
        empNavPills.style.display = isOwner ? 'none' : 'flex';
    }

    const loads = [loadMyServices()];
    if (isOwner) loads.push(loadOwnerCatalog());
    await Promise.all(loads);
}

// ==========================================
// GESTIÓN DE HORARIO HABITUAL
// ==========================================

const dayNames = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"];

function generateTimeOptions() {
    let options = '<option value="">--:--</option>';
    for (let i = 7; i <= 23; i++) {
        const hour = i.toString().padStart(2, '0');
        options += `<option value="${hour}:00">${hour}:00</option>`;
        options += `<option value="${hour}:30">${hour}:30</option>`;
    }
    return options;
}

function renderScheduleForm() {
    const container = document.getElementById('daysContainer');
    container.innerHTML = '';
    const timeOpts = generateTimeOptions();

    dayNames.forEach((day, index) => {
        const row = document.createElement('div');
        row.className = 'schedule-day-item';
        row.id = `day-row-${index}`;

        row.innerHTML = `
            <div class="schedule-day-header">
                <label class="schedule-day-toggle" for="check-${index}">
                    <input type="checkbox" id="check-${index}" class="day-checkbox" data-day="${index}" checked>
                    <span class="day-name-text">${day}</span>
                </label>
                <span id="status-badge-${index}" class="day-status-badge active">Atiende</span>
            </div>

            <div class="schedule-shifts-wrapper" id="shifts-wrap-${index}">
                <div class="shift-line">
                    <span class="shift-tag">1° Turno</span>
                    <div class="shift-selects">
                        <select id="s1-start-${index}" class="time-input">${timeOpts}</select>
                        <span class="shift-sep">a</span>
                        <select id="s1-end-${index}" class="time-input">${timeOpts}</select>
                    </div>
                </div>

                <div class="shift-line">
                    <span class="shift-tag">2° Turno</span>
                    <div class="shift-selects">
                        <select id="s2-start-${index}" class="time-input">${timeOpts}</select>
                        <span class="shift-sep">a</span>
                        <select id="s2-end-${index}" class="time-input">${timeOpts}</select>
                    </div>
                </div>
            </div>
        `;
        container.appendChild(row);
    });

    document.querySelectorAll('.day-checkbox').forEach(checkbox => {
        checkbox.addEventListener('change', function () {
            const idx = this.getAttribute('data-day');
            const row = document.getElementById(`day-row-${idx}`);
            const badge = document.getElementById(`status-badge-${idx}`);
            const timeInputs = row.querySelectorAll('.time-input');

            if (this.checked) {
                row.classList.remove('day-off');
                badge.textContent = 'Atiende';
                badge.classList.add('active');
                timeInputs.forEach(input => input.disabled = false);
            } else {
                row.classList.add('day-off');
                badge.textContent = 'Franco';
                badge.classList.remove('active');
                timeInputs.forEach(input => {
                    input.disabled = true;
                    input.value = '';
                });
            }
        });
    });
}

async function showSchedule() {
    hideAllSections();
    document.getElementById('scheduleSection').style.display = 'block';

    renderScheduleForm();

    const token = localStorage.getItem('access_token');

    try {
        const response = await fetch(`${API_URL}/admin/schedule`, {
            method: 'GET',
            headers: { 'Authorization': `Bearer ${token}` }
        });

        if (response.status === 401) return sessionExpired();
        if (response.ok) {
            const horariosGuardados = await response.json();

            horariosGuardados.forEach(dia => {
                const i = dia.day_of_week;
                const checkbox = document.getElementById(`check-${i}`);
                if (!checkbox) return;

                checkbox.checked = dia.is_working;
                checkbox.dispatchEvent(new Event('change'));

                const formatTime = (timeStr) => timeStr ? timeStr.substring(0, 5) : '';

                if (dia.is_working) {
                    document.getElementById(`s1-start-${i}`).value = formatTime(dia.shift1_start);
                    document.getElementById(`s1-end-${i}`).value = formatTime(dia.shift1_end);
                    document.getElementById(`s2-start-${i}`).value = formatTime(dia.shift2_start);
                    document.getElementById(`s2-end-${i}`).value = formatTime(dia.shift2_end);
                }
            });
        }
    } catch (err) {
        console.error("Error al cargar los horarios:", err);
    }
}

document.getElementById('scheduleForm').addEventListener('submit', async function (e) {
    e.preventDefault();

    const scheduleData = [];

    for (let i = 0; i < 7; i++) {
        const isWorking = document.getElementById(`check-${i}`).checked;
        const getTime = (id) => document.getElementById(id).value || null;

        const s1_start = getTime(`s1-start-${i}`);
        const s1_end = getTime(`s1-end-${i}`);

        scheduleData.push({
            day_of_week: i,
            is_working: isWorking,
            shift1_start: isWorking ? s1_start : null,
            shift1_end: isWorking ? s1_end : null,
            shift2_start: isWorking ? getTime(`s2-start-${i}`) : null,
            shift2_end: isWorking ? getTime(`s2-end-${i}`) : null,
        });
    }

    const payload = { schedule: scheduleData };
    const token = localStorage.getItem('access_token');

    try {
        const response = await fetch(`${API_URL}/admin/schedule`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}`
            },
            body: JSON.stringify(payload)
        });

        if (response.status === 401) return sessionExpired();
        if (response.ok) {
            await loadWorkingDaysConfig(token);
            alert('Horarios guardados correctamente');
        } else {
            const error = await response.json();
            alert('Error al guardar: ' + JSON.stringify(error));
        }
    } catch (err) {
        alert('Error de conexión con el servidor.');
    }
});

// ==========================================
// GESTIÓN DE FERIADOS Y EXCEPCIONES
// ==========================================

async function showExceptions() {
    hideAllSections();
    document.getElementById('exceptionsSection').style.display = 'block';

    if (!currentUser) {
        const token = localStorage.getItem('access_token');
        if (token) await loadCurrentUser(token);
    }

    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const globalWrapper = document.getElementById('globalExceptionWrapper');
    const globalCheck = document.getElementById('excGlobal');
    if (globalWrapper && globalCheck) {
        if (isOwner) {
            globalWrapper.style.display = 'block';
        } else {
            globalWrapper.style.display = 'none';
            globalCheck.checked = false;
        }
    }

    loadExceptions();
    setupSpecialSchedules(isOwner);
}

async function loadExceptions() {
    const token = localStorage.getItem('access_token');
    const listContainer = document.getElementById('exceptionsList');
    listContainer.innerHTML = '<p class="empty-exceptions">Cargando...</p>';

    try {
        const response = await fetch(`${API_URL}/admin/exceptions`, {
            headers: { 'Authorization': `Bearer ${token}` }
        });

        if (response.status === 401) return sessionExpired();
        if (!response.ok) throw new Error('Error al obtener excepciones');

        const exceptions = await response.json();

        if (exceptions.length === 0) {
            listContainer.innerHTML = '<p class="empty-exceptions">No hay excepciones programadas.</p>';
            return;
        }

        listContainer.innerHTML = exceptions.map(exc => {
            // Todo lo que viene del servidor va por escapeHtml (el nombre del barbero lo escribe una persona)
            const [year, month, day] = String(exc.date).split('-');
            const formattedDate = escapeHtml(`${day}/${month}/${year}`);
            const timeRange = (exc.start_time && exc.end_time)
                ? escapeHtml(`${String(exc.start_time).substring(0, 5)} a ${String(exc.end_time).substring(0, 5)} hs`)
                : 'Día completo';
            const employeeName = escapeHtml(exc.employee_name);
            const safeId = Number(exc.id);

            return `
                <div class="exception-item">
                    <div class="exception-details">
                        <div class="exception-main-text">
                            <strong>${formattedDate}</strong>
                        </div>
                        <div class="exception-sub-text">
                            <span class="exc-badge">${timeRange}</span>
                            <span>• ${employeeName}</span>
                        </div>
                    </div>
                    <button type="button" class="btn-delete-exc" onclick="deleteException(${safeId})">
                        Eliminar
                    </button>
                </div>
            `;
        }).join('');
    } catch (err) {
        listContainer.innerHTML = '<p class="empty-exceptions">Error al cargar las excepciones.</p>';
    }
}

document.getElementById('exceptionForm').addEventListener('submit', async function (e) {
    e.preventDefault();

    const date = document.getElementById('excDate').value;
    const start_time = document.getElementById('excStart').value || null;
    const end_time = document.getElementById('excEnd').value || null;
    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const is_global = isOwner
        ? (document.getElementById('excGlobal')?.checked || false)
        : false;

    if ((start_time && !end_time) || (!start_time && end_time)) {
        alert("Para bloquear una franja horaria parcial, completá tanto 'Desde Hora' como 'Hasta Hora'. Si querés bloquear el día entero, dejá ambos vacíos.");
        return;
    }

    if (start_time && end_time && start_time >= end_time) {
        alert("La hora 'Desde' debe ser anterior a la hora 'Hasta'.");
        return;
    }

    const token = localStorage.getItem('access_token');

    try {
        const response = await fetch(`${API_URL}/admin/exceptions`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}`
            },
            body: JSON.stringify({ date, start_time, end_time, is_global })
        });

        if (response.status === 401) return sessionExpired();
        const data = await response.json();

        if (!response.ok) {
            alert(data.detail || 'Error al guardar la excepción.');
            return;
        }

        document.getElementById('excStart').value = '';
        document.getElementById('excEnd').value = '';
        if (document.getElementById('excGlobal')) {
            document.getElementById('excGlobal').checked = false;
        }

        if (data.affected_appointments > 0) {
            alert(`Excepción registrada. Atención: ya tenés ${Number(data.affected_appointments) || 0} turno(s) confirmado(s) en ese horario. Revisá tu agenda para avisarles por WhatsApp.`);
        }

        loadExceptions();
    } catch (err) {
        alert('Error de conexión con el servidor.');
    }
});

async function deleteException(id) {
    if (!confirm('¿Querés eliminar este bloqueo de horario?')) return;

    const token = localStorage.getItem('access_token');
    try {
        const response = await fetch(`${API_URL}/admin/exceptions/${id}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${token}` }
        });

        if (response.status === 401) return sessionExpired();
        const data = await response.json();
        if (!response.ok) {
            alert(data.detail || 'No tenés permiso para eliminar este bloqueo.');
            return;
        }

        loadExceptions();
    } catch (err) {
        alert('Error de conexión con el servidor.');
    }
}
// ==========================================
// HORARIO ESPECIAL POR FECHA (Bloque HE)
// Dentro de "Feriados y Excepciones": selector "Bloquear horario" | "Horario especial".
// Todo lo que viene del servidor se muestra con textContent: los nodos se arman con createElement.
// ==========================================

const SP_WEEKDAYS = ['Dom', 'Lun', 'Mar', 'Mié', 'Jue', 'Vie', 'Sáb'];
const EXC_MODE_KEY = 'excMode';
let specialEditing = null;          // el horario especial que se está editando (o null)

function readExcMode() {
    try { return sessionStorage.getItem(EXC_MODE_KEY) === 'special' ? 'special' : 'block'; } catch (e) { return 'block'; }
}

function setExcMode(mode) {
    const special = mode === 'special';
    document.getElementById('excBlockPane').hidden = special;
    document.getElementById('specialPane').hidden = !special;
    [['excModeBlock', !special], ['excModeSpecial', special]].forEach(([id, active]) => {
        const btn = document.getElementById(id);
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    try { sessionStorage.setItem(EXC_MODE_KEY, special ? 'special' : 'block'); } catch (e) { /* sin almacenamiento */ }
    if (special) loadSpecialSchedules();
}

function setupSpecialSchedules(isOwner) {
    const wrapper = document.getElementById('spGlobalWrapper');
    wrapper.hidden = !isOwner;
    if (!isOwner) document.getElementById('spGlobal').checked = false;
    document.getElementById('spDate').min = formatLocalDate(businessNow());
    setExcMode(readExcMode());
}

// "2026-12-24" → "Jue 24/12/2026"
function formatSpecialDate(dateStr) {
    const [y, m, d] = String(dateStr).split('-').map(Number);
    const weekday = SP_WEEKDAYS[new Date(y, m - 1, d).getDay()] || '';
    return weekday + ' ' + String(d).padStart(2, '0') + '/' + String(m).padStart(2, '0') + '/' + y;
}

function specialHoursText(sp) {
    let text = String(sp.shift1_start) + ' a ' + String(sp.shift1_end);
    if (sp.shift2_start && sp.shift2_end) text += ' · ' + String(sp.shift2_start) + ' a ' + String(sp.shift2_end);
    return text + ' hs';
}

// El detail de un error de la API: texto, o la lista de errores de validación (422) sin "Value error, ".
function apiErrorText(data, fallback) {
    const detail = data && data.detail;
    if (typeof detail === 'string' && detail) return detail;
    if (Array.isArray(detail) && detail.length) {
        return detail.map(e => String((e && e.msg) || '').replace(/^Value error, /, '')).join('\n');
    }
    return fallback;
}

function showSpecialStatus(text, kind) {
    const el = document.getElementById('spStatus');
    el.textContent = text || '';
    el.className = 'my-services-status' + (kind ? ` is-${kind}` : '');
    el.hidden = !text;
}

// Aviso de turnos que quedan fuera del horario (no se cancela nada): al guardar, del horario nuevo;
// al eliminar, del horario que vuelve a valer ese día.
function affectedText(count, which) {
    return `Atención: hay ${Number(count) || 0} turno(s) confirmado(s) fuera ${which}. ` +
        'Revisá la agenda para avisarles por WhatsApp.';
}

function specialItem(sp) {
    const row = document.createElement('div');
    row.className = 'exception-item special-item';
    row.dataset.id = String(Number(sp.id));

    const details = document.createElement('div');
    details.className = 'exception-details';
    const main = document.createElement('div');
    main.className = 'exception-main-text';
    const date = document.createElement('strong');
    date.textContent = formatSpecialDate(sp.date);
    main.appendChild(date);
    const sub = document.createElement('div');
    sub.className = 'exception-sub-text';
    const hours = document.createElement('span');
    hours.className = 'exc-badge';
    hours.textContent = specialHoursText(sp);
    const who = document.createElement('span');
    who.className = 'sp-who';
    who.textContent = '• ' + String(sp.employee_name);
    sub.append(hours, who);
    details.append(main, sub);
    row.appendChild(details);

    const actions = document.createElement('div');
    actions.className = 'special-actions';
    if (sp.can_edit) {
        const edit = document.createElement('button');
        edit.type = 'button';
        edit.className = 'btn-edit-special';
        edit.textContent = 'Editar';
        edit.addEventListener('click', () => editSpecial(sp));
        actions.appendChild(edit);
    }
    if (sp.can_delete) {
        const del = document.createElement('button');
        del.type = 'button';
        del.className = 'btn-delete-exc';
        del.textContent = 'Eliminar';
        del.addEventListener('click', () => deleteSpecial(Number(sp.id)));
        actions.appendChild(del);
    }
    row.appendChild(actions);
    return row;
}

function emptyListText(container, text) {
    const p = document.createElement('p');
    p.className = 'empty-exceptions';
    p.textContent = text;
    container.replaceChildren(p);
}

async function loadSpecialSchedules() {
    const token = localStorage.getItem('access_token');
    const list = document.getElementById('specialList');
    emptyListText(list, 'Cargando...');
    try {
        const response = await fetch(`${API_URL}/admin/special-schedules`, {
            headers: { 'Authorization': `Bearer ${token}` }
        });
        if (response.status === 401) return sessionExpired();
        if (!response.ok) throw new Error('Error al obtener los horarios especiales');
        const specials = await response.json();
        if (!specials.length) return emptyListText(list, 'No hay horarios especiales cargados.');
        list.replaceChildren(...specials.map(specialItem));
    } catch (err) {
        emptyListText(list, 'Error al cargar los horarios especiales.');
    }
}

function resetSpecialForm() {
    specialEditing = null;
    ['spDate', 'spS1Start', 'spS1End', 'spS2Start', 'spS2End'].forEach(id => {
        document.getElementById(id).value = '';
    });
    document.getElementById('spDate').disabled = false;
    const global = document.getElementById('spGlobal');
    global.checked = false;
    global.disabled = false;
    document.getElementById('spEditing').hidden = true;
    document.getElementById('spCancelEdit').hidden = true;
}

// Editar: carga el horario en el formulario. La fecha y "Toda la barbería" quedan fijas (D8): para otra fecha,
// se carga uno nuevo y se borra este.
function editSpecial(sp) {
    resetSpecialForm();
    specialEditing = sp;
    document.getElementById('spDate').value = String(sp.date);
    document.getElementById('spDate').disabled = true;
    document.getElementById('spS1Start').value = String(sp.shift1_start);
    document.getElementById('spS1End').value = String(sp.shift1_end);
    document.getElementById('spS2Start').value = sp.shift2_start ? String(sp.shift2_start) : '';
    document.getElementById('spS2End').value = sp.shift2_end ? String(sp.shift2_end) : '';
    const global = document.getElementById('spGlobal');
    global.checked = Boolean(sp.is_global);
    global.disabled = true;
    const editing = document.getElementById('spEditing');
    editing.textContent = 'Editando el horario especial del ' + formatSpecialDate(sp.date) + ' (' +
        String(sp.employee_name) + '). La fecha no se cambia: para otra fecha, cargá uno nuevo.';
    editing.hidden = false;
    document.getElementById('spCancelEdit').hidden = false;
    showSpecialStatus('', null);
    document.getElementById('specialForm').scrollIntoView({ block: 'start' });
}

// Las mismas reglas que el servidor (el que decide es el servidor): devuelve el problema o null.
function specialFormProblem(f) {
    if (!f.date) return 'Elegí la fecha.';
    if (!f.shift1_start || !f.shift1_end) return 'Completá el turno 1 (Desde y Hasta).';
    const times = [f.shift1_start, f.shift1_end, f.shift2_start, f.shift2_end].filter(Boolean);
    if (times.some(t => !/^\d{2}:\d{2}$/.test(t) || Number(t.slice(3)) % 5 !== 0)) {
        return 'Los minutos tienen que ser múltiplos de 5 (00, 05, 10...).';
    }
    if (f.shift1_start >= f.shift1_end) return "Turno 1: 'Desde' tiene que ser antes que 'Hasta'.";
    if (Boolean(f.shift2_start) !== Boolean(f.shift2_end)) {
        return "Turno 2: completá 'Desde' y 'Hasta', o dejá los dos vacíos.";
    }
    if (f.shift2_start) {
        if (f.shift2_start >= f.shift2_end) return "Turno 2: 'Desde' tiene que ser antes que 'Hasta'.";
        if (f.shift2_start < f.shift1_end) return 'El turno 2 tiene que empezar cuando termina el turno 1 o después.';
    }
    return null;
}

async function refreshAgendaDays() {
    const token = localStorage.getItem('access_token');
    await loadWorkingDaysConfig(token);         // la agenda muestra los días con horario especial (D1)
}

document.getElementById('excModeBlock').addEventListener('click', () => setExcMode('block'));
document.getElementById('excModeSpecial').addEventListener('click', () => setExcMode('special'));
document.getElementById('spCancelEdit').addEventListener('click', () => {
    resetSpecialForm();
    showSpecialStatus('', null);
});

document.getElementById('specialForm').addEventListener('submit', async function (e) {
    e.preventDefault();
    const isOwner = currentUser && String(currentUser.role || '').toLowerCase() === 'owner';
    const form = {
        date: document.getElementById('spDate').value,
        shift1_start: document.getElementById('spS1Start').value,
        shift1_end: document.getElementById('spS1End').value,
        shift2_start: document.getElementById('spS2Start').value || null,
        shift2_end: document.getElementById('spS2End').value || null,
        is_global: isOwner ? document.getElementById('spGlobal').checked : false,
    };
    const problem = specialFormProblem(form);
    if (problem) return showSpecialStatus(problem, 'error');

    const token = localStorage.getItem('access_token');
    const button = document.getElementById('spSave');
    button.disabled = true;
    try {
        const response = await fetch(`${API_URL}/admin/special-schedules`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
            body: JSON.stringify(form)
        });
        if (response.status === 401) return sessionExpired();
        const data = await response.json().catch(() => ({}));
        if (!response.ok) return showSpecialStatus(apiErrorText(data, 'No se pudo guardar el horario especial.'), 'error');

        resetSpecialForm();
        const saved = (data.replaced ? 'Horario especial reemplazado: ' : 'Horario especial guardado: ') +
            formatSpecialDate(data.date) + ', ' + specialHoursText(data) + '.';
        const affected = Number(data.affected_appointments) || 0;
        if (affected > 0) {
            showSpecialStatus(saved + '\n' + affectedText(affected, 'de este horario'), 'warn');
            alert('Horario especial guardado. ' + affectedText(affected, 'de este horario'));
        } else {
            showSpecialStatus(saved, 'ok');
        }
        loadSpecialSchedules();
        refreshAgendaDays();
    } catch (err) {
        showSpecialStatus('Error de conexión con el servidor.', 'error');
    } finally {
        button.disabled = false;
    }
});

async function deleteSpecial(id) {
    if (!confirm('¿Querés eliminar este horario especial?')) return;
    const token = localStorage.getItem('access_token');
    try {
        const response = await fetch(`${API_URL}/admin/special-schedules/${Number(id)}`, {
            method: 'DELETE',
            headers: { 'Authorization': `Bearer ${token}` }
        });
        if (response.status === 401) return sessionExpired();
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            showSpecialStatus(apiErrorText(data, 'No se pudo eliminar el horario especial.'), 'error');
            return loadSpecialSchedules();
        }
        if (specialEditing && Number(specialEditing.id) === Number(id)) resetSpecialForm();
        const affected = Number(data.affected_appointments) || 0;
        if (affected > 0) {
            showSpecialStatus('Horario especial eliminado.\n' + affectedText(affected, 'del horario que vuelve a valer ese día'), 'warn');
            alert('Horario especial eliminado. ' + affectedText(affected, 'del horario que vuelve a valer ese día'));
        } else {
            showSpecialStatus('Horario especial eliminado.', 'ok');
        }
        loadSpecialSchedules();
        refreshAgendaDays();
    } catch (err) {
        showSpecialStatus('Error de conexión con el servidor.', 'error');
    }
}
