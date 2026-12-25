const API_BASE = window.location.origin;
let currentSalonId = null;
let currentSalonTimezone = 'UTC';
let currentToken = null;
let currentRole = null;
let salonsCache = [];
let salonRequestSeq = 0;
let messagesRequestSeq = 0;
let sseReconnectTimer = null;
let lastMessagesSignature = '';


function togglePasswordVisibility() {
    const input = document.getElementById('password');
    const btn = document.getElementById('togglePasswordBtn');
    const eye = document.getElementById('eyeIcon');
    const eyeOff = document.getElementById('eyeOffIcon');
    const reveal = input.type === 'password';
    input.type = reveal ? 'text' : 'password';
    eye.style.display = reveal ? 'none' : 'block';
    eyeOff.style.display = reveal ? 'block' : 'none';
    btn.setAttribute('aria-pressed', String(reveal));
    btn.setAttribute('aria-label', reveal ? 'Ocultar contraseña' : 'Mostrar contraseña');
}


let errorTimer = null;
function showError(message) {
    const errorDiv = document.getElementById('errorMessage');
    const textEl = document.getElementById('errorMessageText');
    textEl.textContent = message;
    errorDiv.style.display = 'flex';
    if (errorTimer) clearTimeout(errorTimer);
    errorTimer = setTimeout(() => {
        errorDiv.style.display = 'none';
    }, 6000);
}


const TAB_PANELS = {
    hoy: { tab: 'tab-hoy', panel: 'panelHoy' },
    services: { tab: 'tab-services', panel: 'panelServices' },
    schedule: { tab: 'tab-schedule', panel: 'panelSchedule' },
    advisor: { tab: 'tab-advisor', panel: 'panelAdvisor' },
    admin: { tab: 'tab-admin', panel: 'panelAdmin' },
};

const DEFAULT_SERVICE_CATEGORIES = [
    'Peluquería',
    'Colorimetría',
    'Uñas',
    'Cejas y pestañas',
    'Estética',
    'Barbería',
];

const WEEK_DAYS = [
    'Lunes',
    'Martes',
    'Miércoles',
    'Jueves',
    'Viernes',
    'Sábado',
    'Domingo',
];

let lastAppointments = [];
let servicesCache = [];
let stylistsCache = [];
let overridesCache = [];
let hoursDraft = {
    '0': [['09:00', '12:00'], ['13:30', '17:00']],
    '1': [['09:00', '12:00'], ['13:30', '17:00']],
    '2': [['09:00', '12:00'], ['13:30', '17:00']],
    '3': [['09:00', '12:00'], ['13:30', '17:00']],
    '4': [['09:00', '12:00'], ['13:30', '17:00']],
    '5': [['09:00', '12:00'], ['13:30', '17:00']],
    '6': [['09:00', '12:00'], ['13:30', '17:00']],
};


function switchTab(tabName) {
    if (!TAB_PANELS[tabName]) return;
    const targetTab = document.getElementById(TAB_PANELS[tabName].tab);
    if (!targetTab || targetTab.hidden) return;

    Object.entries(TAB_PANELS).forEach(([key, ids]) => {
        const tabEl = document.getElementById(ids.tab);
        const panelEl = document.getElementById(ids.panel);
        const active = key === tabName;
        tabEl.setAttribute('aria-selected', String(active));
        tabEl.tabIndex = active ? 0 : -1;
        panelEl.hidden = !active;
    });

    if (tabName === 'services') {
        loadServices();
    } else if (tabName === 'schedule') {
        loadSchedule();
    } else if (tabName === 'advisor') {
        loadConversations();
    } else if (tabName === 'admin') {
        loadAdminUsers();
    }
}


function initTabKeyboardNav() {
    const tablist = document.querySelector('[role="tablist"]');
    if (!tablist) return;
    tablist.addEventListener('keydown', (event) => {
        const visibleTabs = Array.from(tablist.querySelectorAll('[role="tab"]')).filter(t => !t.hidden);
        const currentIdx = visibleTabs.indexOf(document.activeElement);
        if (currentIdx === -1) return;

        let nextIdx = -1;
        if (event.key === 'ArrowRight') nextIdx = (currentIdx + 1) % visibleTabs.length;
        else if (event.key === 'ArrowLeft') nextIdx = (currentIdx - 1 + visibleTabs.length) % visibleTabs.length;
        else if (event.key === 'Home') nextIdx = 0;
        else if (event.key === 'End') nextIdx = visibleTabs.length - 1;
        else return;

        event.preventDefault();
        const nextTab = visibleTabs[nextIdx];
        const key = Object.keys(TAB_PANELS).find(k => TAB_PANELS[k].tab === nextTab.id);
        if (key) {
            switchTab(key);
            nextTab.focus();
        }
    });
}

initTabKeyboardNav();


function safeSalonTimeZone() {
    try {
        new Intl.DateTimeFormat('en-CA', { timeZone: currentSalonTimezone || 'UTC' });
        return currentSalonTimezone || 'UTC';
    } catch (e) {
        return 'UTC';
    }
}


function formatDateInSalonTZ(dateObj = new Date()) {
    const parts = new Intl.DateTimeFormat('en-CA', {
        timeZone: safeSalonTimeZone(),
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
    }).formatToParts(dateObj);
    const map = Object.fromEntries(parts.map(p => [p.type, p.value]));
    return `${map.year}-${map.month}-${map.day}`;
}


function formatTimeInSalonTZ(dateObj = new Date()) {
    const parts = new Intl.DateTimeFormat('en-GB', {
        timeZone: safeSalonTimeZone(),
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
    }).formatToParts(dateObj);
    const map = Object.fromEntries(parts.map(p => [p.type, p.value]));
    const hh = map.hour === '24' ? '00' : map.hour;
    return `${hh}:${map.minute}`;
}


function updateDateSubtitle(dateStr = null) {
    const target = dateStr || document.getElementById('filterDate').value;
    const el = document.getElementById('todayDate');
    if (!el) return;
    if (!target) {
        el.textContent = '-';
        return;
    }
    const parts = String(target).split('-').map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) {
        el.textContent = target;
        return;
    }
    const utcNoon = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2], 12, 0, 0));
    el.textContent = utcNoon.toLocaleDateString('es-ES', {
        timeZone: 'UTC',
        weekday: 'long',
        day: 'numeric',
        month: 'long',
    });
}


function setToday() {
    const todayStr = formatDateInSalonTZ(new Date());
    document.getElementById('filterDate').value = todayStr;
    updateDateSubtitle(todayStr);
}


let eventSource = null;
let advisorInterval = null;
let selectedWaId = null;
let selectedHumanMode = false;


function setSectionMsg(id, text, kind = '') {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = text;
    el.className = 'section-msg' + (kind ? ` ${kind}` : '');
}

