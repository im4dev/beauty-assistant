async function loadAdminUsers() {
    const reqToken = currentToken;
    if (currentRole !== 'admin' || !reqToken) return;
    try {
        const res = await fetch(`${API_BASE}/api/admin/users`, {
            headers: { 'Authorization': `Bearer ${reqToken}` }
        });
        if (!currentToken || currentToken !== reqToken) return;
        if (res.status === 401) return logout();
        if (!res.ok) return;
        const data = await res.json();
        if (!currentToken || currentToken !== reqToken) return;
        const tbody = document.getElementById('adminUsersBody');
        tbody.innerHTML = '';

        (data.users || []).forEach(u => {
            const tr = document.createElement('tr');
            const tdEmail = document.createElement('td');
            tdEmail.textContent = u.email;
            const tdRole = document.createElement('td');
            tdRole.textContent = u.role;
            const tdSalon = document.createElement('td');
            tdSalon.textContent = u.salon_name || (u.role === 'admin' ? 'Todos' : '-');
            const tdStatus = document.createElement('td');
            tdStatus.textContent = u.is_active ? 'Activo' : 'Inactivo';
            const tdAct = document.createElement('td');
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'action-btn ' + (u.is_active ? 'warning' : 'success');
            btn.textContent = u.is_active ? 'Desactivar' : 'Activar';
            btn.addEventListener('click', () => adminToggleUser(u.id, !u.is_active, btn));
            tdAct.appendChild(btn);

            tr.append(tdEmail, tdRole, tdSalon, tdStatus, tdAct);
            tbody.appendChild(tr);
        });
    } catch (error) {
        console.error('Error loading admin users:', error);
    }
}


async function adminCreateUser(event) {
    event.preventDefault();
    const msg = document.getElementById('adminUserMsg');
    const btn = event.target.querySelector('button[type="submit"]');
    const email = document.getElementById('adminUserEmail').value.trim();
    const role = document.getElementById('adminUserRole').value;
    const salonId = role === 'owner' ? document.getElementById('adminUserSalon').value : null;
    if (btn) btn.disabled = true;
    msg.textContent = 'Guardando...';
    try {
        const res = await fetch(`${API_BASE}/api/admin/users`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${currentToken}`,
            },
            body: JSON.stringify({ email, role, salon_id: salonId || null }),
        });
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            msg.textContent = data.detail || 'Error al autorizar correo';
            return;
        }
        document.getElementById('adminUserEmail').value = '';
        msg.textContent = `Autorizado: ${data.email}`;
        loadAdminUsers();
    } catch (e) {
        msg.textContent = 'Error de red';
    } finally {
        if (btn) btn.disabled = false;
    }
}


async function adminToggleUser(userId, active, btnEl = null) {
    if (btnEl) btnEl.disabled = true;
    try {
        const res = await fetch(`${API_BASE}/api/admin/users/${encodeURIComponent(userId)}`, {
            method: 'PATCH',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${currentToken}`,
            },
            body: JSON.stringify({ is_active: active }),
        });
        if (res.status === 401) return logout();
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            const msg = document.getElementById('adminUserMsg');
            if (msg) msg.textContent = data.detail || 'No se pudo actualizar el usuario';
            return;
        }
        loadAdminUsers();
    } catch (e) {
        console.error('Error updating user:', e);
        const msg = document.getElementById('adminUserMsg');
        if (msg) msg.textContent = 'Error de red al actualizar usuario';
    } finally {
        if (btnEl) btnEl.disabled = false;
    }
}


async function adminCreateSalon(event) {
    event.preventDefault();
    const msg = document.getElementById('adminSalonMsg');
    const btn = event.target.querySelector('button[type="submit"]');
    const name = document.getElementById('adminSalonName').value.trim();
    const waPhoneId = document.getElementById('adminSalonPhoneId').value.trim();
    const ownerPhone = document.getElementById('adminSalonOwnerPhone').value.trim() || null;
    if (btn) btn.disabled = true;
    msg.textContent = 'Creando...';
    try {
        const res = await fetch(`${API_BASE}/api/admin/salons`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${currentToken}`,
            },
            body: JSON.stringify({ name, wa_phone_number_id: waPhoneId, owner_phone: ownerPhone }),
        });
        if (res.status === 401) return logout();
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            msg.textContent = data.detail || 'Error al crear salón';
            return;
        }
        document.getElementById('adminSalonName').value = '';
        document.getElementById('adminSalonPhoneId').value = '';
        document.getElementById('adminSalonOwnerPhone').value = '';
        msg.textContent = `Creado: ${data.name}`;
        await loadSalons();
    } catch (e) {
        msg.textContent = 'Error de red';
    } finally {
        if (btn) btn.disabled = false;
    }
}

