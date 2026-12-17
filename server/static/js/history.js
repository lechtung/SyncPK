// History feed, filters, stats, timeline navigator & item actions

import {
    state,
    apiFetch,
    escapeHTML,
    logout,
    showProcessingOverlay,
    updateOverlayResult,
    hideOverlay,
} from './state.js';
import { openMediaDetailModal } from './media_detail.js';

export function populateYearFilter(years = []) {
    const menu = document.getElementById('dd-year-menu');
    if (!menu) return;

    let allText = state.currentLangData['filter_year_all'] || 'All';
    const isAllSelected = !state.currentFilters.year || state.currentFilters.year === 'all';
    menu.innerHTML = `<div class="c-dropdown-item${isAllSelected ? ' selected' : ''}" data-value="all" data-i18n="filter_year_all">${allText}</div>`;

    if (!years || years.length === 0) {
        const currentYear = new Date().getFullYear();
        years = [currentYear.toString()];
    }

    years.forEach(y => {
        let item = document.createElement('div');
        item.className = 'c-dropdown-item';
        if (String(y) === String(state.currentFilters.year)) item.classList.add('selected');
        item.dataset.value = y;
        item.textContent = y;
        menu.appendChild(item);
    });

    let dd = document.getElementById('dd-year');
    if (dd) {
        dd.querySelectorAll('.c-dropdown-item').forEach(item => {
            item.addEventListener('click', (e) => {
                e.stopPropagation();
                let value = item.dataset.value;
                dd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                item.classList.add('selected');
                let valEl = dd.querySelector('.c-dropdown-value');
                if (valEl) valEl.textContent = item.textContent;
                dd.classList.remove('open');
                state.currentFilters.year = value;
                reloadHistory();
            });
        });
    }
}

export function populateMonthFilter() {
    const menu = document.getElementById('dd-month-menu');
    const dd = menu?.closest('.c-dropdown');
    if (!menu || !dd) return;

    const locale = navigator.language || navigator.languages?.[0] || 'es';
    console.log('[SyncPK] Locale detected for months:', locale);

    for (let i = 0; i < 12; i++) {
        let monthName = new Date(2000, i, 1).toLocaleDateString(state.activeLang, { month: 'long' });
        monthName = monthName.charAt(0).toUpperCase() + monthName.slice(1);

        let item = document.createElement('div');
        item.className = 'c-dropdown-item';
        item.dataset.value = i + 1;
        item.textContent = monthName;
        menu.appendChild(item);
    }

    dd.querySelectorAll('.c-dropdown-item').forEach(item => {
        item.addEventListener('click', (e) => {
            e.stopPropagation();
            dd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
            item.classList.add('selected');
            let valEl = dd.querySelector('.c-dropdown-value');
            if (valEl) valEl.textContent = item.textContent;
            dd.classList.remove('open');
            state.currentFilters.month = item.dataset.value;
            reloadHistory();
        });
    });
}

export async function reloadHistory() {
    state.offset = 0;
    state.hasMore = true;
    state.historyData = [];
    document.getElementById('history-feed').innerHTML = '';
    state.statsCache.moviesHours = 0;
    state.statsCache.episodesHours = 0;
    await loadStats();
    await loadMoreHistory();
}

export async function loadMoreHistory() {
    if (state.isLoading || !state.hasMore) return;
    state.isLoading = true;
    document.getElementById('loading-spinner').classList.remove('hidden');

    try {
        let url = `/api/history?limit=${state.limit}&offset=${state.offset}&type=${state.currentFilters.type}&year=${state.currentFilters.year}&month=${state.currentFilters.month}&search=${encodeURIComponent(state.currentFilters.search)}&_cb=${Date.now()}`;
        let res = await apiFetch(url);
        if (res.status === 401) { logout(); return; }
        if (!res.ok) throw new Error("API returned status " + res.status);

        let data = await res.json();
        let newItems = data.items || [];

        if (newItems.length < state.limit) {
            if (!state.isSyncing) {
                state.hasMore = false;
            } else {
                state.hasMore = false;
                setTimeout(() => { state.hasMore = true; }, 2000);
            }
        }

        state.historyData = state.historyData.concat(newItems);
        state.offset += newItems.length;

        if (state.historyData.length === 0) {
            let emptyMsg = state.currentLangData.empty_state_msg || 'Run to the TV and put on a good movie!';
            document.getElementById('history-feed').innerHTML = `<div style="text-align:center; padding:50px; color:#fff; font-size:2rem; font-weight:bold;">${emptyMsg}</div>`;
        } else {
            await renderHistory(newItems);
            generateTimeline();

            if (state.isSyncing) {
                let menu = document.getElementById('dd-year-menu');
                let dd = document.getElementById('dd-year');
                if (menu && dd) {
                    let existingYears = Array.from(menu.querySelectorAll('.c-dropdown-item')).map(el => el.dataset.value);
                    newItems.forEach(item => {
                        if (item.watched_at) {
                            let y = new Date(item.watched_at).getFullYear().toString();
                            if (!existingYears.includes(y)) {
                                existingYears.push(y);
                                let div = document.createElement('div');
                                div.className = 'c-dropdown-item';
                                div.dataset.value = y;
                                div.textContent = y;
                                div.addEventListener('click', (e) => {
                                    e.stopPropagation();
                                    dd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                                    div.classList.add('selected');
                                    let valEl = dd.querySelector('.c-dropdown-value');
                                    if (valEl) valEl.textContent = div.textContent;
                                    dd.classList.remove('open');
                                    state.currentFilters.year = y;
                                    reloadHistory();
                                });
                                menu.appendChild(div);
                            }
                        }
                    });
                }
            }
        }
    } catch (e) {
        console.error(e);
        if (state.historyData.length === 0) {
            let errMsg = state.currentLangData.error_state_msg || 'Error connecting to the database or scan in progress...';
            document.getElementById('history-feed').innerHTML = `<div style="text-align:center; padding:50px; color:#f55; font-size:1.2rem;">${errMsg}</div>`;
        }
    } finally {
        state.isLoading = false;
        const spinner = document.getElementById('loading-spinner');
        if (spinner) spinner.classList.add('hidden');
    }
}

export async function loadStats() {
    try {
        let url = `/api/stats?type=${state.currentFilters.type}&year=${state.currentFilters.year}&month=${state.currentFilters.month}&search=${encodeURIComponent(state.currentFilters.search)}`;
        let res = await apiFetch(url);
        if (res.ok) {
            let data = await res.json();
            document.getElementById('stat-movies').textContent = data.movies_count;
            document.getElementById('stat-episodes').textContent = data.episodes_count;
            if (data.available_years) {
                populateYearFilter(data.available_years);
            }

            let estMoviesHours = Math.round(data.movies_hours || 0);
            let estEpisodesHours = Math.round(data.episodes_hours || 0);

            document.getElementById('stat-movies-hours').textContent = estMoviesHours + 'h';
            document.getElementById('stat-episodes-hours').textContent = estEpisodesHours + 'h';
            document.getElementById('stat-total-hours').textContent = (estMoviesHours + estEpisodesHours) + 'h';
        }
    } catch (e) { console.error(e); }
}

export function updateGroupDuration(groupDiv) {
    if (!groupDiv) return;
    let titleEl = groupDiv.querySelector('.history-group-title');
    if (!titleEl) return;
    let pill = titleEl.querySelector('.history-group-duration');

    if (window.UI_SHOW_DAILY_DURATION === false) {
        if (pill) pill.remove();
        return;
    }

    const cards = groupDiv.querySelectorAll('.cards-grid .media-card');
    let totalMinutes = 0;
    cards.forEach(c => {
        let d = parseInt(c.dataset.duration, 10);
        if (!isNaN(d) && d > 0) totalMinutes += d;
    });

    if (totalMinutes <= 0) {
        if (pill) pill.remove();
        return;
    }

    let h = Math.floor(totalMinutes / 60);
    let m = totalMinutes % 60;
    let formatted = (h > 0 ? `${h}h ` : "") + `${m}m`;

    if (!pill) {
        pill = document.createElement('span');
        pill.className = 'history-group-duration';
        titleEl.appendChild(pill);
    }
    pill.textContent = formatted;
}

export async function renderHistory(items) {
    const feed = document.getElementById('history-feed');

    let grouped = {};
    items.forEach(item => {
        let dateObj = new Date(item.watched_at);
        let dayString = dateObj.toLocaleDateString(state.activeLang, { day: 'numeric', month: 'long', year: 'numeric' });
        if (!grouped[dayString]) grouped[dayString] = [];
        grouped[dayString].push(item);
    });

    for (const [dayString, dayItems] of Object.entries(grouped)) {
        let groupId = 'group-' + dayString.replace(/\s+/g, '-');
        let groupDiv = document.getElementById(groupId);
        let cardsGrid = null;

        if (!groupDiv) {
            groupDiv = document.createElement('div');
            groupDiv.className = 'history-group';
            groupDiv.id = groupId;
            if (dayItems.length > 0) {
                groupDiv.dataset.date = new Date(dayItems[0].watched_at).toDateString();
            }
            groupDiv.innerHTML = `<div class="history-group-title"><span class="history-group-date">${dayString}</span></div><div class="cards-grid"></div>`;
            feed.appendChild(groupDiv);
        }
        cardsGrid = groupDiv.querySelector('.cards-grid');

        for (const item of dayItems) {
            if (document.getElementById(`card-${item.id}`)) continue;

            let card = document.createElement('div');
            card.className = 'media-card c-card';
            card.id = `card-${item.id}`;
            card.dataset.duration = item.duration || 0;
            card.style.cursor = 'pointer';

            card.onclick = (e) => {
                if (e.target.closest('.kebab-menu-btn') || e.target.closest('.kebab-dropdown')) return;
                openMediaDetailModal(item);
            };

            let pUrl = item.poster_path ? (item.poster_path.startsWith('http') || item.poster_path.startsWith('/') ? item.poster_path : `/cache/posters/${item.poster_path}`) : null;
            let fUrl = item.fanart_path ? (item.fanart_path.startsWith('http') || item.fanart_path.startsWith('/') ? item.fanart_path : `/cache/fanarts/${item.fanart_path}`) : null;
            let posterStyle = pUrl ? `background-image: url('${pUrl}')` : 'background-color: #333';
            let bgStyle = fUrl ? `background-image: url('${fUrl}')` : 'background-color: #111';

            let timeStr = new Date(item.watched_at).toLocaleTimeString(navigator.language, { hour: '2-digit', minute: '2-digit' });
            let timeHtml = "";
            if (window.UI_SHOW_WATCH_TIME !== false) {
                timeHtml = `<div class="card-time">${timeStr}</div>`;
            }

            let title = item.media_type === 'movie' ? item.title : item.show_title;
            let subtitle = "";
            if (item.media_type !== 'movie') {
                subtitle = `T${item.season} · E${item.episode}`;
                if (window.UI_SHOW_TITLE !== false) {
                    subtitle += ` - ${item.title}`;
                }
            }

            let durationHtml = "";
            if (window.UI_SHOW_DURATION !== false && item.duration) {
                let h = Math.floor(item.duration / 60);
                let m = item.duration % 60;
                let dStr = (h > 0 ? `${h}h ` : "") + `${m}m`;
                durationHtml = `<div class="card-duration">${dStr}</div>`;
            }

            card.innerHTML = `
                <div class="c-poster" style="${posterStyle}"></div>
                <div class="c-fanart-content" style="${bgStyle}">
                    <div class="c-fanart-mask"></div>
                    <div class="c-fanart-overlay"></div>
                    <div class="card-content">
                        <div class="card-title">${escapeHTML(title)}</div>
                        <div class="card-subtitle">${escapeHTML(subtitle)}</div>
                    </div>
                    ${timeHtml}
                    ${durationHtml}
                    <button class="kebab-menu-btn">⋮</button>
                    <div class="kebab-dropdown glass-panel" id="dropdown-${item.id}">
                        <div class="dropdown-item btn-refresh" data-i18n="action_refresh_metadata">${state.currentLangData.action_refresh_metadata || 'Refresh metadata...'}</div>
                        <div class="dropdown-item btn-fix-match" data-i18n="action_fix_match">${state.currentLangData.action_fix_match || 'Fix match...'}</div>
                        <div class="dropdown-item btn-edit" data-i18n="action_edit">${state.currentLangData.action_edit || 'Edit'}</div>
                        <div class="dropdown-item danger btn-del" data-i18n="action_delete">${state.currentLangData.action_delete || 'Delete'}</div>
                    </div>
                </div>
            `;

            card.querySelector('.kebab-menu-btn').addEventListener('click', (e) => toggleDropdown(item.id, e));
            card.querySelector('.btn-refresh').addEventListener('click', (e) => {
                e.stopPropagation();
                toggleDropdown(item.id, e);
                if (window.openRefreshModal) window.openRefreshModal(item);
            });
            card.querySelector('.btn-fix-match').addEventListener('click', (e) => {
                e.stopPropagation();
                toggleDropdown(item.id, e);
                if (window.openFixMatchModal) window.openFixMatchModal(item);
            });
            card.querySelector('.btn-edit').addEventListener('click', () => {
                closeAllKebabDropdowns();
                if (window.openEditModal) window.openEditModal(item.id, item.watched_at, item.media_type);
            });
            card.querySelector('.btn-del').addEventListener('click', () => {
                closeAllKebabDropdowns();
                deleteItem(item.id, item.media_type);
            });

            cardsGrid.appendChild(card);
        }
        updateGroupDuration(groupDiv);
    }
}

// --- CARD ACTIONS ---
export function closeAllKebabDropdowns() {
    document.querySelectorAll('.kebab-dropdown').forEach(d => d.classList.remove('show'));
    document.querySelectorAll('.c-card.dropdown-open').forEach(c => c.classList.remove('dropdown-open'));
    document.querySelectorAll('.history-group.has-open-dropdown').forEach(g => g.classList.remove('has-open-dropdown'));
}

export function toggleDropdown(id, e) {
    e.stopPropagation();
    const targetDd = document.getElementById(`dropdown-${id}`);
    const isShowing = targetDd ? targetDd.classList.contains('show') : false;

    closeAllKebabDropdowns();

    if (!isShowing && targetDd) {
        targetDd.classList.add('show');
        const card = targetDd.closest('.c-card');
        if (card) {
            card.classList.add('dropdown-open');
            const group = card.closest('.history-group');
            if (group) group.classList.add('has-open-dropdown');
        }
    }
}

export function deleteItem(id, mediaType) {
    let modal = document.getElementById('confirm-modal');
    modal.classList.remove('hidden');

    let scopeSelect = document.getElementById('deleteScope-dd');
    let scopeValEl = document.getElementById('deleteScope-val');
    let scopeTitle = document.getElementById('deleteScope-title');

    if (scopeSelect) {
        scopeSelect.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
        let defaultItem = scopeSelect.querySelector('.c-dropdown-item[data-value="episode"]');
        if (defaultItem) defaultItem.classList.add('selected');
        scopeSelect.dataset.currentValue = 'episode';

        if (mediaType === 'episode') {
            scopeSelect.classList.remove('hidden');
            if (scopeTitle) scopeTitle.classList.remove('hidden');
            if (state.currentLangData.edit_scope_episode) scopeValEl.textContent = state.currentLangData.edit_scope_episode;
        } else {
            scopeSelect.classList.add('hidden');
            if (scopeTitle) scopeTitle.classList.add('hidden');
        }
    }

    let yesBtn = document.getElementById('confirm-yes-btn');
    let noBtn = document.getElementById('confirm-no-btn');

    let newYes = yesBtn.cloneNode(true);
    let newNo = noBtn.cloneNode(true);
    yesBtn.parentNode.replaceChild(newYes, yesBtn);
    noBtn.parentNode.replaceChild(newNo, noBtn);

    newNo.addEventListener('click', () => modal.classList.add('hidden'));
    newYes.addEventListener('click', async () => {
        modal.classList.add('hidden');
        try {
            let syncRemote = document.getElementById('deleteSyncRemote') ? document.getElementById('deleteSyncRemote').checked : false;
            let scopeVal = scopeSelect ? (scopeSelect.dataset.currentValue || 'episode') : 'episode';

            showProcessingOverlay(
                state.currentLangData.overlay_processing || 'Processing request',
                state.currentLangData.overlay_wait || 'Please wait...'
            );

            let res = await apiFetch(`/api/history/${id}?sync_remote=${syncRemote}&scope=${scopeVal}`, { method: 'DELETE' });
            let data = await res.json().catch(() => ({}));
            if (res.ok && (data.success === undefined || data.success === true)) {
                if (scopeVal !== 'episode') {
                    reloadHistory();
                } else {
                    let card = document.getElementById(`card-${id}`);
                    if (card) {
                        let group = card.closest('.history-group');
                        card.remove();
                        if (group) {
                            let grid = group.querySelector('.cards-grid');
                            if (grid && grid.children.length === 0) {
                                group.remove();
                                generateTimeline();
                            } else {
                                updateGroupDuration(group);
                            }
                        }
                    }
                }
                loadStats();
                updateOverlayResult('success', state.currentLangData.delete_success || 'Entry deleted successfully.', '');
                hideOverlay(2000);
            } else {
                let errMsg = data.error || data.detail || state.currentLangData.manual_save_error || 'Error deleting.';
                updateOverlayResult('error', state.currentLangData.overlay_error || 'Error', errMsg);
                hideOverlay(3000);
            }
        } catch (e) {
            console.error(e);
            updateOverlayResult('error', state.currentLangData.network_error || 'Network error.', '');
            hideOverlay(3000);
        }
    });
}

// --- TIMELINE NAVIGATOR ---
export function getWeekStart(date) {
    let d = new Date(date);
    let day = d.getDay();
    let diff = (day === 0) ? -6 : 1 - day; // Monday = start
    d.setDate(d.getDate() + diff);
    d.setHours(0, 0, 0, 0);
    return d;
}

export function generateTimeline(anchorDate) {
    const selector = document.getElementById('day-selector');
    if (!selector) return;
    selector.innerHTML = '';

    let anchor = anchorDate || new Date();
    let weekStart = getWeekStart(anchor);
    state.currentWeekStart = weekStart;

    let today = new Date();
    today.setHours(0, 0, 0, 0);

    let datesWithData = new Set();
    state.historyData.forEach(item => {
        let d = new Date(item.watched_at);
        datesWithData.add(d.toDateString());
    });

    for (let i = 0; i < 7; i++) {
        let d = new Date(weekStart);
        d.setDate(weekStart.getDate() + i);

        let isToday = d.toDateString() === today.toDateString();

        let weekdayStr = d.toLocaleDateString(state.activeLang, { weekday: 'short' }).toUpperCase();
        let monthStr = d.toLocaleDateString(state.activeLang, { month: 'short' }).toUpperCase();
        let dateNum = d.getDate();

        let btn = document.createElement('button');
        btn.className = 'day-btn';
        if (isToday) btn.classList.add('active');
        if (datesWithData.has(d.toDateString())) btn.classList.add('has-data');
        btn.dataset.date = d.toDateString();

        btn.innerHTML = `<span class="d-weekday">${weekdayStr}</span><span class="d-month">${monthStr}</span><span class="d-num">${dateNum}</span><div class="d-dot"></div>`;

        btn.addEventListener('click', () => {
            document.querySelectorAll('.day-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');

            let dayString = d.toLocaleDateString(state.activeLang, { day: 'numeric', month: 'long', year: 'numeric' });
            let groupId = 'group-' + dayString.replace(/\s+/g, '-');
            let group = document.getElementById(groupId);
            if (group) {
                group.scrollIntoView({ behavior: 'smooth', block: 'start' });
            }
        });

        selector.appendChild(btn);
    }
}

export function initTimelineScrollSync() {
    window.addEventListener('scroll', () => {
        let groups = document.querySelectorAll('.history-group');
        let visibleGroup = null;
        groups.forEach(g => {
            let rect = g.getBoundingClientRect();
            if (rect.top <= 150 && rect.bottom > 0) visibleGroup = g;
        });

        if (visibleGroup) {
            let titleEl = visibleGroup.querySelector('.history-group-title');
            if (titleEl) {
                let rawDate = visibleGroup.dataset.date;
                if (rawDate) {
                    let d = new Date(rawDate);
                    let weekStart = getWeekStart(d);
                    if (!state.currentWeekStart || weekStart.toDateString() !== state.currentWeekStart.toDateString()) {
                        generateTimeline(d);
                    }
                    document.querySelectorAll('.day-btn').forEach(b => {
                        b.classList.toggle('active', b.dataset.date === d.toDateString());
                    });
                }
            }
        }
    });
}

