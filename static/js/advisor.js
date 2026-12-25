function resetChatUI() {
    selectedWaId = null;
    selectedHumanMode = false;
    lastMessagesSignature = '';
    messagesRequestSeq++;
    const peerName = document.getElementById('chatPeerName');
    const peerSub = document.getElementById('chatPeerSub');
    const replyInput = document.getElementById('chatReplyInput');
    const replyBtn = document.getElementById('chatReplyBtn');
    const toggleBtn = document.getElementById('advisorToggleBtn');
    const box = document.getElementById('chatMessages');
    if (peerName) peerName.textContent = 'Selecciona una conversación';
    if (peerSub) peerSub.textContent = '';
    if (replyInput) {
        replyInput.value = '';
        replyInput.disabled = true;
    }
    if (replyBtn) replyBtn.disabled = true;
    if (toggleBtn) toggleBtn.style.display = 'none';
    if (box) {
        box.innerHTML = '<div class="chat-empty">Elige un chat de la izquierda para ver los mensajes o responder manualmente.</div>';
    }
}


function startAdvisorPolling() {
    if (advisorInterval) clearInterval(advisorInterval);
    loadConversations();
    advisorInterval = setInterval(() => {
        if (document.hidden || !currentSalonId || !currentToken) return;
        loadConversations(true);
        if (selectedWaId) loadMessages(selectedWaId, true);
    }, 4000);
}


async function loadConversations(silent = false) {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !currentToken) return;
    try {
        const response = await fetch(
            `${API_BASE}/api/salons/${reqSalonId}/conversations`,
            { headers: { 'Authorization': `Bearer ${currentToken}` } }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (response.status === 401) return logout();
        if (!response.ok) return;
        const data = await response.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;

        const ownerInput = document.getElementById('ownerPhoneInput');
        if (!silent && document.activeElement !== ownerInput) {
            ownerInput.value = data.owner_phone || '';
        }

        const list = data.conversations || [];
        const waitingCount = list.filter(c => c.human_mode).length;
        const badge = document.getElementById('advisorCountBadge');
        if (waitingCount > 0) {
            badge.textContent = String(waitingCount);
            badge.style.display = 'inline-flex';
        } else {
            badge.style.display = 'none';
        }

        const container = document.getElementById('conversationsList');
        container.innerHTML = '';

        if (list.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'chat-empty';
            empty.textContent = 'Aún no hay conversaciones.';
            container.appendChild(empty);
            return;
        }

        list.forEach(conv => {
            const card = document.createElement('button');
            card.type = 'button';
            card.className = 'conv-card' + (conv.wa_id === selectedWaId ? ' active' : '');
            card.addEventListener('click', () => selectConversation(conv.wa_id));

            const top = document.createElement('div');
            top.className = 'conv-card-top';

            const nameEl = document.createElement('span');
            nameEl.className = 'conv-name';
            nameEl.textContent = conv.client_name || conv.wa_id;

            const stateEl = document.createElement('span');
            stateEl.className = 'conv-badge ' + (conv.human_mode ? 'human' : 'bot');
            stateEl.textContent = conv.human_mode ? 'Asesor' : 'Bot';

            top.appendChild(nameEl);
            top.appendChild(stateEl);

            const snippetEl = document.createElement('div');
            snippetEl.className = 'conv-snippet';
            snippetEl.textContent = conv.last_message || conv.wa_id;

            card.appendChild(top);
            card.appendChild(snippetEl);
            container.appendChild(card);

            if (conv.wa_id === selectedWaId) {
                selectedHumanMode = !!conv.human_mode;
                updateAdvisorToggleUI();
            }
        });
    } catch (error) {
        console.error('Error loading conversations:', error);
    }
}


function updateAdvisorToggleUI() {
    const btn = document.getElementById('advisorToggleBtn');
    if (!selectedWaId) {
        btn.style.display = 'none';
        return;
    }
    btn.style.display = 'inline-block';
    if (selectedHumanMode) {
        btn.textContent = 'Devolver al bot';
        btn.className = 'action-btn success';
    } else {
        btn.textContent = 'Tomar control';
        btn.className = 'action-btn warning';
    }
}


async function selectConversation(waId) {
    selectedWaId = waId;
    lastMessagesSignature = '';
    document.getElementById('chatReplyInput').disabled = false;
    document.getElementById('chatReplyBtn').disabled = false;
    await loadMessages(waId, false);
    loadConversations(true);
}


async function loadMessages(waId, silent = false) {
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    const reqMsgSeq = ++messagesRequestSeq;
    if (!reqSalonId || !currentToken || !waId) return;
    try {
        const response = await fetch(
            `${API_BASE}/api/salons/${reqSalonId}/conversations/${encodeURIComponent(waId)}/messages`,
            { headers: { 'Authorization': `Bearer ${currentToken}` } }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq || waId !== selectedWaId || reqMsgSeq !== messagesRequestSeq) return;
        if (response.status === 401) return logout();
        if (!response.ok) return;
        const data = await response.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq || waId !== selectedWaId || reqMsgSeq !== messagesRequestSeq) return;

        document.getElementById('chatPeerName').textContent = data.client_name || waId;
        document.getElementById('chatPeerSub').textContent = waId;
        selectedHumanMode = !!data.human_mode;
        updateAdvisorToggleUI();

        const msgs = data.messages || [];
        const lastMsg = msgs.length > 0 ? msgs[msgs.length - 1] : null;
        const signature = `${waId}:${msgs.length}:${lastMsg ? (lastMsg.id || lastMsg.created_at || '') : ''}:${selectedHumanMode}`;
        if (silent && signature === lastMessagesSignature) return;
        lastMessagesSignature = signature;

        const box = document.getElementById('chatMessages');
        const wasNearBottom = (box.scrollHeight - box.scrollTop - box.clientHeight) < 60;
        box.innerHTML = '';

        if (msgs.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'chat-empty';
            empty.textContent = 'Sin mensajes registrados todavía.';
            box.appendChild(empty);
            return;
        }

        msgs.forEach(m => {
            const bubble = document.createElement('div');
            const sender = ['client', 'bot', 'advisor'].includes(m.sender) ? m.sender : 'bot';
            bubble.className = `chat-bubble ${sender}`;
            bubble.textContent = m.body;

            const meta = document.createElement('span');
            meta.className = 'chat-meta';
            const roleLabel = sender === 'client' ? 'Cliente' : (sender === 'advisor' ? 'Asesor' : 'Bot');
            const ts = m.created_at ? new Date(m.created_at + (m.created_at.endsWith('Z') ? '' : 'Z')).toLocaleTimeString('es-ES', { timeZone: safeSalonTimeZone(), hour: '2-digit', minute: '2-digit' }) : '';
            meta.textContent = ts ? `${roleLabel} · ${ts}` : roleLabel;
            bubble.appendChild(meta);

            box.appendChild(bubble);
        });

        if (!silent || wasNearBottom) {
            box.scrollTop = box.scrollHeight;
        }
    } catch (error) {
        console.error('Error loading messages:', error);
    }
}


async function toggleAdvisorMode() {
    const reqSalonId = currentSalonId;
    const reqWaId = selectedWaId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !reqWaId) return;
    const btn = document.getElementById('advisorToggleBtn');
    btn.disabled = true;
    try {
        const response = await fetch(
            `${API_BASE}/api/salons/${reqSalonId}/conversations/${encodeURIComponent(reqWaId)}/advisor-mode`,
            {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ enabled: !selectedHumanMode }),
            }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq || reqWaId !== selectedWaId) return;
        if (response.status === 401) return logout();
        if (!response.ok) return;
        const data = await response.json();
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq || reqWaId !== selectedWaId) return;
        selectedHumanMode = !!data.human_mode;
        updateAdvisorToggleUI();
        loadConversations(true);
    } catch (error) {
        console.error('Error toggling advisor mode:', error);
    } finally {
        if (reqSalonId === currentSalonId && reqSeq === salonRequestSeq && reqWaId === selectedWaId) {
            btn.disabled = false;
        }
    }
}


async function sendAdvisorReply(event) {
    event.preventDefault();
    const reqSalonId = currentSalonId;
    const reqWaId = selectedWaId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId || !reqWaId) return;
    const input = document.getElementById('chatReplyInput');
    const btn = document.getElementById('chatReplyBtn');
    const message = input.value.trim();
    if (!message) return;

    btn.disabled = true;
    input.disabled = true;
    try {
        const response = await fetch(
            `${API_BASE}/api/salons/${reqSalonId}/conversations/${encodeURIComponent(reqWaId)}/reply`,
            {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ message }),
            }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq || reqWaId !== selectedWaId) return;
        if (response.status === 401) return logout();
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            alert(err.detail || 'No se pudo enviar el mensaje por WhatsApp');
            return;
        }
        input.value = '';
        selectedHumanMode = true;
        updateAdvisorToggleUI();
        await loadMessages(reqWaId, false);
        loadConversations(true);
    } catch (error) {
        console.error('Error sending reply:', error);
        if (reqSalonId === currentSalonId && reqSeq === salonRequestSeq && reqWaId === selectedWaId) {
            alert('Error de red al enviar el mensaje');
        }
    } finally {
        if (currentToken && reqSalonId === currentSalonId && reqSeq === salonRequestSeq && reqWaId === selectedWaId) {
            btn.disabled = false;
            input.disabled = false;
            input.focus();
        }
    }
}


async function saveOwnerPhone(event) {
    event.preventDefault();
    const reqSalonId = currentSalonId;
    const reqSeq = salonRequestSeq;
    if (!reqSalonId) return;
    const input = document.getElementById('ownerPhoneInput');
    const btn = document.getElementById('saveOwnerPhoneBtn');
    btn.disabled = true;
    btn.textContent = 'Guardando...';
    try {
        const response = await fetch(
            `${API_BASE}/api/salons/${reqSalonId}/owner-phone`,
            {
                method: 'PUT',
                headers: {
                    'Content-Type': 'application/json',
                    'Authorization': `Bearer ${currentToken}`,
                },
                body: JSON.stringify({ owner_phone: input.value.trim() || null }),
            }
        );
        if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
        if (response.status === 401) return logout();
        if (response.ok) {
            const data = await response.json();
            if (reqSalonId !== currentSalonId || reqSeq !== salonRequestSeq) return;
            input.value = data.owner_phone || '';
            btn.textContent = 'Guardado ✓';
            setTimeout(() => { btn.textContent = 'Guardar'; }, 1500);
        } else {
            btn.textContent = 'Guardar';
        }
    } catch (error) {
        console.error('Error saving owner phone:', error);
        btn.textContent = 'Guardar';
    } finally {
        btn.disabled = false;
        if (btn.textContent === 'Guardando...') btn.textContent = 'Guardar';
    }
}

