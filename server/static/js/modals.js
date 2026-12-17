// Edit Date, Refresh Metadata, Fix Match & Manual Add modals + FAB wiring

import {
    state,
    apiFetch,
    escapeHTML,
    showToast,
    showProcessingOverlay,
    updateOverlayResult,
    hideOverlay,
} from './state.js';
import { closeAllKebabDropdowns, reloadHistory } from './history.js';

// --- EDIT DATE MODAL ---
let currentEditId = null;

export function openEditModal(id, dateStr, mediaType) {
    currentEditId = id;
    let modal = document.getElementById('edit-modal');
    let d = new Date(dateStr);
    d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
    document.getElementById('edit-date-input').value = d.toISOString().slice(0, 16);

    let scopeSelect = document.getElementById('editScope-dd');
    let scopeValEl = document.getElementById('editScope-val');
    let scopeTitle = document.getElementById('editScope-title');

    scopeSelect.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
    let defaultItem = scopeSelect.querySelector('.c-dropdown-item[data-value="episode"]');
    if (defaultItem) defaultItem.classList.add('selected');

    if (mediaType === 'episode') {
        scopeSelect.classList.remove('hidden');
        if (scopeTitle) scopeTitle.classList.remove('hidden');
        scopeSelect.dataset.currentValue = 'episode';
        if (state.currentLangData.edit_scope_episode) scopeValEl.textContent = state.currentLangData.edit_scope_episode;
    } else {
        scopeSelect.classList.add('hidden');
        if (scopeTitle) scopeTitle.classList.add('hidden');
        scopeSelect.dataset.currentValue = 'episode';
    }

    let distModeSelect = document.getElementById('editDistMode-dd');
    if (distModeSelect) {
        distModeSelect.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
        let dmItem = distModeSelect.querySelector('.c-dropdown-item[data-value="same"]');
        if (dmItem) dmItem.classList.add('selected');
        distModeSelect.dataset.currentValue = 'same';
        let dmValEl = document.getElementById('editDistMode-val');
        if (dmValEl && state.currentLangData.dist_mode_same) dmValEl.textContent = state.currentLangData.dist_mode_same;

        if (!window.distRadioInit) {
            document.querySelectorAll('input[name="distBetweenType"]').forEach(r => r.addEventListener('change', updateBulkOptionsUI));
            document.querySelectorAll('input[name="distOrder"]').forEach(r => {
                r.addEventListener('change', (e) => {
                    let help = document.getElementById('order-help-text');
                    if (e.target.value === 'asc') help.textContent = state.currentLangData.help_order_asc || "First episode will be assigned to selected date.";
                    else help.textContent = state.currentLangData.help_order_desc || "Last episode will be assigned to selected date.";
                });
            });
            window.distRadioInit = true;
        }

        updateBulkOptionsUI();
    }

    modal.classList.remove('hidden');
}

export function updateBulkOptionsUI() {
    let scopeVal = document.getElementById('editScope-dd').dataset.currentValue || 'episode';
    let bulkContainer = document.getElementById('bulkOptions-container');
    if (!bulkContainer) return;

    if (scopeVal === 'episode') {
        bulkContainer.classList.add('hidden');
        return;
    }

    bulkContainer.classList.remove('hidden');
    let mode = document.getElementById('editDistMode-dd').dataset.currentValue || 'same';

    let fEnd = document.getElementById('field-end-date');
    let fMin = document.getElementById('field-eps-min');
    let fMax = document.getElementById('field-eps-max');
    let fOrder = document.getElementById('field-order');
    let fBetweenType = document.getElementById('field-between-type');
    let labelMin = document.getElementById('label-eps-min');

    fEnd.classList.add('hidden');
    fMin.classList.add('hidden');
    fMax.classList.add('hidden');
    fOrder.classList.add('hidden');
    fBetweenType.classList.add('hidden');

    if (mode === 'fixed') {
        fMin.classList.remove('hidden');
        fOrder.classList.remove('hidden');
        labelMin.textContent = state.currentLangData.label_eps_per_day || "Episodes per day";
    } else if (mode === 'random') {
        fMin.classList.remove('hidden');
        fMax.classList.remove('hidden');
        fOrder.classList.remove('hidden');
        labelMin.textContent = state.currentLangData.label_eps_min || "Min episodes per day";
    } else if (mode === 'between') {
        fEnd.classList.remove('hidden');
        fBetweenType.classList.remove('hidden');
        let isRandom = document.querySelector('input[name="distBetweenType"]:checked').value === 'random';
        if (isRandom) fMax.classList.remove('hidden');
    }
}

function initEditModal() {
    const saveBtn = document.getElementById('edit-save-btn');
    if (!saveBtn) return;

    saveBtn.addEventListener('click', async () => {
        let newVal = document.getElementById('edit-date-input').value;
        if (!newVal) {
            showToast(state.currentLangData.manual_missing_fields || 'Please fill all required fields.', 'info');
            return;
        }

        let scopeSelect = document.getElementById('editScope-dd');
        let scopeVal = scopeSelect.dataset.currentValue || 'episode';

        let finalDateStr = new Date(newVal).toISOString();

        let payload = {
            watched_at: finalDateStr,
            scope: scopeVal,
            sync_remote: document.getElementById('editSyncRemote').checked,
        };

        if (scopeVal !== 'episode') {
            let distMode = document.getElementById('editDistMode-dd').dataset.currentValue || 'same';
            payload.dist_mode = distMode;
            if (distMode === 'fixed') {
                let valMin = document.getElementById('input-eps-min').value;
                if (!valMin) { showToast(state.currentLangData.manual_missing_fields || 'Please fill all required fields.', 'info'); return; }
                payload.eps_per_day = parseInt(valMin) || 1;
                payload.dist_order = document.querySelector('input[name="distOrder"]:checked').value;
            } else if (distMode === 'random') {
                let valMin = document.getElementById('input-eps-min').value;
                let valMax = document.getElementById('input-eps-max').value;
                if (!valMin || !valMax) { showToast(state.currentLangData.manual_missing_fields || 'Please fill all required fields.', 'info'); return; }
                payload.eps_min = parseInt(valMin) || 1;
                payload.eps_max = parseInt(valMax) || 3;
                payload.dist_order = document.querySelector('input[name="distOrder"]:checked').value;
            } else if (distMode === 'between') {
                let endDateStr = document.getElementById('edit-end-date-input').value;
                if (!endDateStr) { showToast(state.currentLangData.manual_missing_fields || 'Please fill all required fields.', 'info'); return; }
                payload.end_date = new Date(endDateStr).toISOString();

                let betweenType = document.querySelector('input[name="distBetweenType"]:checked').value;
                payload.dist_between_type = betweenType;
                if (betweenType === 'random') {
                    let valMax = document.getElementById('input-eps-max').value;
                    if (!valMax) { showToast(state.currentLangData.manual_missing_fields || 'Please fill all required fields.', 'info'); return; }
                    payload.eps_max = parseInt(valMax) || 3;
                }
            }
        }

        document.getElementById('edit-modal').classList.add('hidden');
        document.getElementById('bulk-progress-modal').classList.remove('hidden');
        document.getElementById('bulk-progress-title').textContent = state.currentLangData.overlay_processing || 'Calculating...';
        document.getElementById('bulk-progress-bar').style.width = "0%";
        document.getElementById('bulk-progress-bar').classList.add('indeterminate');
        document.getElementById('bulk-progress-warning').classList.add('hidden');
        document.getElementById('bulk-progress-current').textContent = "0";
        document.getElementById('bulk-progress-total').textContent = "0";

        try {
            let res = await apiFetch(`/api/history/${currentEditId}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });

            let data = null;
            try { data = await res.json(); } catch (e) { }

            if (res.ok && data && data.status === 'success') {
                // Background task started, WebSockets will take over
            } else {
                document.getElementById('bulk-progress-modal').classList.add('hidden');
                let errText = (data && data.errors) ? data.errors.join(', ') : '';
                showToast(errText || state.currentLangData.manual_save_error || 'Error saving.', 'error');
                document.getElementById('edit-modal').classList.remove('hidden');
            }
        } catch (e) {
            console.error(e);
            document.getElementById('bulk-progress-modal').classList.add('hidden');
            showToast(state.currentLangData.network_error || 'Network error.', 'error');
            document.getElementById('edit-modal').classList.remove('hidden');
        }
    });
}

// --- REFRESH METADATA MODAL ---
let currentRefreshItem = null;

export function openRefreshModal(item) {
    currentRefreshItem = item;
    const modal = document.getElementById('refresh-modal');
    if (!modal) return;

    closeAllKebabDropdowns();

    const previewEl = document.getElementById('refresh-item-preview');
    if (previewEl) {
        const titleText = item.media_type === 'movie' ? item.title : `${item.show_title || ''} (T${item.season} · E${item.episode})`;
        previewEl.textContent = titleText;
    }

    const scopeDd = document.getElementById('refreshScope-dd');
    const scopeVal = document.getElementById('refreshScope-val');
    const seriesOpt = document.getElementById('refreshScope-series-item');
    const daysContainer = document.getElementById('refresh-days-container');
    const daysInput = document.getElementById('refresh-days-input');

    if (daysInput) daysInput.value = 7;
    if (daysContainer) daysContainer.classList.add('hidden');

    if (seriesOpt) {
        if (item.media_type === 'episode') {
            seriesOpt.classList.remove('hidden');
        } else {
            seriesOpt.classList.add('hidden');
        }
    }

    if (scopeDd) {
        scopeDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
        const defaultOpt = scopeDd.querySelector('.c-dropdown-item[data-value="item"]');
        if (defaultOpt) defaultOpt.classList.add('selected');
        scopeDd.dataset.currentValue = 'item';
    }
    if (scopeVal) scopeVal.textContent = state.currentLangData.refresh_scope_item || 'This item';

    modal.classList.remove('hidden');
}

function initRefreshModal() {
    const refreshConfirmBtn = document.getElementById('refresh-confirm-btn');
    if (!refreshConfirmBtn) return;

    refreshConfirmBtn.addEventListener('click', async () => {
        if (!currentRefreshItem) return;
        const scopeDd = document.getElementById('refreshScope-dd');
        const scope = scopeDd ? (scopeDd.dataset.currentValue || 'item') : 'item';
        const daysInput = document.getElementById('refresh-days-input');
        const days = daysInput ? (parseInt(daysInput.value) || 7) : 7;

        document.getElementById('refresh-modal').classList.add('hidden');

        showProcessingOverlay(
            state.currentLangData.overlay_refreshing_metadata || 'Refreshing metadata...',
            state.currentLangData.overlay_wait || 'Please wait...'
        );

        try {
            const res = await apiFetch('/api/history/refresh_metadata', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    id: currentRefreshItem.id,
                    scope: scope,
                    days: days,
                }),
            });

            if (res.ok) {
                const data = await res.json();
                const countMsg = data.updated ? `${data.updated} ${state.currentLangData.items_updated || 'items updated'}` : '';
                updateOverlayResult(
                    'success',
                    state.currentLangData.refresh_success || 'Metadata refreshed successfully.',
                    countMsg
                );
                hideOverlay(1500);
            } else {
                const err = await res.json().catch(() => ({}));
                updateOverlayResult('error', err.message || state.currentLangData.refresh_error || 'Error refreshing metadata.', '');
                hideOverlay(3000);
            }
        } catch (e) {
            console.error(e);
            updateOverlayResult('error', state.currentLangData.network_error || 'Network error.', '');
            hideOverlay(3000);
        }
    });
}

// --- FIX MATCH MODAL ---
let currentFixMatchItem = null;
let fixSearchTimeout = null;

export function openFixMatchModal(item) {
    currentFixMatchItem = item;
    const modal = document.getElementById('fix-match-modal');
    if (!modal) return;

    closeAllKebabDropdowns();

    const currentTitleEl = document.getElementById('fix-current-title');
    if (currentTitleEl) {
        const titleText = item.media_type === 'movie' ? item.title : `${item.show_title || item.title || ''} (T${item.season} · E${item.episode})`;
        currentTitleEl.textContent = titleText;
    }

    const searchInput = document.getElementById('fix-search-input');
    const searchResults = document.getElementById('fix-search-results');
    const selectedItemEl = document.getElementById('fix-selected-item');
    const epFields = document.getElementById('fix-episode-fields');
    const scopeContainer = document.getElementById('fix-scope-container');
    const saveBtn = document.getElementById('fix-save-btn');
    const tmdbIdInput = document.getElementById('fix-tmdb-id');
    const mediaTypeInput = document.getElementById('fix-media-type');

    if (searchResults) { searchResults.innerHTML = ''; searchResults.classList.add('hidden'); }
    if (selectedItemEl) selectedItemEl.classList.add('hidden');
    if (epFields) epFields.classList.add('hidden');
    if (scopeContainer) scopeContainer.classList.add('hidden');
    if (saveBtn) saveBtn.classList.add('btn-disabled');
    if (tmdbIdInput) tmdbIdInput.value = '';
    if (mediaTypeInput) mediaTypeInput.value = '';

    const initialQuery = item.media_type === 'movie' ? item.title : (item.show_title || item.title || '');
    if (searchInput) {
        searchInput.value = initialQuery;
        modal.classList.remove('hidden');
        if (initialQuery && initialQuery.length >= 3) {
            triggerFixSearch(initialQuery);
        }
    } else {
        modal.classList.remove('hidden');
    }
}

async function triggerFixSearch(query) {
    const searchResults = document.getElementById('fix-search-results');
    if (!searchResults) return;
    try {
        const lang = navigator.language.split('-')[0] || 'en';
        const res = await apiFetch(`/api/tmdb/search?q=${encodeURIComponent(query)}&lang=${lang}`);
        if (res.ok) {
            const data = await res.json();
            renderFixTMDBResults(data.results || []);
        }
    } catch (err) {
        console.error("Error searching TMDB for fix match", err);
    }
}

function renderFixTMDBResults(results) {
    const searchResults = document.getElementById('fix-search-results');
    if (!searchResults) return;
    searchResults.innerHTML = '';

    if (results.length === 0) {
        searchResults.innerHTML = `<div style="padding:10px; color:#aaa;">${state.currentLangData.no_results || 'No results found'}</div>`;
    } else {
        results.forEach(item => {
            const div = document.createElement('div');
            div.className = 'tmdb-search-item';

            const title = item.title || item.name;
            const year = (item.release_date || item.first_air_date || "").split('-')[0];
            const poster = item.poster_path ? `https://image.tmdb.org/t/p/w92${item.poster_path}` : '';
            const type = item.media_type === 'tv' ? (state.currentLangData.type_series || 'Series') : (state.currentLangData.type_movie || 'Movie');

            div.innerHTML = `
                <img src="${poster}" alt="poster" style="width:36px; height:54px; object-fit:cover; border-radius:3px; background:#222;">
                <div style="flex:1; min-width:0; text-align:left;">
                    <div style="font-weight:bold; color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHTML(title)} <span style="color:#aaa; font-size:0.8rem; font-weight:normal;">(${year})</span></div>
                    <div style="color:var(--accent); font-size:0.8rem;">${type}</div>
                </div>
            `;

            div.addEventListener('click', () => selectFixTMDBItem(item, title, year, poster));
            searchResults.appendChild(div);
        });
    }
    searchResults.classList.remove('hidden');
}

function selectFixTMDBItem(item, title, year, poster) {
    const searchResults = document.getElementById('fix-search-results');
    const searchInput = document.getElementById('fix-search-input');
    const selectedItemEl = document.getElementById('fix-selected-item');
    const epFields = document.getElementById('fix-episode-fields');
    const scopeContainer = document.getElementById('fix-scope-container');
    const saveBtn = document.getElementById('fix-save-btn');

    if (searchResults) searchResults.classList.add('hidden');
    if (searchInput) searchInput.value = title;

    document.getElementById('fix-selected-title').textContent = title;
    document.getElementById('fix-selected-year').textContent = year ? `(${year})` : '';
    document.getElementById('fix-selected-type').textContent = item.media_type === 'tv'
        ? (state.currentLangData.type_series || 'Series')
        : (state.currentLangData.type_movie || 'Movie');
    const posterImg = document.getElementById('fix-selected-poster');
    if (posterImg) {
        if (poster) {
            posterImg.src = poster;
            posterImg.style.display = 'block';
        } else {
            posterImg.style.display = 'none';
        }
    }
    document.getElementById('fix-tmdb-id').value = item.id;
    document.getElementById('fix-media-type').value = item.media_type;

    if (selectedItemEl) selectedItemEl.classList.remove('hidden');

    if (item.media_type === 'tv') {
        if (epFields) epFields.classList.remove('hidden');
        if (scopeContainer) scopeContainer.classList.remove('hidden');
        const sInput = document.getElementById('fix-season-input');
        const eInput = document.getElementById('fix-episode-input');
        if (sInput) sInput.value = (currentFixMatchItem && currentFixMatchItem.season) ? currentFixMatchItem.season : 1;
        if (eInput) eInput.value = (currentFixMatchItem && currentFixMatchItem.episode) ? currentFixMatchItem.episode : 1;

        const scopeDd = document.getElementById('fixScope-dd');
        const scopeVal = document.getElementById('fixScope-val');
        if (scopeDd) {
            scopeDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
            const defaultOpt = scopeDd.querySelector('.c-dropdown-item[data-value="item"]');
            if (defaultOpt) defaultOpt.classList.add('selected');
            scopeDd.dataset.currentValue = 'item';
        }
        if (scopeVal) scopeVal.textContent = state.currentLangData.fix_match_scope_item || 'Only this item';
    } else {
        if (epFields) epFields.classList.add('hidden');
        if (scopeContainer) scopeContainer.classList.add('hidden');
    }

    if (saveBtn) saveBtn.classList.remove('btn-disabled');
}

function initFixMatchModal() {
    const fixSearchInput = document.getElementById('fix-search-input');
    if (fixSearchInput) {
        fixSearchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                e.preventDefault();
                const res = document.getElementById('fix-search-results');
                if (res) res.classList.add('hidden');
            }
        });

        fixSearchInput.addEventListener('input', (e) => {
            clearTimeout(fixSearchTimeout);
            const query = e.target.value.trim();
            const resEl = document.getElementById('fix-search-results');

            if (query.length < 3) {
                if (resEl) resEl.classList.add('hidden');
                return;
            }

            fixSearchTimeout = setTimeout(() => {
                triggerFixSearch(query);
            }, 400);
        });
    }

    const fixSaveBtn = document.getElementById('fix-save-btn');
    if (fixSaveBtn) {
        fixSaveBtn.addEventListener('click', async () => {
            if (!currentFixMatchItem) return;
            const newTmdbId = document.getElementById('fix-tmdb-id').value;
            const mediaType = document.getElementById('fix-media-type').value;

            if (!newTmdbId || !mediaType) {
                showToast(state.currentLangData.manual_missing_fields || 'Please select a title before saving.', 'info');
                return;
            }

            const seasonInput = document.getElementById('fix-season-input');
            const episodeInput = document.getElementById('fix-episode-input');
            const scopeDd = document.getElementById('fixScope-dd');
            const scope = scopeDd ? (scopeDd.dataset.currentValue || 'item') : 'item';

            const payload = {
                id: currentFixMatchItem.id,
                new_tmdb_id: parseInt(newTmdbId),
                media_type: mediaType,
                season: seasonInput ? parseInt(seasonInput.value) || 1 : 1,
                episode: episodeInput ? parseInt(episodeInput.value) || 1 : 1,
                scope: scope,
            };

            document.getElementById('fix-match-modal').classList.add('hidden');

            showProcessingOverlay(
                state.currentLangData.overlay_fixing_match || 'Fixing match...',
                state.currentLangData.overlay_wait || 'Please wait...'
            );

            try {
                const res = await apiFetch('/api/history/fix_match', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                });

                if (res.ok) {
                    const data = await res.json();
                    updateOverlayResult(
                        'success',
                        state.currentLangData.fix_match_success || 'Match fixed successfully.',
                        data.updated ? `${data.updated} ${state.currentLangData.items_updated || 'items updated'}` : ''
                    );
                    hideOverlay(1500);
                } else {
                    const err = await res.json().catch(() => ({}));
                    updateOverlayResult('error', err.message || 'Error fixing match.', '');
                    hideOverlay(3000);
                }
            } catch (e) {
                console.error(e);
                updateOverlayResult('error', state.currentLangData.network_error || 'Network error.', '');
                hideOverlay(3000);
            }
        });
    }
}

// --- FLOATING ACTION BUTTON & MANUAL ADD MODAL ---
function initManualAddAndFab(openLogViewer) {
    document.addEventListener("click", (e) => {
        const headerRight = document.getElementById("header-right");
        const mobileMenuBtn = document.getElementById("mobile-menu-btn");
        if (headerRight && headerRight.classList.contains("open") && mobileMenuBtn) {
            if (!headerRight.contains(e.target) && !mobileMenuBtn.contains(e.target)) {
                headerRight.classList.remove("open");
            }
        }
    });

    const mobileMenuBtn = document.getElementById("mobile-menu-btn");
    if (mobileMenuBtn) {
        mobileMenuBtn.addEventListener("click", () => {
            const headerRight = document.getElementById("header-right");
            if (headerRight) {
                headerRight.classList.toggle("open");
            }
        });
    }

    const fabContainer = document.querySelector('.fab-container');
    const fabMain = document.querySelector('.fab-main');
    const fabAddManual = document.getElementById('fab-add-manual');
    const fabLogs = document.getElementById('fab-logs');
    const manualModal = document.getElementById('manual-modal');
    const cancelManualBtn = document.getElementById('manual-cancel-btn');
    const saveManualBtn = document.getElementById('manual-save-btn');

    if (fabMain) {
        fabMain.addEventListener('click', () => {
            fabContainer.classList.toggle('active');
        });
    }

    if (fabLogs) {
        fabLogs.addEventListener('click', () => {
            fabContainer.classList.remove('active');
            if (openLogViewer) openLogViewer();
        });
    }

    const fabAbout = document.getElementById('fab-about');
    const aboutModal = document.getElementById('about-modal');
    const aboutCloseBtn = document.getElementById('about-close-btn');

    if (fabAbout) {
        fabAbout.addEventListener('click', () => {
            fabContainer.classList.remove('active');
            aboutModal.classList.remove('hidden');
        });
    }

    const logoTrigger = document.getElementById('logo-trigger');
    if (logoTrigger) {
        logoTrigger.addEventListener('click', () => {
            aboutModal.classList.remove('hidden');
        });
    }

    if (aboutCloseBtn) {
        aboutCloseBtn.addEventListener('click', () => {
            aboutModal.classList.add('hidden');
        });
    }

    const mobileAddManualBtn = document.getElementById('add-manual-menu-btn');

    const openManualHandler = () => {
        fabContainer.classList.remove('active');
        document.getElementById('header-right').classList.remove('open');
        manualModal.classList.remove('hidden');
        resetManualForm();
    };

    if (fabAddManual) {
        fabAddManual.addEventListener('click', openManualHandler);
    }

    if (mobileAddManualBtn) {
        mobileAddManualBtn.addEventListener('click', openManualHandler);
    }

    if (cancelManualBtn) {
        cancelManualBtn.addEventListener('click', () => {
            manualModal.classList.add('hidden');
        });
    }

    const searchInput = document.getElementById('manual-search-input');
    const searchResults = document.getElementById('manual-search-results');
    const selectedItem = document.getElementById('manual-selected-item');
    const episodeFields = document.getElementById('manual-episode-fields');
    let searchTimeout;

    if (searchInput) {
        searchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                e.preventDefault();
                searchResults.classList.add('hidden');
            }
        });

        searchInput.addEventListener('input', (e) => {
            clearTimeout(searchTimeout);
            const query = e.target.value.trim();

            if (query.length < 3) {
                searchResults.classList.add('hidden');
                return;
            }

            searchTimeout = setTimeout(async () => {
                try {
                    const lang = navigator.language.split('-')[0] || 'en';
                    const res = await apiFetch(`/api/tmdb/search?q=${encodeURIComponent(query)}&lang=${lang}`);
                    if (res.ok) {
                        const data = await res.json();
                        renderTMDBResults(data.results || []);
                    }
                } catch (err) {
                    console.error("Error searching TMDB", err);
                }
            }, 500);
        });
    }

    function renderTMDBResults(results) {
        searchResults.innerHTML = '';
        if (results.length === 0) {
            searchResults.innerHTML = `<div style="padding:10px; color:#aaa;">${state.currentLangData.no_results || 'No results found'}</div>`;
        } else {
            results.forEach(item => {
                const div = document.createElement('div');
                div.className = 'tmdb-search-item';

                const title = item.title || item.name;
                const year = (item.release_date || item.first_air_date || "").split('-')[0];
                const poster = item.poster_path ? `https://image.tmdb.org/t/p/w92${item.poster_path}` : '';
                const type = item.media_type === 'tv' ? (state.currentLangData.type_series || 'Series') : (state.currentLangData.type_movie || 'Movie');

                div.innerHTML = `
                    <img src="${poster}" alt="poster">
                    <div>
                        <div style="font-weight:bold; color:#fff;">${escapeHTML(title)} <span style="color:#aaa; font-size:0.8rem; font-weight:normal;">(${year})</span></div>
                        <div style="color:var(--accent); font-size:0.8rem;">${type}</div>
                    </div>
                `;

                div.addEventListener('click', () => selectTMDBItem(item, title, year, poster));
                searchResults.appendChild(div);
            });
        }
        searchResults.classList.remove('hidden');
    }

    function selectTMDBItem(item, title, year, poster) {
        searchResults.classList.add('hidden');
        searchInput.value = '';

        document.getElementById('manual-title').textContent = title;
        document.getElementById('manual-year').textContent = year;
        document.getElementById('manual-poster').src = poster;
        document.getElementById('manual-tmdb-id').value = item.id;
        document.getElementById('manual-media-type').value = item.media_type === 'tv' ? 'episode' : 'movie';

        selectedItem.classList.remove('hidden');

        if (item.media_type === 'tv') {
            episodeFields.classList.remove('hidden');
        } else {
            episodeFields.classList.add('hidden');
        }

        checkManualForm();
    }

    const manualDateEl = document.getElementById('manual-date');
    if (manualDateEl) manualDateEl.addEventListener('change', checkManualForm);

    function checkManualForm() {
        const tmdbId = document.getElementById('manual-tmdb-id').value;
        const date = document.getElementById('manual-date').value;
        if (tmdbId && date) {
            saveManualBtn.classList.remove('btn-disabled');
        } else {
            saveManualBtn.classList.add('btn-disabled');
        }
    }

    function resetManualForm() {
        searchInput.value = '';
        searchResults.classList.add('hidden');
        selectedItem.classList.add('hidden');
        episodeFields.classList.add('hidden');
        document.getElementById('manual-tmdb-id').value = '';
        document.getElementById('manual-date').value = '';
        saveManualBtn.classList.add('btn-disabled');
        saveManualBtn.disabled = false;
    }

    if (saveManualBtn) {
        saveManualBtn.addEventListener('click', async () => {
            const tmdbIdCheck = document.getElementById('manual-tmdb-id').value;
            const dateCheck = document.getElementById('manual-date').value;
            if (!tmdbIdCheck || !dateCheck) {
                showToast(state.currentLangData.manual_missing_fields || 'Please select a title and a date before saving.', 'info');
                return;
            }

            manualModal.classList.add('hidden');
            showProcessingOverlay(state.currentLangData.overlay_processing || 'Processing request', state.currentLangData.overlay_wait || 'Please wait...');

            const payload = {
                tmdb_id: document.getElementById('manual-tmdb-id').value,
                media_type: document.getElementById('manual-media-type').value,
                title: document.getElementById('manual-title').textContent,
                watched_at: new Date(document.getElementById('manual-date').value).toISOString(),
                sync_remote: document.getElementById('manual-sync-plex').checked,
            };

            if (payload.media_type === 'episode') {
                payload.season = parseInt(document.getElementById('manual-season').value) || 1;
                payload.episode = parseInt(document.getElementById('manual-episode').value) || 1;
            }

            const sendManualPayload = async (reqPayload) => {
                try {
                    const res = await apiFetch('/api/manual_add', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(reqPayload),
                    });

                    if (res.ok) {
                        const data = await res.json();
                        if (data.status === 'confirm_rewatch') {
                            hideOverlay(0);
                            let rewMsg = state.currentLangData.manual_rewatch_confirm || 'You have watched this before (last time: {date}). Do you want to log a NEW watch (re-watch)?';
                            rewMsg = rewMsg.replace('{date}', new Date(data.last_watched).toLocaleDateString(state.activeLang));
                            const confirmed = await window.customConfirm(rewMsg);
                            if (confirmed) {
                                reqPayload.force_rewatch = true;
                                showProcessingOverlay(state.currentLangData.overlay_processing || 'Processing request', state.currentLangData.overlay_wait || 'Please wait...');
                                await sendManualPayload(reqPayload);
                            } else {
                                manualModal.classList.remove('hidden');
                            }
                        } else if (data.status === 'duplicate') {
                            updateOverlayResult('error', state.currentLangData.manual_duplicate || 'This title is already in your watch history.', '');
                            hideOverlay(3000);
                            setTimeout(() => manualModal.classList.remove('hidden'), 3000);
                        } else if (data.status === 'success') {
                            reloadHistory();
                            updateOverlayResult('success', state.currentLangData.manual_saved || 'Entry saved successfully.', '');
                            hideOverlay(2000);
                        } else {
                            updateOverlayResult('error', state.currentLangData.manual_save_error || 'Error saving the manual record.', '');
                            hideOverlay(3000);
                            setTimeout(() => manualModal.classList.remove('hidden'), 3000);
                        }
                    } else {
                        updateOverlayResult('error', state.currentLangData.manual_save_error || 'Error saving the manual record.', '');
                        hideOverlay(3000);
                        setTimeout(() => manualModal.classList.remove('hidden'), 3000);
                    }
                } catch (err) {
                    console.error(err);
                    updateOverlayResult('error', state.currentLangData.network_error || 'Network error. Please try again.', '');
                    hideOverlay(3000);
                    setTimeout(() => manualModal.classList.remove('hidden'), 3000);
                }
            };

            await sendManualPayload(payload);
            checkManualForm();
        });
    }
}

export function initModals(openLogViewer) {
    initEditModal();
    initRefreshModal();
    initFixMatchModal();
    initManualAddAndFab(openLogViewer);
}

