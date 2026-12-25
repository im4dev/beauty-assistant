function onFilterDateChange() {
    updateDateSubtitle();
    loadAppointments();
}


async function loadStats() {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !currentToken) return;
    try {
        const response = await fetch(
            `${API_BASE}/api/salons/${reqSalonId}/stats?days=7`,
            { headers: { 'Authorization': `Bearer ${currentToken}` } }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (response.status === 401) return logout();
        if (!response.ok) return;
        const data = await response.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;

        document.getElementById('statConfirmed').textContent = data.scheduled ?? data.confirmed ?? 0;
        document.getElementById('statCancelled').textContent = data.cancelled ?? 0;
        document.getElementById('statNoShow').textContent = data.rescheduled ?? data.no_show ?? 0;
        document.getElementById('statCompleted').textContent = data.completed ?? 0;
    } catch (error) {
        console.error('Error loading stats:', error);
    }
}


async function loadAppointments() {
    const date = document.getElementById('filterDate').value;
    connectSSE(date);
}


// ─── Desplazar y mover citas desde el panel ─────────────────────────────


function refreshAppointmentStylistSelects() {
    const active = stylistsCache.filter(s => s.is_active);
    const shiftSel = document.getElementById('shiftStylist');
    const moveSel = document.getElementById('moveStylist');

    if (shiftSel) {
        const prev = shiftSel.value;
        shiftSel.innerHTML = '<option value="">Todas</option>';
        active.forEach(s => {
            const opt = document.createElement('option');
            opt.value = s.id;
            opt.textContent = s.name;
            shiftSel.appendChild(opt);
        });
        if (active.some(s => s.id === prev)) shiftSel.value = prev;
    }

    if (moveSel) {
        const prev = moveSel.value;
        moveSel.innerHTML = '<option value="">Automático (disponible)</option>';
        active.forEach(s => {
            const opt = document.createElement('option');
            opt.value = s.id;
            opt.textContent = s.name;
            moveSel.appendChild(opt);
        });
        if (active.some(s => s.id === prev)) moveSel.value = prev;
    }
}


function formatLocalHHMM(isoStr) {
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return '09:00';
    return formatTimeInSalonTZ(d);
}


function formatLocalDateInput(isoStr) {
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return document.getElementById('filterDate').value;
    return formatDateInSalonTZ(d);
}


async function toggleShiftCard() {
    const card = document.getElementById('shiftCard');
    if (!card.hidden) {
        closeShiftCard();
        return;
    }
    closeMoveCard();
    if (stylistsCache.length === 0) {
        await loadStylists();
    }
    refreshAppointmentStylistSelects();
    const fromInput = document.getElementById('shiftFromTime');
    if (!fromInput.value) {
        fromInput.value = formatTimeInSalonTZ(new Date());
    }
    setSectionMsg('shiftMsg', '');
    card.hidden = false;
    fromInput.focus();
}


function closeShiftCard() {
    const card = document.getElementById('shiftCard');
    if (!card) return;
    card.hidden = true;
    setSectionMsg('shiftMsg', '');
}


async function submitShiftAppointments(event) {
    event.preventDefault();
    if (!currentSalonId || !currentToken) return;
    const date = document.getElementById('filterDate').value;
    const from_time = document.getElementById('shiftFromTime').value;
    const offset_minutes = Number.parseInt(document.getElementById('shiftOffset').value, 10);
    const stylist_id = document.getElementById('shiftStylist').value || null;
    const reason = document.getElementById('shiftReason').value.trim() || null;
    const notify_clients = document.getElementById('shiftNotify').checked;
    const btn = document.getElementById('shiftSubmitBtn');

    btn.disabled = true;
    setSectionMsg('shiftMsg', 'Desplazando citas...');
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/appointments/shift`,
            {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ date, from_time, offset_minutes, stylist_id, notify_clients, reason }),
            }
        );
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            setSectionMsg('shiftMsg', data.detail || 'No se pudieron desplazar las citas.', 'err');
            return;
        }
        if (data.shifted_count === 0) {
            setSectionMsg('shiftMsg', 'No hay citas programadas desde esa hora para desplazar.');
            return;
        }
        connectSSE();
        let summary = data.shifted_count === 1
            ? '1 cita desplazada'
            : `${data.shifted_count} citas desplazadas`;
        if (notify_clients) {
            summary += data.notified_count === 1
                ? ' · 1 clienta avisada por WhatsApp'
                : ` · ${data.notified_count} clientas avisadas por WhatsApp`;
        }
        if (Array.isArray(data.warnings) && data.warnings.length > 0) {
            setSectionMsg('shiftMsg', `${summary}. Aviso: ${data.warnings.join(' ')}`, 'warn');
        } else {
            setSectionMsg('shiftMsg', `${summary}.`);
        }
    } catch (e) {
        setSectionMsg('shiftMsg', 'Error de red al desplazar citas.', 'err');
    } finally {
        btn.disabled = false;
    }
}


async function openMoveCard(apt) {
    if (!apt) return;
    closeShiftCard();
    if (stylistsCache.length === 0) {
        await loadStylists();
    }
    refreshAppointmentStylistSelects();

    document.getElementById('moveApptId').value = apt.id;
    document.getElementById('moveApptTitle').textContent = `Mover cita · ${apt.client_name || 'Cliente'}`;
    document.getElementById('moveDate').value = formatLocalDateInput(apt.start_time);
    document.getElementById('moveTime').value = formatLocalHHMM(apt.start_time);
    document.getElementById('moveStylist').value = apt.stylist_id || '';
    document.getElementById('moveNotify').checked = true;
    setSectionMsg('moveMsg', '');

    const card = document.getElementById('moveApptCard');
    card.hidden = false;
    document.getElementById('moveTime').focus();
}


function closeMoveCard() {
    const card = document.getElementById('moveApptCard');
    if (!card) return;
    card.hidden = true;
    document.getElementById('moveApptId').value = '';
    setSectionMsg('moveMsg', '');
}


async function submitMoveAppointment(event) {
    event.preventDefault();
    if (!currentSalonId || !currentToken) return;
    const aptId = document.getElementById('moveApptId').value;
    if (!aptId) return;

    const date = document.getElementById('moveDate').value;
    const time = document.getElementById('moveTime').value;
    const stylist_id = document.getElementById('moveStylist').value || null;
    const notify_client = document.getElementById('moveNotify').checked;
    const btn = document.getElementById('moveSubmitBtn');

    btn.disabled = true;
    setSectionMsg('moveMsg', 'Guardando cambio...');
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/appointments/${encodeURIComponent(aptId)}/reschedule`,
            {
                method: 'PATCH',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ date, time, stylist_id, notify_client }),
            }
        );
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            setSectionMsg('moveMsg', data.detail || 'No se pudo mover la cita.', 'err');
            return;
        }
        if (notify_client && data.client_notified === false) {
            setSectionMsg('moveMsg', 'Cita movida, pero no se pudo enviar el aviso por WhatsApp a la clienta.', 'warn');
            connectSSE();
            return;
        }
        closeMoveCard();
        connectSSE();
    } catch (e) {
        setSectionMsg('moveMsg', 'Error de red al mover la cita.', 'err');
    } finally {
        btn.disabled = false;
    }
}


function renderAppointments() {
    const statusFilter = document.getElementById('filterStatus').value;
    const filtered = statusFilter
        ? lastAppointments.filter(apt => String(apt.status || '').toLowerCase() === statusFilter)
        : lastAppointments;

    const tbody = document.getElementById('appointmentsBody');
    const table = document.getElementById('appointmentsTable');
    const emptyState = document.getElementById('emptyState');
    const loading = document.getElementById('appointmentsLoading');

    loading.style.display = 'none';
    tbody.innerHTML = '';
    document.getElementById('totalToday').textContent = String(filtered.length);

    if (filtered.length === 0) {
        table.style.display = 'none';
        emptyState.style.display = 'block';
        return;
    }

    const statusLabels = {
        scheduled: 'Programada',
        cancelled: 'Cancelada',
        rescheduled: 'Reagendada',
        completed: 'Completada'
    };

    filtered.forEach(apt => {
        const statusKey = String(apt.status || '').toLowerCase();
        const row = document.createElement('tr');
        if (statusKey === 'cancelled') row.className = 'is-cancelled';

        const thTime = document.createElement('th');
        thTime.scope = 'row';
        thTime.className = 'time-cell';

        const timeMain = document.createElement('span');
        timeMain.className = 'time-main';
        timeMain.textContent = new Date(apt.start_time).toLocaleTimeString('es-ES', {
            timeZone: safeSalonTimeZone(),
            hour: '2-digit',
            minute: '2-digit'
        });

        const timeDur = document.createElement('span');
        timeDur.className = 'time-duration';
        const dur = Number(apt.duration_minutes);
        timeDur.textContent = Number.isFinite(dur) ? `${dur.toFixed(0)} min` : '';

        thTime.append(timeMain, timeDur);

        const tdClient = document.createElement('td');
        tdClient.className = 'client-cell';
        tdClient.textContent = apt.client_name || '-';

        const tdService = document.createElement('td');
        tdService.className = 'service-cell';
        tdService.textContent = apt.service_name || '-';

        const tdStylist = document.createElement('td');
        tdStylist.className = 'stylist-cell';
        tdStylist.textContent = apt.stylist_name || '-';

        const tdStatus = document.createElement('td');
        tdStatus.className = 'status-cell';
        const statusEl = document.createElement('span');
        const safeStatus = Object.prototype.hasOwnProperty.call(statusLabels, statusKey) ? statusKey : 'scheduled';
        statusEl.className = `status-indicator status-${safeStatus}`;
        const dot = document.createElement('span');
        dot.className = 'status-dot';
        dot.setAttribute('aria-hidden', 'true');
        statusEl.append(dot, document.createTextNode(statusLabels[statusKey] || apt.status));
        tdStatus.appendChild(statusEl);

        const tdAction = document.createElement('td');
        tdAction.className = 'appt-action-cell';
        if (statusKey === 'scheduled') {
            const moveBtn = document.createElement('button');
            moveBtn.type = 'button';
            moveBtn.className = 'ghost-btn';
            moveBtn.textContent = 'Mover';
            moveBtn.addEventListener('click', () => openMoveCard(apt));
            tdAction.appendChild(moveBtn);
        }

        row.append(thTime, tdClient, tdService, tdStylist, tdStatus, tdAction);
        tbody.appendChild(row);
    });

    table.style.display = '';
    emptyState.style.display = 'none';
}


function connectSSE(date = null, isReconnect = false) {
    if (!currentSalonId || !currentToken) return;

    if (sseReconnectTimer) {
        clearTimeout(sseReconnectTimer);
        sseReconnectTimer = null;
    }
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }

    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    const targetDate = date || document.getElementById('filterDate').value;
    if (!isReconnect) {
        document.getElementById('appointmentsLoading').style.display = 'block';
        document.getElementById('appointmentsTable').style.display = 'none';
        document.getElementById('emptyState').style.display = 'none';
    }

    const es = new EventSource(
        `${API_BASE}/api/salons/${reqSalonId}/appointments/stream?date=${encodeURIComponent(targetDate)}&token=${encodeURIComponent(currentToken)}`
    );
    eventSource = es;

    es.onmessage = function (event) {
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq || es !== eventSource) {
            es.close();
            return;
        }
        try {
            const data = JSON.parse(event.data);
            if (data.auth_error) {
                es.close();
                return logout();
            }
            if (data.error) {
                document.getElementById('appointmentsLoading').style.display = 'none';
                document.getElementById('appointmentsTable').style.display = 'none';
                const empty = document.getElementById('emptyState');
                empty.textContent = data.error;
                empty.style.display = 'block';
                return;
            }
            if (data.salon_timezone) {
                currentSalonTimezone = data.salon_timezone;
            }
            if (Array.isArray(data.appointments)) {
                document.getElementById('emptyState').textContent = 'No hay citas para esta fecha.';
                lastAppointments = data.appointments;
                renderAppointments();
            }
        } catch (e) {
            console.error('Error parsing SSE:', e);
        }
    };

    es.onerror = async function (error) {
        console.error('SSE connection error:', error);
        es.close();
        if (es !== eventSource || reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        eventSource = null;

        try {
            const check = await fetch(`${API_BASE}/api/auth/me`, {
                headers: { 'Authorization': `Bearer ${currentToken}` },
            });
            if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
            if (check.status === 401 || check.status === 403) {
                return logout();
            }
        } catch (_) {
            // Network error: fall through and retry quietly
        }

        if (currentSalonId !== reqSalonId || salonRequestSeq !== reqSeq || !currentToken) return;
        sseReconnectTimer = setTimeout(() => {
            sseReconnectTimer = null;
            if (currentSalonId === reqSalonId && salonRequestSeq === reqSeq && currentToken) {
                connectSSE(null, true);
            }
        }, 3000);
    };
}

