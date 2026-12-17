// Shared dashboard state & core UI/network utilities

export const state = {
    currentLangData: {},
    historyData: [],
    offset: 0,
    limit: 20,
    hasMore: true,
    isSyncing: false,
    isLoading: false,
    currentFilters: { type: 'all', year: 'all', month: 'all', search: '' },
    statsCache: { movies: 0, moviesHours: 0, episodes: 0, episodesHours: 0 },
    logInterval: null,
    activeLang: navigator.language,
    currentWeekStart: null,
};

// --- TOAST NOTIFICATION SYSTEM ---
export function showToast(message, type = 'info', duration = 4000) {
    const container = document.getElementById('toast-container');
    if (!container) return;
    const icons = {
        error: '<i class="fas fa-times-circle"></i>',
        success: '<i class="fas fa-check-circle"></i>',
        info: '<i class="fas fa-info-circle"></i>',
    };
    const toast = document.createElement('div');
    toast.className = `toast toast-${type}`;
    const iconSpan = document.createElement('span');
    iconSpan.className = 'toast-icon';
    iconSpan.innerHTML = icons[type] || icons.info;
    const msgSpan = document.createElement('span');
    msgSpan.textContent = message;
    toast.appendChild(iconSpan);
    toast.appendChild(msgSpan);
    container.appendChild(toast);
    const remove = () => {
        toast.classList.add('toast-out');
        toast.addEventListener('animationend', () => toast.remove(), { once: true });
    };
    setTimeout(remove, duration);
    toast.addEventListener('click', remove);
}

// --- GENERIC CONFIRM MODAL ---
export function customConfirm(message) {
    return new Promise((resolve) => {
        const modal = document.getElementById('generic-confirm-modal');
        const msgEl = document.getElementById('generic-confirm-message');
        const btnYes = document.getElementById('generic-confirm-yes');
        const btnNo = document.getElementById('generic-confirm-no');

        msgEl.textContent = message;
        modal.classList.remove('hidden');

        const handleYes = () => { cleanup(); resolve(true); };
        const handleNo = () => { cleanup(); resolve(false); };

        const cleanup = () => {
            modal.classList.add('hidden');
            btnYes.removeEventListener('click', handleYes);
            btnNo.removeEventListener('click', handleNo);
        };

        btnYes.addEventListener('click', handleYes);
        btnNo.addEventListener('click', handleNo);
    });
}

// Alert-style dialog: reuses the confirm modal but hides the No button
export function customAlert(message) {
    return new Promise((resolve) => {
        const modal = document.getElementById('generic-confirm-modal');
        const msgEl = document.getElementById('generic-confirm-message');
        const btnYes = document.getElementById('generic-confirm-yes');
        const btnNo = document.getElementById('generic-confirm-no');

        msgEl.textContent = message;
        btnNo.style.display = 'none';
        modal.classList.remove('hidden');

        const handleOk = () => {
            modal.classList.add('hidden');
            btnNo.style.display = '';
            btnYes.removeEventListener('click', handleOk);
            resolve();
        };

        btnYes.addEventListener('click', handleOk);
    });
}

// --- FULLSCREEN OVERLAY SYSTEM ---
export function showProcessingOverlay(title, subtitle) {
    const overlay = document.getElementById('loading-overlay');
    if (!overlay) return;
    document.getElementById('overlay-title').textContent = title || state.currentLangData.overlay_processing || 'Processing request';
    document.getElementById('overlay-subtitle').textContent = subtitle || state.currentLangData.overlay_wait || 'Please wait...';

    // Restore initial spinner
    const iconContainer = document.getElementById('loading-overlay-icon');
    if (iconContainer) {
        iconContainer.innerHTML = '<div class="spinner-premium"></div>';
    }

    overlay.classList.remove('hidden');
}

export function updateOverlayResult(type, title, subtitle) {
    const overlay = document.getElementById('loading-overlay');
    if (!overlay) return;

    document.getElementById('overlay-title').textContent = title;

    const subtitleEl = document.getElementById('overlay-subtitle');
    if (subtitle !== undefined) {
        subtitleEl.textContent = subtitle;
        subtitleEl.style.display = subtitle ? 'block' : 'none';
    } else {
        subtitleEl.textContent = '';
        subtitleEl.style.display = 'none';
    }

    // Allow closing on click only if it's an error
    overlay.onclick = function () {
        if (type === 'error') {
            overlay.classList.add('hidden');
        }
    };
    if (type !== 'error') {
        overlay.onclick = null;
    }

    const iconContainer = document.getElementById('loading-overlay-icon');
    if (iconContainer) {
        if (type === 'success') {
            iconContainer.innerHTML = `
                <svg class="svg-anim" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 52 52">
                    <circle class="circle" cx="26" cy="26" r="25" stroke="#3fb950"/>
                    <path class="check" stroke="#3fb950" d="M14.1 27.2l7.1 7.2 16.7-16.8"/>
                </svg>
            `;
        } else {
            iconContainer.innerHTML = `
                <svg class="svg-anim" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 52 52">
                    <circle class="circle" cx="26" cy="26" r="25" stroke="#f85149"/>
                    <path class="cross" stroke="#f85149" d="M16 16 36 36 M36 16 16 36"/>
                </svg>
            `;
        }
    }
}

export function hideOverlay(delay = 2000) {
    const overlay = document.getElementById('loading-overlay');
    if (!overlay) return;
    setTimeout(() => {
        overlay.classList.add('hidden');
    }, delay);
}

// Helper to get token value
export function getAuthToken() {
    return ""; // Token is now securely handled via HttpOnly cookies
}

export function escapeHTML(str) {
    if (!str) return "";
    return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

// Wrapper for fetch to ensure auth is always sent
export async function apiFetch(url, options = {}) {
    if (!options.headers) options.headers = {};
    let token = getAuthToken();
    if (token) {
        // Backend returns "Basic <password>", don't duplicate "Basic "
        if (token.startsWith("Basic ")) {
            options.headers['Authorization'] = token;
        } else {
            options.headers['Authorization'] = `Basic ${token}`;
        }
    }
    return fetch(url, options);
}

export async function logout() {
    try {
        await apiFetch('/api/logout', { method: 'POST' });
    } catch (e) { }
    document.getElementById('dashboard').classList.add('hidden');
    document.getElementById('login-overlay').classList.remove('hidden');
    if (window._syncpk_ws) {
        try { window._syncpk_ws.close(); } catch (e) { }
        window._syncpk_ws = null;
    }
}

// --- CUSTOM TOOLTIP HELPERS ---
export function setTooltip(el, text) {
    if (!el) return;
    el.removeAttribute('title');
    if (text && String(text).trim()) {
        el.dataset.tooltip = String(text).trim();
    } else {
        delete el.dataset.tooltip;
    }
}

export function initCustomTooltips() {
    if (document.getElementById('syncpk-tooltip')) return;

    // Migrate any static [title] attributes already in the DOM
    document.querySelectorAll('[title]').forEach((el) => {
        const txt = el.getAttribute('title');
        setTooltip(el, txt);
    });

    const tip = document.createElement('div');
    tip.id = 'syncpk-tooltip';
    tip.className = 'syncpk-tooltip';
    tip.setAttribute('role', 'tooltip');
    document.body.appendChild(tip);

    let activeTarget = null;
    let showTimer = null;

    const hide = () => {
        if (showTimer) {
            clearTimeout(showTimer);
            showTimer = null;
        }
        activeTarget = null;
        tip.classList.remove('visible');
    };

    const position = (target) => {
        const rect = target.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) {
            hide();
            return;
        }
        const pad = 10;
        const gap = 10;
        const tipRect = tip.getBoundingClientRect();
        const vw = window.innerWidth;
        const vh = window.innerHeight;

        let placement = 'top';
        let top = rect.top - tipRect.height - gap;
        if (top < pad && rect.bottom + gap + tipRect.height <= vh - pad) {
            placement = 'bottom';
            top = rect.bottom + gap;
        } else if (top < pad) {
            top = pad;
        }

        const targetCenterX = rect.left + rect.width / 2;
        let left = targetCenterX - tipRect.width / 2;
        left = Math.max(pad, Math.min(left, vw - tipRect.width - pad));

        const arrowX = Math.max(14, Math.min(tipRect.width - 14, targetCenterX - left));
        tip.style.setProperty('--tooltip-arrow-x', `${arrowX}px`);
        tip.dataset.placement = placement;
        tip.style.left = `${Math.round(left)}px`;
        tip.style.top = `${Math.round(top)}px`;
    };

    const showFor = (target) => {
        const text = target.dataset.tooltip;
        if (!text) {
            hide();
            return;
        }
        activeTarget = target;
        if (showTimer) clearTimeout(showTimer);
        showTimer = setTimeout(() => {
            if (activeTarget !== target || !target.isConnected) return;
            tip.textContent = target.dataset.tooltip || '';
            if (!tip.textContent) {
                hide();
                return;
            }
            position(target);
            tip.classList.add('visible');
        }, 160);
    };

    const resolveTarget = (node) => {
        if (!(node instanceof Element)) return null;
        // Intercept any late/dynamic native [title] attribute before browser renders yellow box
        const withTitle = node.closest('[title]');
        if (withTitle) {
            setTooltip(withTitle, withTitle.getAttribute('title'));
        }
        const candidate = node.closest('[data-tooltip]');
        if (!candidate || candidate.classList.contains('fab-action')) return null;
        return candidate;
    };

    document.addEventListener('pointerover', (e) => {
        if (e.pointerType === 'touch') return;
        const target = resolveTarget(e.target);
        if (!target) {
            if (activeTarget) hide();
            return;
        }
        if (target === activeTarget) return;
        showFor(target);
    }, true);

    document.addEventListener('pointerout', (e) => {
        if (!activeTarget) return;
        const related = e.relatedTarget instanceof Element ? e.relatedTarget : null;
        if (related && activeTarget.contains(related)) return;
        hide();
    }, true);

    document.addEventListener('focusin', (e) => {
        const target = resolveTarget(e.target);
        if (target && e.target.matches(':focus-visible')) {
            showFor(target);
        }
    }, true);

    document.addEventListener('focusout', hide, true);
    document.addEventListener('pointerdown', hide, true);
    document.addEventListener('scroll', hide, true);
    document.addEventListener('wheel', hide, { passive: true, capture: true });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') hide();
    });
    window.addEventListener('blur', hide);
}

// --- MODAL BACKGROUND SCROLL LOCK ---
export function initModalScrollLock() {
    const syncLock = () => {
        const hasOpenModal = Array.from(document.querySelectorAll('.overlay')).some(
            (el) => !el.classList.contains('hidden')
        );
        document.documentElement.classList.toggle('modal-open', hasOpenModal);
        document.body.classList.toggle('modal-open', hasOpenModal);
    };

    const observer = new MutationObserver(syncLock);
    document.querySelectorAll('.overlay').forEach((overlay) => {
        observer.observe(overlay, { attributes: true, attributeFilter: ['class'] });
    });

    // Block wheel events on dimmed modal backdrops & non-scrollable modal areas so page never scrolls behind
    document.addEventListener('wheel', (e) => {
        const overlay = e.target instanceof Element ? e.target.closest('.overlay:not(.hidden)') : null;
        if (!overlay) return;

        let el = e.target instanceof Element ? e.target : null;
        while (el && el !== overlay) {
            const style = window.getComputedStyle(el);
            const canScrollY = (style.overflowY === 'auto' || style.overflowY === 'scroll') && el.scrollHeight > el.clientHeight + 1;
            const canScrollX = (style.overflowX === 'auto' || style.overflowX === 'scroll') && el.scrollWidth > el.clientWidth + 1;
            if (canScrollY || canScrollX) {
                return; // Let the scrollable container inside the modal handle it normally
            }
            el = el.parentElement;
        }
        e.preventDefault();
    }, { passive: false });

    syncLock();
}

