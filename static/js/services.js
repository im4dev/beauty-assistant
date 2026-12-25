// ─── Servicios CRUD ────────────────────────────────────────────────────


function refreshServiceCategories() {
    const list = document.getElementById('serviceCategoriesList');
    if (!list) return;
    const seen = new Set();
    const cats = [];
    servicesCache.forEach(s => {
        if (s.category && !seen.has(s.category.toLowerCase())) {
            seen.add(s.category.toLowerCase());
            cats.push(s.category);
        }
    });
    DEFAULT_SERVICE_CATEGORIES.forEach(c => {
        if (!seen.has(c.toLowerCase())) {
            seen.add(c.toLowerCase());
            cats.push(c);
        }
    });
    list.innerHTML = '';
    cats.forEach(c => {
        const opt = document.createElement('option');
        opt.value = c;
        list.appendChild(opt);
    });
}


async function loadServices() {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !currentToken) return;
    const loading = document.getElementById('servicesLoading');
    const table = document.getElementById('servicesTable');
    const emptyState = document.getElementById('servicesEmptyState');

    if (servicesCache.length === 0) {
        loading.style.display = 'block';
        table.style.display = 'none';
        emptyState.style.display = 'none';
    }

    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(reqSalonId)}/services`,
            { headers: { 'Authorization': `Bearer ${currentToken}` } }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (res.status === 401) return logout();
        if (!res.ok) return;
        const data = await res.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        servicesCache = Array.isArray(data.services) ? data.services : [];
        renderServices();
    } catch (error) {
        console.error('Error loading services:', error);
    } finally {
        if (reqSalonId === currentSalonId && reqSeq === salonRequestSeq) {
            loading.style.display = 'none';
        }
    }
}


function renderServices() {
    const tbody = document.getElementById('servicesBody');
    const table = document.getElementById('servicesTable');
    const emptyState = document.getElementById('servicesEmptyState');
    const summary = document.getElementById('servicesSummary');

    const activeCount = servicesCache.filter(s => s.is_active).length;
    summary.textContent = activeCount === 1 ? '1 activo' : `${activeCount} activos`;
    refreshServiceCategories();

    tbody.innerHTML = '';
    if (servicesCache.length === 0) {
        table.style.display = 'none';
        emptyState.style.display = 'block';
        return;
    }

    servicesCache.forEach(svc => {
        const tr = document.createElement('tr');
        if (!svc.is_active) tr.className = 'is-inactive';

        const thName = document.createElement('th');
        thName.scope = 'row';
        thName.className = 'service-name-cell';
        const nameSpan = document.createElement('span');
        nameSpan.className = 'service-name-text';
        nameSpan.textContent = svc.name;
        thName.appendChild(nameSpan);
        if (!svc.is_active) {
            const tag = document.createElement('span');
            tag.className = 'service-inactive-tag';
            tag.textContent = 'Inactivo';
            thName.appendChild(tag);
        }

        const tdCat = document.createElement('td');
        tdCat.className = 'stylist-cell';
        tdCat.textContent = svc.category || 'Otros';

        const tdDur = document.createElement('td');
        tdDur.className = 'num-col stylist-cell';
        tdDur.textContent = `${svc.duration_minutes} min`;

        const tdPrice = document.createElement('td');
        tdPrice.className = 'num-col';
        tdPrice.textContent = `$${Number(svc.price || 0).toFixed(2)}`;

        const tdActions = document.createElement('td');
        const actionsWrap = document.createElement('div');
        actionsWrap.className = 'service-row-actions';

        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'ghost-btn';
        editBtn.textContent = 'Editar';
        editBtn.addEventListener('click', () => openServiceForm(svc));

        const toggleBtn = document.createElement('button');
        toggleBtn.type = 'button';
        toggleBtn.className = svc.is_active ? 'ghost-btn' : 'ghost-btn bordered';
        toggleBtn.textContent = svc.is_active ? 'Desactivar' : 'Activar';
        toggleBtn.addEventListener('click', () => toggleServiceActive(svc));

        actionsWrap.append(editBtn, toggleBtn);
        tdActions.appendChild(actionsWrap);

        tr.append(thName, tdCat, tdDur, tdPrice, tdActions);
        tbody.appendChild(tr);
    });

    table.style.display = '';
    emptyState.style.display = 'none';
}


function openServiceForm(service = null) {
    const card = document.getElementById('serviceFormCard');
    const title = document.getElementById('serviceFormTitle');
    const editId = document.getElementById('serviceEditId');
    const nameInput = document.getElementById('serviceName');
    const catInput = document.getElementById('serviceCategory');
    const priceInput = document.getElementById('servicePrice');
    const durInput = document.getElementById('serviceDuration');
    const deleteBtn = document.getElementById('serviceDeleteBtn');
    const msg = document.getElementById('serviceFormMsg');

    msg.textContent = '';
    refreshServiceCategories();

    if (service) {
        title.textContent = 'Editar servicio';
        editId.value = service.id;
        nameInput.value = service.name;
        catInput.value = service.category || '';
        priceInput.value = Number(service.price || 0).toFixed(2);
        durInput.value = service.duration_minutes || 30;
        deleteBtn.hidden = false;
    } else {
        title.textContent = 'Nuevo servicio';
        editId.value = '';
        nameInput.value = '';
        catInput.value = '';
        priceInput.value = '';
        durInput.value = '30';
        deleteBtn.hidden = true;
    }

    card.hidden = false;
    nameInput.focus();
}


function closeServiceForm() {
    const card = document.getElementById('serviceFormCard');
    if (!card) return;
    card.hidden = true;
    document.getElementById('serviceEditId').value = '';
    document.getElementById('serviceFormMsg').textContent = '';
    document.getElementById('serviceDeleteBtn').hidden = true;
}


async function saveService(event) {
    event.preventDefault();
    if (!currentSalonId || !currentToken) return;

    const editId = document.getElementById('serviceEditId').value;
    const name = document.getElementById('serviceName').value.trim();
    const category = document.getElementById('serviceCategory').value.trim() || null;
    const price = Number(document.getElementById('servicePrice').value);
    const duration_minutes = Number.parseInt(document.getElementById('serviceDuration').value, 10);
    const msg = document.getElementById('serviceFormMsg');
    const saveBtn = document.getElementById('serviceSaveBtn');

    if (!name) {
        msg.textContent = 'El nombre es obligatorio.';
        return;
    }
    if (!Number.isFinite(price) || price < 0) {
        msg.textContent = 'Ingresa un precio válido (0 o mayor).';
        return;
    }
    if (!Number.isFinite(duration_minutes) || duration_minutes < 5 || duration_minutes > 600) {
        msg.textContent = 'La duración debe estar entre 5 y 600 minutos.';
        return;
    }

    saveBtn.disabled = true;
    msg.textContent = 'Guardando...';

    const url = editId
        ? `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/services/${encodeURIComponent(editId)}`
        : `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/services`;
    const method = editId ? 'PATCH' : 'POST';

    try {
        const res = await fetch(url, {
            method,
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${currentToken}`,
            },
            body: JSON.stringify({ name, category, price, duration_minutes }),
        });
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            msg.textContent = data.detail || 'No se pudo guardar el servicio.';
            return;
        }
        closeServiceForm();
        await loadServices();
    } catch (e) {
        msg.textContent = 'Error de red al guardar.';
    } finally {
        saveBtn.disabled = false;
    }
}


async function toggleServiceActive(service) {
    if (!currentSalonId || !currentToken || !service) return;
    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/services/${encodeURIComponent(service.id)}`,
            {
                method: 'PATCH',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ is_active: !service.is_active }),
            }
        );
        if (res.status === 401) return logout();
        if (res.ok) {
            await loadServices();
        }
    } catch (e) {
        console.error('Error toggling service state:', e);
    }
}


async function deleteService() {
    const editId = document.getElementById('serviceEditId').value;
    if (!currentSalonId || !currentToken || !editId) return;
    const svc = servicesCache.find(s => s.id === editId);
    const label = svc ? svc.name : 'este servicio';
    if (!window.confirm(`¿Eliminar "${label}" permanentemente?`)) return;

    const msg = document.getElementById('serviceFormMsg');
    const deleteBtn = document.getElementById('serviceDeleteBtn');
    deleteBtn.disabled = true;
    msg.textContent = 'Eliminando...';

    try {
        const res = await fetch(
            `${API_BASE}/api/salons/${encodeURIComponent(currentSalonId)}/services/${encodeURIComponent(editId)}`,
            {
                method: 'DELETE',
                headers: { 'Authorization': `Bearer ${currentToken}` },
            }
        );
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            msg.textContent = data.detail || 'No se pudo eliminar el servicio.';
            return;
        }
        closeServiceForm();
        await loadServices();
    } catch (e) {
        msg.textContent = 'Error de red al eliminar.';
    } finally {
        deleteBtn.disabled = false;
    }
}

