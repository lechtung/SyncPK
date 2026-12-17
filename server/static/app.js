// SyncPK Dashboard entry point (native ES module)

import {
    state,
    apiFetch,
    customConfirm,
    customAlert,
    logout,
    initCustomTooltips,
    initModalScrollLock,
} from './js/state.js';
import {
    populateYearFilter,
    populateMonthFilter,
    reloadHistory,
    loadMoreHistory,
    loadStats,
    closeAllKebabDropdowns,
    toggleDropdown,
    deleteItem,
    generateTimeline,
    initTimelineScrollSync,
} from './js/history.js';
import {
    openEditModal,
    updateBulkOptionsUI,
    openRefreshModal,
    openFixMatchModal,
    initModals,
} from './js/modals.js';
import {
    loadUIConfig,
    loadTranslations,
    openLogViewer,
    closeLogViewer,
    checkUpdates,
    dismissUpdate,
    triggerUpdate,
    setupConfigModal,
    switchTab,
    toggleWebhooks,
    toggleAcc,
    initPickers,
    copyWebhookUrl,
} from './js/settings.js';
import { connectWebSocket } from './js/ws.js';

function initDropdowns() {
    document.querySelectorAll('.c-dropdown').forEach(dd => {
        let trigger = dd.querySelector('.c-dropdown-trigger');
        trigger.addEventListener('click', (e) => {
            e.stopPropagation();
            let wasOpen = dd.classList.contains('open');
            document.querySelectorAll('.c-dropdown').forEach(other => {
                other.classList.remove('open');
            });
            if (!wasOpen) {
                dd.classList.add('open');
            }
        });

        dd.querySelectorAll('.c-dropdown-item').forEach(item => {
            item.addEventListener('click', (e) => {
                e.stopPropagation();
                let value = item.dataset.value;
                let filterId = dd.dataset.filter;
                let valEl = dd.querySelector('.c-dropdown-value');

                dd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                item.classList.add('selected');
                if (valEl) valEl.textContent = item.textContent;
                dd.classList.remove('open');

                if (filterId) {
                    state.currentFilters[filterId] = value;
                    reloadHistory();
                } else {
                    dd.dataset.currentValue = value;
                    if (dd.id === 'editScope-dd' || dd.id === 'editDistMode-dd') {
                        updateBulkOptionsUI();
                    }
                    if (dd.id === 'refreshScope-dd') {
                        const daysContainer = document.getElementById('refresh-days-container');
                        if (daysContainer) {
                            if (value === 'days') daysContainer.classList.remove('hidden');
                            else daysContainer.classList.add('hidden');
                        }
                    }
                }
            });
        });
    });

    document.addEventListener('click', () => {
        document.querySelectorAll('.c-dropdown.open').forEach(dd => {
            dd.classList.remove('open');
        });
    });
}

function setupEventListeners() {
    let searchTimeout;
    document.getElementById('search-input').addEventListener('input', e => {
        clearTimeout(searchTimeout);
        searchTimeout = setTimeout(() => {
            state.currentFilters.search = e.target.value;
            reloadHistory();
        }, 500);
    });

    window.addEventListener('scroll', () => {
        if (window.innerHeight + window.scrollY >= document.body.offsetHeight - 200) {
            loadMoreHistory();
        }
    });

    document.addEventListener('click', e => {
        if (!e.target.closest('.c-dropdown')) {
            document.querySelectorAll('.c-dropdown').forEach(d => d.classList.remove('open'));
        }
        if (!e.target.closest('.kebab-menu-btn') && !e.target.closest('.kebab-dropdown')) {
            closeAllKebabDropdowns();
        }
        if (!e.target.closest('#manual-search-results') && !e.target.closest('#manual-search-input')) {
            let resBox = document.getElementById('manual-search-results');
            if (resBox) resBox.classList.add('hidden');
        }
    });

    let closeLogBtn = document.getElementById('close-log-btn');
    if (closeLogBtn) closeLogBtn.addEventListener('click', closeLogViewer);

    document.getElementById('edit-cancel-btn').addEventListener('click', () => {
        document.getElementById('edit-modal').classList.add('hidden');
    });

    const refreshCancelBtn = document.getElementById('refresh-cancel-btn');
    if (refreshCancelBtn) {
        refreshCancelBtn.addEventListener('click', () => {
            document.getElementById('refresh-modal').classList.add('hidden');
        });
    }

    const fixCancelBtn = document.getElementById('fix-cancel-btn');
    if (fixCancelBtn) {
        fixCancelBtn.addEventListener('click', () => {
            document.getElementById('fix-match-modal').classList.add('hidden');
        });
    }

    const mediaDetailCloseBtn = document.getElementById('media-detail-close-btn');
    if (mediaDetailCloseBtn) {
        mediaDetailCloseBtn.addEventListener('click', () => {
            document.getElementById('media-detail-modal').classList.add('hidden');
        });
    }

    const mediaDetailRetryBtn = document.getElementById('media-detail-retry-btn');
    if (mediaDetailRetryBtn) {
        mediaDetailRetryBtn.addEventListener('click', () => {
            document.getElementById('media-detail-modal').classList.add('hidden');
        });
    }

    const fabLogout = document.getElementById('fab-logout');
    if (fabLogout) {
        fabLogout.addEventListener('click', logout);
    }

    const bulkProgressCloseBtn = document.getElementById('bulk-progress-close-btn');
    if (bulkProgressCloseBtn) {
        bulkProgressCloseBtn.addEventListener('click', () => {
            document.getElementById('bulk-progress-modal').classList.add('hidden');
        });
    }

    const mediaDetailModal = document.getElementById('media-detail-modal');
    if (mediaDetailModal) {
        mediaDetailModal.addEventListener('click', (e) => {
            if (e.target === mediaDetailModal || e.target.classList.contains('media-detail-wrapper')) {
                mediaDetailModal.classList.add('hidden');
            }
        });
    }

    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            ['media-detail-modal', 'edit-modal', 'refresh-modal', 'fix-match-modal', 'manual-modal', 'confirm-modal', 'config-modal', 'log-modal', 'update-modal', 'about-modal', 'bulk-progress-modal'].forEach(id => {
                const modal = document.getElementById(id);
                if (modal && !modal.classList.contains('hidden')) {
                    if (id === 'update-modal') {
                        dismissUpdate();
                    } else {
                        modal.classList.add('hidden');
                    }
                }
            });
        }
    });

    let updateDismissBtn = document.getElementById('update-dismiss-btn');
    if (updateDismissBtn) updateDismissBtn.addEventListener('click', dismissUpdate);

    let updateNowBtn = document.getElementById('update-now-btn');
    if (updateNowBtn) updateNowBtn.addEventListener('click', triggerUpdate);
}

async function doLogin() {
    const pwd = document.getElementById('password-input').value;
    try {
        const res = await fetch('/api/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password: pwd }),
        });
        if (res.ok) {
            await res.json();
            document.getElementById('login-overlay').classList.add('hidden');
            showDashboard();
        } else {
            document.getElementById('login-error').classList.remove('hidden');
        }
    } catch (e) {
        document.getElementById('login-error').classList.remove('hidden');
    }
}

function showDashboard() {
    document.getElementById('login-overlay').classList.add('hidden');
    document.getElementById('dashboard').classList.remove('hidden');
    loadStats();
    reloadHistory();
    generateTimeline();
    connectWebSocket();
    checkUpdates();
}

async function init() {
    initModalScrollLock();
    initCustomTooltips();
    await loadTranslations();
    await loadUIConfig();

    setupEventListeners();
    initDropdowns();
    initModals(openLogViewer);
    setupConfigModal();
    initPickers();
    initTimelineScrollSync();
    populateYearFilter();
    populateMonthFilter();

    try {
        const res = await apiFetch('/api/config');
        if (res.ok) {
            showDashboard();
        } else {
            document.getElementById('login-overlay').classList.remove('hidden');
        }
    } catch (e) {
        document.getElementById('login-overlay').classList.remove('hidden');
    }
}

// Expose handlers referenced by inline HTML attributes and cross-module hooks
Object.assign(window, {
    customConfirm,
    customAlert,
    doLogin,
    logout,
    switchTab,
    toggleWebhooks,
    toggleAcc,
    copyWebhookUrl,
    closeAllKebabDropdowns,
    toggleDropdown,
    deleteItem,
    openEditModal,
    updateBulkOptionsUI,
    openRefreshModal,
    openFixMatchModal,
});

document.addEventListener('DOMContentLoaded', init);
