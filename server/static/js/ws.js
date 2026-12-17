// WebSocket client for live sync, rescan & bulk progress updates

import { state, updateOverlayResult } from './state.js';
import { reloadHistory, loadMoreHistory } from './history.js';

let ws = null;
let wsPingInterval = null;

export function connectWebSocket() {
    const loginOverlay = document.getElementById('login-overlay');
    if (loginOverlay && !loginOverlay.classList.contains('hidden')) {
        return;
    }
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        return;
    }
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(`${protocol}//${window.location.host}/ws/updates`);
    window._syncpk_ws = ws;

    ws.onopen = function () {
        if (wsPingInterval) clearInterval(wsPingInterval);
        wsPingInterval = setInterval(() => {
            if (ws && ws.readyState === WebSocket.OPEN) {
                try { ws.send("ping"); } catch (e) { }
            }
        }, 30000);
    };

    ws.onmessage = function (event) {
        try {
            const data = JSON.parse(event.data);
            if (data.type === 'bulk_update_start') {
                let title = state.currentLangData.bulk_progress_default || 'Updating...';
                if (data.scope === 'season') {
                    let tmpl = state.currentLangData.bulk_progress_season || 'Updating Season {season}...';
                    title = tmpl.replace('{season}', data.season);
                } else if (data.scope === 'show') {
                    title = state.currentLangData.bulk_progress_show || 'Updating Show...';
                } else if (data.scope === 'onwards' || data.scope === 'backwards') {
                    title = state.currentLangData.bulk_progress_episodes || 'Updating episodes...';
                }

                document.getElementById('bulk-progress-show-title').textContent = data.show_title || "";
                document.getElementById('bulk-progress-title').textContent = title;
                document.getElementById('bulk-progress-total').textContent = data.total;
                document.getElementById('bulk-progress-current').textContent = "0";
                document.getElementById('bulk-progress-item-name').textContent = "";
                document.getElementById('bulk-progress-show-title').style.display = data.show_title ? 'block' : 'none';

                document.getElementById('bulk-progress-bar').classList.remove('indeterminate');
                document.getElementById('bulk-progress-bar').style.width = "0%";
                return;
            }
            if (data.type === 'bulk_update_progress') {
                document.getElementById('bulk-progress-current').textContent = data.current;
                let percent = (data.total > 0) ? (data.current / data.total) * 100 : 0;
                document.getElementById('bulk-progress-bar').style.width = `${percent}%`;

                let itemName = data.item_title || "";
                if (data.season && data.episode) {
                    itemName = `S${String(data.season).padStart(2, '0')}-E${String(data.episode).padStart(2, '0')}: ${itemName}`;
                }
                document.getElementById('bulk-progress-item-name').textContent = itemName;
                return;
            }
            if (data.type === 'bulk_update_wait') {
                const warningEl = document.getElementById('bulk-progress-warning');
                const warningText = document.getElementById('bulk-progress-warning-text');
                const updateWarn = (s) => warningText.textContent = (state.currentLangData.bulk_progress_rate_limit || '⚠️ Waiting {seconds} seconds (Plex Rate Limit)').replace('{seconds}', s);
                updateWarn(data.seconds);
                warningEl.classList.remove('hidden');
                if (window.bulkWaitInterval) clearInterval(window.bulkWaitInterval);
                let timeLeft = data.seconds;
                window.bulkWaitInterval = setInterval(() => {
                    timeLeft--;
                    if (timeLeft <= 0) {
                        clearInterval(window.bulkWaitInterval);
                        warningEl.classList.add('hidden');
                    } else updateWarn(timeLeft);
                }, 1000);
                return;
            }
            if (data.type === 'bulk_update_resume') {
                if (window.bulkWaitInterval) clearInterval(window.bulkWaitInterval);
                document.getElementById('bulk-progress-warning').classList.add('hidden');
                return;
            }
            if (data.type === 'reload_history') {
                document.getElementById('bulk-progress-modal').classList.add('hidden');
                reloadHistory();
                return;
            }
            if (data.type === 'step3_init') {
                window.rescrapeTotal = data.total;
                window.rescrapeCurrent = 0;
                document.getElementById('bulk-progress-modal').classList.remove('hidden');
                document.getElementById('bulk-progress-show-title').textContent = state.currentLangData.config_tab_scraping || 'Scraping';
                document.getElementById('bulk-progress-show-title').style.display = 'block';
                document.getElementById('bulk-progress-title').textContent = state.currentLangData.bulk_progress_scraping || 'Downloading images...';
                document.getElementById('bulk-progress-item-name').textContent = "";
                document.getElementById('bulk-progress-total').textContent = data.total || "0";
                document.getElementById('bulk-progress-current').textContent = "0";
                document.getElementById('bulk-progress-bar').classList.remove('indeterminate');
                document.getElementById('bulk-progress-bar').style.width = "0%";
                return;
            }
            if (data.type === 'import_done') {
                document.getElementById('bulk-progress-modal').classList.add('hidden');
                updateOverlayResult('success', state.currentLangData.rescan_done || 'Rescan completed!', state.currentLangData.rescan_reload_hint || 'Click anywhere to reload.');
                const overlay = document.getElementById('loading-overlay');
                overlay.onclick = function () { window.location.reload(true); };
                overlay.classList.remove('hidden');
                return;
            }
            if (data.type === 'batch_update' && data.items) {
                if (window.rescrapeTotal) {
                    window.rescrapeCurrent = (window.rescrapeCurrent || 0) + (data.items ? data.items.length : 0);
                    document.getElementById('bulk-progress-current').textContent = window.rescrapeCurrent;
                    let pct = window.rescrapeTotal > 0 ? (window.rescrapeCurrent / window.rescrapeTotal) * 100 : 0;
                    document.getElementById('bulk-progress-bar').style.width = `${pct}%`;
                    if (data.items && data.items.length > 0) {
                        let last = data.items[data.items.length - 1];
                        let displayText = last.title || "";
                        if (last.show_title && last.season && last.episode) {
                            displayText = `S${String(last.season).padStart(2, '0')}-E${String(last.episode).padStart(2, '0')}: ${last.show_title}`;
                        }
                        document.getElementById('bulk-progress-item-name').textContent = displayText;
                    }
                }
                let hasNewItems = false;
                data.items.forEach(item => {
                    const card = document.getElementById(`card-${item.id}`);
                    if (!card) { hasNewItems = true; }
                    if (card) {
                        const img = card.querySelector('.c-poster');
                        if (img && item.poster_path) {
                            let pUrl = (item.poster_path.startsWith('http') || item.poster_path.startsWith('/')) ? item.poster_path : `/cache/posters/${item.poster_path}`;
                            img.style.backgroundImage = `url('${pUrl}?t=${new Date().getTime()}')`;
                        }

                        const fanart = card.querySelector('.c-fanart-content');
                        if (fanart && item.fanart_path) {
                            let fUrl = (item.fanart_path.startsWith('http') || item.fanart_path.startsWith('/')) ? item.fanart_path : `/cache/fanarts/${item.fanart_path}`;
                            fanart.style.backgroundImage = `url('${fUrl}?t=${new Date().getTime()}')`;
                        }

                        const title = card.querySelector('.card-title');
                        if (title && item.title) {
                            title.textContent = item.title;
                        }
                        card.dataset.title = item.title;
                        card.dataset.showTitle = item.show_title;
                        card.dataset.posterPath = item.poster_path;
                        card.dataset.fanartPath = item.fanart_path;
                    }
                });

                if (hasNewItems) {
                    state.hasMore = true;
                    if (window.innerHeight + window.scrollY >= document.body.offsetHeight - 200) {
                        loadMoreHistory();
                    }
                }
            }
        } catch (e) {
            console.error("Error processing websocket message", e);
        }
    };

    ws.onclose = function () {
        if (wsPingInterval) { clearInterval(wsPingInterval); wsPingInterval = null; }
        const loginOverlay = document.getElementById('login-overlay');
        if (loginOverlay && !loginOverlay.classList.contains('hidden')) {
            return;
        }
        setTimeout(connectWebSocket, 3000);
    };
}

