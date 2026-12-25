async function handleLogin(event) {
    event.preventDefault();
    const username = document.getElementById('username').value;
    const password = document.getElementById('password').value;
    const btn = event.target.querySelector('button[type="submit"]');

    btn.disabled = true;
    btn.textContent = 'Entrando...';

    try {
        const response = await fetch(`${API_BASE}/api/auth/login`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password })
        });

        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw new Error(error.detail || 'Credenciales inválidas');
        }

        const data = await response.json();

        currentToken = data.token;
        localStorage.setItem('username', username);
        localStorage.setItem('token', data.token);
        localStorage.setItem('authenticated', 'true');

        await enterDashboard();
    } catch (error) {
        showError(error.message);
    } finally {
        btn.disabled = false;
        btn.textContent = 'Entrar';
    }
}


function logout() {
    salonRequestSeq++;
    if (sseReconnectTimer) {
        clearTimeout(sseReconnectTimer);
        sseReconnectTimer = null;
    }
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }
    if (advisorInterval) {
        clearInterval(advisorInterval);
        advisorInterval = null;
    }
    resetChatUI();
    lastAppointments = [];
    servicesCache = [];
    stylistsCache = [];
    overridesCache = [];
    salonsCache = [];
    hoursDraft = {
        '0': [['09:00', '12:00'], ['13:30', '17:00']],
        '1': [['09:00', '12:00'], ['13:30', '17:00']],
        '2': [['09:00', '12:00'], ['13:30', '17:00']],
        '3': [['09:00', '12:00'], ['13:30', '17:00']],
        '4': [['09:00', '12:00'], ['13:30', '17:00']],
        '5': [['09:00', '12:00'], ['13:30', '17:00']],
        '6': [['09:00', '12:00'], ['13:30', '17:00']],
    };
    ['appointmentsBody', 'servicesBody', 'stylistsBody', 'overridesList', 'hoursRows', 'adminUsersBody', 'conversationsList'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = '';
    });
    const ownerPhone = document.getElementById('ownerPhoneInput');
    if (ownerPhone) ownerPhone.value = '';
    const selector = document.getElementById('salonSelector');
    if (selector) selector.innerHTML = '';
    const staticName = document.getElementById('salonStaticName');
    if (staticName) {
        staticName.textContent = '';
        staticName.style.display = 'none';
    }
    const shiftFrom = document.getElementById('shiftFromTime');
    if (shiftFrom) shiftFrom.value = '';
    closeServiceForm();
    closeStylistForm();
    closeShiftCard();
    closeMoveCard();
    localStorage.removeItem('username');
    localStorage.removeItem('token');
    localStorage.removeItem('authenticated');
    currentSalonId = null;
    currentSalonTimezone = 'UTC';
    currentToken = null;
    currentRole = null;
    document.getElementById('tab-admin').hidden = true;
    document.getElementById('advisorCountBadge').style.display = 'none';
    switchTab('hoy');
    document.getElementById('loginWrapper').style.display = 'flex';
    document.getElementById('dashboard').style.display = 'none';
    document.getElementById('loginForm').reset();
    const pwInput = document.getElementById('password');
    const eye = document.getElementById('eyeIcon');
    const eyeOff = document.getElementById('eyeOffIcon');
    const pwBtn = document.getElementById('togglePasswordBtn');
    if (pwInput) pwInput.type = 'password';
    if (eye) eye.style.display = 'block';
    if (eyeOff) eyeOff.style.display = 'none';
    if (pwBtn) {
        pwBtn.setAttribute('aria-pressed', 'false');
        pwBtn.setAttribute('aria-label', 'Mostrar contraseña');
    }
}


async function enterDashboard() {
    try {
        const meRes = await fetch(`${API_BASE}/api/auth/me`, {
            headers: { 'Authorization': `Bearer ${currentToken}` }
        });
        if (meRes.status === 401 || meRes.status === 403) return logout();
        if (!meRes.ok) {
            showError('Error temporal del servidor al verificar sesión. Intenta de nuevo.');
            return;
        }
        const me = await meRes.json();
        currentRole = me.role;

        document.getElementById('loginWrapper').style.display = 'none';
        document.getElementById('dashboard').style.display = 'block';
        document.getElementById('tab-admin').hidden = currentRole !== 'admin';
        switchTab('hoy');

        setToday();
        await loadSalons();
        if (currentRole === 'admin') {
            loadAdminUsers();
        }
    } catch (error) {
        console.error('Error entering dashboard:', error);
        showError('No se pudo conectar con el servidor. Revisa tu conexión.');
    }
}


async function loadSalons() {
    const reqToken = currentToken;
    if (!reqToken) return;
    try {
        const prevSalonId = currentSalonId;
        const response = await fetch(`${API_BASE}/api/salons`, {
            headers: { 'Authorization': `Bearer ${reqToken}` }
        });

        if (!currentToken || currentToken !== reqToken) return;
        if (response.status === 401) return logout();
        if (!response.ok) throw new Error('Error al cargar salones');

        const data = await response.json();
        if (!currentToken || currentToken !== reqToken) return;
        const selector = document.getElementById('salonSelector');
        const staticName = document.getElementById('salonStaticName');
        const adminSalonSelect = document.getElementById('adminUserSalon');
        selector.innerHTML = '';
        adminSalonSelect.innerHTML = '<option value="">Selecciona un salón...</option>';

        const salons = data.salons || [];
        salonsCache = salons;
        if (salons.length > 0) {
            salons.forEach(salon => {
                const option = document.createElement('option');
                option.value = salon.id;
                option.textContent = salon.name;
                selector.appendChild(option);

                const adminOpt = option.cloneNode(true);
                adminSalonSelect.appendChild(adminOpt);
            });

            if (prevSalonId && salons.some(s => s.id === prevSalonId)) {
                selector.value = prevSalonId;
            }

            if (currentRole === 'owner') {
                selector.style.display = 'none';
                staticName.textContent = salons[0].name;
                staticName.style.display = 'inline';
            } else {
                selector.style.display = 'inline-block';
                staticName.style.display = 'none';
            }

            const nextSalonId = selector.value;
            const salonChanged = nextSalonId !== prevSalonId;
            currentSalonId = nextSalonId;
            const activeSalon = salons.find(s => s.id === currentSalonId);
            currentSalonTimezone = (activeSalon && activeSalon.timezone) ? activeSalon.timezone : 'UTC';
            if (salonChanged) {
                salonRequestSeq++;
                resetChatUI();
                servicesCache = [];
                stylistsCache = [];
                overridesCache = [];
                lastAppointments = [];
                setToday();
            }
            loadStats();
            loadSchedule();
            connectSSE();
            startAdvisorPolling();
        } else {
            salonRequestSeq++;
            currentSalonId = null;
            currentSalonTimezone = 'UTC';
            if (sseReconnectTimer) {
                clearTimeout(sseReconnectTimer);
                sseReconnectTimer = null;
            }
            if (eventSource) {
                eventSource.close();
                eventSource = null;
            }
            if (advisorInterval) {
                clearInterval(advisorInterval);
                advisorInterval = null;
            }
            resetChatUI();
            selector.innerHTML = '<option value="">No hay salones disponibles</option>';
            staticName.style.display = 'none';
            const convList = document.getElementById('conversationsList');
            if (convList) convList.innerHTML = '<div class="chat-empty">No hay salones disponibles.</div>';
            document.getElementById('appointmentsLoading').style.display = 'none';
            document.getElementById('emptyState').style.display = 'block';
        }
    } catch (error) {
        showError('Error al cargar salones');
        console.error(error);
    }
}


function changeSalon() {
    salonRequestSeq++;
    if (sseReconnectTimer) {
        clearTimeout(sseReconnectTimer);
        sseReconnectTimer = null;
    }
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }
    if (advisorInterval) {
        clearInterval(advisorInterval);
        advisorInterval = null;
    }
    currentSalonId = document.getElementById('salonSelector').value;
    const activeSalon = salonsCache.find(s => s.id === currentSalonId);
    currentSalonTimezone = (activeSalon && activeSalon.timezone) ? activeSalon.timezone : 'UTC';
    resetChatUI();
    lastAppointments = [];
    servicesCache = [];
    stylistsCache = [];
    overridesCache = [];
    closeServiceForm();
    closeStylistForm();
    closeShiftCard();
    closeMoveCard();
    document.getElementById('hoursMsg').textContent = '';
    document.getElementById('overrideMsg').textContent = '';
    const shiftFrom = document.getElementById('shiftFromTime');
    if (shiftFrom) shiftFrom.value = '';
    if (currentSalonId) {
        setToday();
        loadStats();
        loadSchedule();
        connectSSE();
        startAdvisorPolling();
    } else {
        const convList = document.getElementById('conversationsList');
        if (convList) convList.innerHTML = '<div class="chat-empty">Selecciona un salón.</div>';
        document.getElementById('appointmentsLoading').style.display = 'none';
        document.getElementById('emptyState').style.display = 'block';
    }
}


window.addEventListener('load', async () => {
    // Procesar respuesta de Google OAuth2 en el hash (#token=... o #auth_error=...)
    if (window.location.hash) {
        const hashParams = new URLSearchParams(window.location.hash.slice(1));
        const oauthToken = hashParams.get('token');
        const authError = hashParams.get('auth_error');
        if (oauthToken || authError) {
            history.replaceState(null, '', window.location.pathname);
        }
        if (oauthToken) {
            currentToken = oauthToken;
            localStorage.setItem('token', oauthToken);
            localStorage.setItem('authenticated', 'true');
        } else if (authError) {
            const messages = {
                unauthorized: 'Este correo aún no tiene un salón asignado.',
                invalid_state: 'Sesión de Google expirada, intenta de nuevo.',
                google_error: 'No se pudo validar tu cuenta con Google.',
            };
            showError(messages[authError] || 'No se pudo iniciar sesión con Google.');
        }
    }

    // Mostrar botón de Google si está configurado; si no, abrir form de usuario/contraseña
    const adminDetails = document.getElementById('adminLoginDetails');
    let googleEnabled = false;
    try {
        const cfgRes = await fetch(`${API_BASE}/api/auth/config`);
        if (cfgRes.ok) {
            const cfg = await cfgRes.json();
            googleEnabled = !!cfg.google_enabled;
        }
    } catch (e) {
        console.error('Error loading auth config:', e);
    }
    if (googleEnabled) {
        document.getElementById('googleLoginWrap').style.display = 'block';
        adminDetails.open = false;
    } else {
        adminDetails.open = true;
    }

    if (localStorage.getItem('authenticated') && localStorage.getItem('token')) {
        currentToken = localStorage.getItem('token');
        await enterDashboard();
    }
});

