// ─── Horario semanal, Excepciones y Equipo ─────────────────────────────


async function loadSchedule() {
    if (!currentSalonId || !currentToken) return;
    if (servicesCache.length === 0) {
        await loadServices();
    }
    await Promise.all([
        loadBusinessHours(),
        loadScheduleOverrides(),
        loadStylists(),
    ]);
}


async function loadBusinessHours() {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !currentToken) return;
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(reqSalonId)}/hours`,
            { headers: { 'Authorization': `Bearer ${currentToken}` } }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (res.status === 401) return logout();
        if (!res.ok) return;
        const data = await res.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (data.hours) {
            const next = {};
            for (let d = 0; d < 7; d++) {
                const k = String(d);
                next[k] = Array.isArray(data.hours[k])
                    ? data.hours[k].map(r => [r[0], r[1]])
                    : [];
            }
            hoursDraft = next;
        }
        renderBusinessHours();
    } catch (error) {
        console.error('Error loading business hours:', error);
    }
}


function renderBusinessHours() {
    const container = document.getElementById('hoursRows');
    if (!container) return;
    container.innerHTML = '';

    for (let d = 0; d < 7; d++) {
        const dayKey = String(d);
        const ranges = hoursDraft[dayKey] || [];
        const isOpen = ranges.length > 0;

        const row = document.createElement('div');
        row.className = 'hour-row';

        const toggleLabel = document.createElement('label');
        toggleLabel.className = 'hour-day-toggle';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = isOpen;
        cb.addEventListener('change', () => {
            hoursDraft[dayKey] = cb.checked ? [['09:00', '17:00']] : [];
            renderBusinessHours();
        });
        const daySpan = document.createElement('span');
        daySpan.textContent = WEEK_DAYS[d];
        toggleLabel.append(cb, daySpan);
        row.appendChild(toggleLabel);

        const rangesWrap = document.createElement('div');
        rangesWrap.className = 'hour-ranges';

        if (!isOpen) {
            const closed = document.createElement('span');
            closed.className = 'hour-closed-label';
            closed.textContent = 'Cerrado';
            rangesWrap.appendChild(closed);
        } else {
            ranges.slice(0, 2).forEach((pair, idx) => {
                const pairWrap = document.createElement('div');
                pairWrap.className = 'hour-range-pair';

                const startInput = document.createElement('input');
                startInput.type = 'time';
                startInput.className = 'control-input';
                startInput.value = pair[0] || '09:00';
                startInput.setAttribute('aria-label', `${WEEK_DAYS[d]} inicio tramo ${idx + 1}`);
                startInput.addEventListener('change', () => {
                    hoursDraft[dayKey][idx][0] = startInput.value;
                });

                const sep = document.createElement('span');
                sep.textContent = 'a';

                const endInput = document.createElement('input');
                endInput.type = 'time';
                endInput.className = 'control-input';
                endInput.value = pair[1] || '17:00';
                endInput.setAttribute('aria-label', `${WEEK_DAYS[d]} fin tramo ${idx + 1}`);
                endInput.addEventListener('change', () => {
                    hoursDraft[dayKey][idx][1] = endInput.value;
                });

                pairWrap.append(startInput, sep, endInput);

                if (idx === 1) {
                    const removeBtn = document.createElement('button');
                    removeBtn.type = 'button';
                    removeBtn.className = 'ghost-btn';
                    removeBtn.style.padding = '4px 8px';
                    removeBtn.style.fontSize = '12px';
                    removeBtn.textContent = 'Quitar';
                    removeBtn.addEventListener('click', () => {
                        hoursDraft[dayKey].splice(1, 1);
                        renderBusinessHours();
                    });
                    pairWrap.appendChild(removeBtn);
                }

                rangesWrap.appendChild(pairWrap);
            });

            if (ranges.length < 2) {
                const addBtn = document.createElement('button');
                addBtn.type = 'button';
                addBtn.className = 'ghost-btn';
                addBtn.style.padding = '4px 10px';
                addBtn.style.fontSize = '12px';
                addBtn.textContent = '+ Tramo';
                addBtn.addEventListener('click', () => {
                    hoursDraft[dayKey].push(['13:30', '17:00']);
                    renderBusinessHours();
                });
                rangesWrap.appendChild(addBtn);
            }
        }

        row.appendChild(rangesWrap);
        container.appendChild(row);
    }
}


function copyMondayToWeekdays() {
    const monday = (hoursDraft['0'] || []).map(r => [r[0], r[1]]);
    for (let d = 1; d <= 4; d++) {
        hoursDraft[String(d)] = monday.map(r => [r[0], r[1]]);
    }
    renderBusinessHours();
    setSectionMsg('hoursMsg', 'Horario del lunes copiado de lunes a viernes. Pulsa Guardar horario para aplicar.');
}


async function saveBusinessHours() {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !currentToken) return;
    const btn = document.getElementById('saveHoursBtn');
    btn.disabled = true;
    setSectionMsg('hoursMsg', 'Guardando horario...');
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(reqSalonId)}/hours`,
            {
                method: 'PUT',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ hours: hoursDraft }),
            }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (!res.ok) {
            setSectionMsg('hoursMsg', data.detail || 'No se pudo guardar el horario.', 'err');
            return;
        }
        if (data.hours) hoursDraft = data.hours;
        renderBusinessHours();
        if (data.conflicts_count > 0) {
            const n = data.conflicts_count;
            const txt = n === 1
                ? 'Horario guardado. Aviso: hay 1 cita futura fuera del nuevo horario.'
                : `Horario guardado. Aviso: hay ${n} citas futuras fuera del nuevo horario.`;
            setSectionMsg('hoursMsg', txt, 'warn');
        } else {
            setSectionMsg('hoursMsg', 'Horario guardado.');
        }
    } catch (e) {
        if (reqSalonId === currentSalonId && reqSeq === salonRequestSeq) {
            setSectionMsg('hoursMsg', 'Error de red al guardar el horario.', 'err');
        }
    } finally {
        btn.disabled = false;
    }
}


function toggleOverrideMode() {
    const mode = document.getElementById('overrideMode').value;
    document.getElementById('overrideTimeGroup').hidden = mode !== 'special';
}


async function loadScheduleOverrides() {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !currentToken) return;
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(reqSalonId)}/hours/overrides`,
            { headers: { 'Authorization': `Bearer ${currentToken}` } }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (res.status === 401) return logout();
        if (!res.ok) return;
        const data = await res.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        overridesCache = Array.isArray(data.overrides) ? data.overrides : [];
        renderScheduleOverrides();
    } catch (error) {
        console.error('Error loading overrides:', error);
    }
}


function renderScheduleOverrides() {
    const list = document.getElementById('overridesList');
    const empty = document.getElementById('overridesEmptyState');
    if (!list || !empty) return;
    list.innerHTML = '';

    if (overridesCache.length === 0) {
        empty.style.display = 'block';
        return;
    }
    empty.style.display = 'none';

    overridesCache.forEach(ov => {
        const item = document.createElement('div');
        item.className = 'override-item';

        const meta = document.createElement('div');
        meta.className = 'override-meta';

        const dateEl = document.createElement('span');
        dateEl.className = 'override-date';
        const parts = String(ov.date).split('-').map(Number);
        if (parts.length === 3) {
            const localD = new Date(parts[0], parts[1] - 1, parts[2]);
            dateEl.textContent = localD.toLocaleDateString('es-ES', {
                weekday: 'short',
                day: 'numeric',
                month: 'short',
            });
        } else {
            dateEl.textContent = ov.date;
        }

        const detailEl = document.createElement('span');
        detailEl.className = 'override-detail';
        if (ov.is_closed) {
            detailEl.textContent = 'Cerrado';
        } else {
            const rangesText = (ov.ranges || []).map(r => `${r[0]}–${r[1]}`).join(', ');
            detailEl.textContent = rangesText ? `Especial: ${rangesText}` : 'Cerrado';
        }

        meta.append(dateEl, detailEl);
        if (ov.reason) {
            const reasonEl = document.createElement('span');
            reasonEl.className = 'override-reason';
            reasonEl.textContent = `· ${ov.reason}`;
            meta.appendChild(reasonEl);
        }

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'ghost-btn danger';
        delBtn.style.padding = '5px 10px';
        delBtn.style.fontSize = '12px';
        delBtn.textContent = 'Quitar';
        delBtn.addEventListener('click', () => deleteScheduleOverride(ov.id));

        item.append(meta, delBtn);
        list.appendChild(item);
    });
}


async function saveScheduleOverride(event) {
    event.preventDefault();
    if (!currentSalonId || !currentToken) return;
    const dateVal = document.getElementById('overrideDate').value;
    const mode = document.getElementById('overrideMode').value;
    const isClosed = mode !== 'special';
    const reason = document.getElementById('overrideReason').value.trim() || null;
    const ranges = isClosed
        ? []
        : [[
            document.getElementById('overrideStart').value,
            document.getElementById('overrideEnd').value,
        ]];

    const btn = document.getElementById('saveOverrideBtn');
    btn.disabled = true;
    setSectionMsg('overrideMsg', 'Guardando excepción...');
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/hours/overrides`,
            {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ date: dateVal, is_closed: isClosed, ranges, reason }),
            }
        );
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            setSectionMsg('overrideMsg', data.detail || 'No se pudo guardar la excepción.', 'err');
            return;
        }
        document.getElementById('overrideReason').value = '';
        await loadScheduleOverrides();
        if (data.conflicts_count > 0) {
            const n = data.conflicts_count;
            const txt = n === 1
                ? 'Excepción guardada. Aviso: hay 1 cita agendada ese día fuera del nuevo horario.'
                : `Excepción guardada. Aviso: hay ${n} citas agendadas ese día fuera del nuevo horario.`;
            setSectionMsg('overrideMsg', txt, 'warn');
        } else {
            setSectionMsg('overrideMsg', 'Excepción guardada.');
        }
    } catch (e) {
        setSectionMsg('overrideMsg', 'Error de red al guardar excepción.', 'err');
    } finally {
        btn.disabled = false;
    }
}


async function deleteScheduleOverride(overrideId) {
    if (!currentSalonId || !currentToken || !overrideId) return;
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/hours/overrides/${encodeURIComponent(overrideId)}`,
            {
                method: 'DELETE',
                headers: { 'Authorization': `Bearer ${currentToken}` },
            }
        );
        if (res.status === 401) return logout();
        if (res.ok) {
            setSectionMsg('overrideMsg', '');
            await loadScheduleOverrides();
        }
    } catch (e) {
        console.error('Error deleting override:', e);
    }
}


async function loadStylists() {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !currentToken) return;
    const loading = document.getElementById('stylistsLoading');
    const table = document.getElementById('stylistsTable');
    const empty = document.getElementById('stylistsEmptyState');
    if (stylistsCache.length === 0) {
        loading.style.display = 'block';
        table.style.display = 'none';
        empty.style.display = 'none';
    }
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(reqSalonId)}/stylists`,
            { headers: { 'Authorization': `Bearer ${currentToken}` } }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (res.status === 401) return logout();
        if (!res.ok) return;
        const data = await res.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        stylistsCache = Array.isArray(data.stylists) ? data.stylists : [];
        renderStylists();
    } catch (error) {
        console.error('Error loading stylists:', error);
    } finally {
        if (reqSalonId === currentSalonId && reqSeq === salonRequestSeq) {
            loading.style.display = 'none';
        }
    }
}


function describeStylistServices(serviceIds) {
    if (!Array.isArray(serviceIds) || serviceIds.length === 0) {
        return 'Todos los servicios';
    }
    const namesById = new Map(servicesCache.map(s => [s.id, s.name]));
    const names = serviceIds.map(id => namesById.get(id)).filter(Boolean);
    if (names.length === 0) return `${serviceIds.length} servicio(s)`;
    if (names.length <= 3) return names.join(', ');
    return `${names.slice(0, 2).join(', ')} +${names.length - 2}`;
}


function renderStylists() {
    const tbody = document.getElementById('stylistsBody');
    const table = document.getElementById('stylistsTable');
    const empty = document.getElementById('stylistsEmptyState');
    const summary = document.getElementById('stylistsSummary');

    const activeCount = stylistsCache.filter(s => s.is_active).length;
    summary.textContent = activeCount === 1 ? '1 activa' : `${activeCount} activas`;
    refreshAppointmentStylistSelects();

    tbody.innerHTML = '';
    if (stylistsCache.length === 0) {
        table.style.display = 'none';
        empty.style.display = 'block';
        return;
    }

    stylistsCache.forEach(st => {
        const tr = document.createElement('tr');
        if (!st.is_active) tr.className = 'is-inactive';

        const thName = document.createElement('th');
        thName.scope = 'row';
        thName.className = 'service-name-cell';
        const nameSpan = document.createElement('span');
        nameSpan.className = 'service-name-text';
        nameSpan.textContent = st.name;
        thName.appendChild(nameSpan);
        if (!st.is_active) {
            const tag = document.createElement('span');
            tag.className = 'service-inactive-tag';
            tag.textContent = 'Inactiva';
            thName.appendChild(tag);
        }

        const tdPhone = document.createElement('td');
        tdPhone.className = 'stylist-cell';
        tdPhone.textContent = st.phone_number || '—';

        const tdSkills = document.createElement('td');
        tdSkills.className = 'stylist-cell';
        tdSkills.textContent = describeStylistServices(st.service_ids);

        const tdActions = document.createElement('td');
        const actionsWrap = document.createElement('div');
        actionsWrap.className = 'service-row-actions';

        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'ghost-btn';
        editBtn.textContent = 'Editar';
        editBtn.addEventListener('click', () => openStylistForm(st));

        const toggleBtn = document.createElement('button');
        toggleBtn.type = 'button';
        toggleBtn.className = st.is_active ? 'ghost-btn' : 'ghost-btn bordered';
        toggleBtn.textContent = st.is_active ? 'Desactivar' : 'Activar';
        toggleBtn.addEventListener('click', () => toggleStylistActive(st));

        actionsWrap.append(editBtn, toggleBtn);
        tdActions.appendChild(actionsWrap);

        tr.append(thName, tdPhone, tdSkills, tdActions);
        tbody.appendChild(tr);
    });

    table.style.display = '';
    empty.style.display = 'none';
}


function renderStylistSkillsChecklist(selectedIds = []) {
    const container = document.getElementById('stylistSkillsChecklist');
    if (!container) return;
    container.innerHTML = '';

    const selectedSet = new Set(selectedIds || []);
    if (servicesCache.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'admin-msg';
        empty.textContent = 'Primero crea servicios en la pestaña Servicios.';
        container.appendChild(empty);
        return;
    }

    const byCat = new Map();
    servicesCache.forEach(s => {
        const cat = s.category || 'Otros';
        if (!byCat.has(cat)) byCat.set(cat, []);
        byCat.get(cat).push(s);
    });

    Array.from(byCat.keys()).sort((a, b) => a.localeCompare(b, 'es')).forEach(cat => {
        const group = document.createElement('div');
        const title = document.createElement('div');
        title.className = 'skills-cat-title';
        title.textContent = cat;
        const grid = document.createElement('div');
        grid.className = 'skills-items-grid';

        byCat.get(cat).forEach(svc => {
            const label = document.createElement('label');
            label.className = 'skill-check-label';
            const cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.name = 'stylistServiceIds';
            cb.value = svc.id;
            cb.checked = selectedSet.has(svc.id);
            const text = document.createElement('span');
            text.textContent = svc.is_active ? svc.name : `${svc.name} (inactivo)`;
            label.append(cb, text);
            grid.appendChild(label);
        });

        group.append(title, grid);
        container.appendChild(group);
    });
}


function toggleSkillsMode() {
    const isSpecific = document.getElementById('skillsModeSpecific').checked;
    document.getElementById('stylistSkillsChecklist').hidden = !isSpecific;
}


async function openStylistForm(stylist = null) {
    if (servicesCache.length === 0) {
        await loadServices();
    }
    const card = document.getElementById('stylistFormCard');
    const title = document.getElementById('stylistFormTitle');
    const editId = document.getElementById('stylistEditId');
    const nameInput = document.getElementById('stylistName');
    const phoneInput = document.getElementById('stylistPhone');
    const specInput = document.getElementById('stylistSpecialty');
    const deleteBtn = document.getElementById('stylistDeleteBtn');
    const msg = document.getElementById('stylistFormMsg');

    msg.textContent = '';

    if (stylist) {
        const skills = Array.isArray(stylist.service_ids) ? stylist.service_ids : [];
        title.textContent = 'Editar estilista';
        editId.value = stylist.id;
        nameInput.value = stylist.name;
        phoneInput.value = stylist.phone_number || '';
        specInput.value = stylist.specialty || '';
        renderStylistSkillsChecklist(skills);
        document.getElementById('skillsModeAll').checked = skills.length === 0;
        document.getElementById('skillsModeSpecific').checked = skills.length > 0;
        deleteBtn.hidden = false;
    } else {
        title.textContent = 'Nueva estilista';
        editId.value = '';
        nameInput.value = '';
        phoneInput.value = '';
        specInput.value = '';
        renderStylistSkillsChecklist([]);
        document.getElementById('skillsModeAll').checked = true;
        document.getElementById('skillsModeSpecific').checked = false;
        deleteBtn.hidden = true;
    }

    toggleSkillsMode();
    card.hidden = false;
    nameInput.focus();
}


function closeStylistForm() {
    const card = document.getElementById('stylistFormCard');
    if (!card) return;
    card.hidden = true;
    document.getElementById('stylistEditId').value = '';
    document.getElementById('stylistFormMsg').textContent = '';
    document.getElementById('stylistDeleteBtn').hidden = true;
}


async function saveStylist(event) {
    event.preventDefault();
    if (!currentSalonId || !currentToken) return;

    const editId = document.getElementById('stylistEditId').value;
    const name = document.getElementById('stylistName').value.trim();
    const phone_number = document.getElementById('stylistPhone').value.trim() || null;
    const specialty = document.getElementById('stylistSpecialty').value.trim() || null;
    const isSpecific = document.getElementById('skillsModeSpecific').checked;
    const msg = document.getElementById('stylistFormMsg');
    const saveBtn = document.getElementById('stylistSaveBtn');

    let service_ids = [];
    if (isSpecific) {
        service_ids = Array.from(
            document.querySelectorAll('input[name="stylistServiceIds"]:checked')
        ).map(el => el.value);
        if (service_ids.length === 0) {
            msg.textContent = 'Selecciona al menos un servicio o elige "Todos los servicios".';
            return;
        }
    }

    if (!name) {
        msg.textContent = 'El nombre es obligatorio.';
        return;
    }

    saveBtn.disabled = true;
    msg.textContent = 'Guardando...';

    const url = editId
        ? `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/stylists/${encodeURIComponent(editId)}`
        : `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/stylists`;
    const method = editId ? 'PATCH' : 'POST';

    try {
        const res = await fetch(url, {
            method,
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${currentToken}`,
            },
            body: JSON.stringify({ name, phone_number, specialty, service_ids }),
        });
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            msg.textContent = data.detail || 'No se pudo guardar la estilista.';
            return;
        }
        closeStylistForm();
        await loadStylists();
    } catch (e) {
        msg.textContent = 'Error de red al guardar.';
    } finally {
        saveBtn.disabled = false;
    }
}


async function toggleStylistActive(stylist) {
    if (!currentSalonId || !currentToken || !stylist) return;
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/stylists/${encodeURIComponent(stylist.id)}`,
            {
                method: 'PATCH',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ is_active: !stylist.is_active }),
            }
        );
        if (res.status === 401) return logout();
        if (res.ok) {
            await loadStylists();
        }
    } catch (e) {
        console.error('Error toggling stylist state:', e);
    }
}


async function deleteStylist() {
    const editId = document.getElementById('stylistEditId').value;
    if (!currentSalonId || !currentToken || !editId) return;
    const st = stylistsCache.find(s => s.id === editId);
    const label = st ? st.name : 'esta estilista';
    if (!window.confirm(`¿Eliminar a "${label}" permanentemente?`)) return;

    const msg = document.getElementById('stylistFormMsg');
    const deleteBtn = document.getElementById('stylistDeleteBtn');
    deleteBtn.disabled = true;
    msg.textContent = 'Eliminando...';

    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/stylists/${encodeURIComponent(editId)}`,
            {
                method: 'DELETE',
                headers: { 'Authorization': `Bearer ${currentToken}` },
            }
        );
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            msg.textContent = data.detail || 'No se pudo eliminar la estilista.';
            return;
        }
        closeStylistForm();
        await loadStylists();
    } catch (e) {
        msg.textContent = 'Error de red al eliminar.';
    } finally {
        deleteBtn.disabled = false;
    }
}

