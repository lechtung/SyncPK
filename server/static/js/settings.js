// UI config, translations, logs, updates, settings modal & color pickers

import {
    state,
    apiFetch,
    showToast,
    showProcessingOverlay,
    updateOverlayResult,
    hideOverlay,
    setTooltip,
    escapeHTML,
} from './state.js';
import { reloadHistory } from './history.js';

export async function loadUIConfig() {
    try {
        let res = await fetch('/api/ui_config');
        if (res.ok) {
            let data = await res.json();
            if (data.fanart_mask_opacity) {
                document.documentElement.style.setProperty('--fanart-mask-opacity', data.fanart_mask_opacity);
            }
            if (data.dashboard_language) {
                window.DASHBOARD_LANG = data.dashboard_language;
            }
            if (data.ui_poster_w) document.documentElement.style.setProperty('--poster-w', data.ui_poster_w + 'px');
            if (data.ui_poster_h) document.documentElement.style.setProperty('--poster-h', data.ui_poster_h + 'px');
            if (data.ui_fanart_w) document.documentElement.style.setProperty('--fanart-w', data.ui_fanart_w + 'px');
            if (data.ui_fanart_h) document.documentElement.style.setProperty('--fanart-h', data.ui_fanart_h + 'px');
            if (data.ui_grid_gap) document.documentElement.style.setProperty('--grid-gap', data.ui_grid_gap + 'px');
            if (data.ui_card_radius) document.documentElement.style.setProperty('--card-radius', data.ui_card_radius + 'px');
            if (data.ui_bg_color) document.documentElement.style.setProperty('--bg-color', data.ui_bg_color);
            if (data.ui_glass_bg) document.documentElement.style.setProperty('--glass-bg', data.ui_glass_bg);
            if (data.ui_glass_border) document.documentElement.style.setProperty('--glass-border', data.ui_glass_border);
            if (data.ui_edit_bg) document.documentElement.style.setProperty('--edit-bg', data.ui_edit_bg);
            if (data.ui_combo_bg) document.documentElement.style.setProperty('--combo-bg', data.ui_combo_bg);
            if (data.ui_panel_bg) document.documentElement.style.setProperty('--panel-bg', data.ui_panel_bg);
            if (data.ui_accent_primary) document.documentElement.style.setProperty('--accent', data.ui_accent_primary);
            if (data.ui_accent_hover) document.documentElement.style.setProperty('--accent-hover', data.ui_accent_hover);
            if (data.ui_accent_dark) document.documentElement.style.setProperty('--accent-dark', data.ui_accent_dark);
            if (data.ui_danger) document.documentElement.style.setProperty('--danger', data.ui_danger);
            if (data.ui_text_primary) document.documentElement.style.setProperty('--text-primary', data.ui_text_primary);
            if (data.ui_text_secondary) document.documentElement.style.setProperty('--text-secondary', data.ui_text_secondary);
            if (data.ui_glass_blur) document.documentElement.style.setProperty('--glass-blur', `blur(${data.ui_glass_blur}px)`);
            if (data.ui_font) {
                const fontMap = { 'inter': "'Inter', sans-serif", 'roboto': "'Roboto', sans-serif", 'outfit': "'Outfit', sans-serif" };
                const chosen = fontMap[data.ui_font] || "'Inter', sans-serif";
                document.documentElement.style.setProperty('--font-family', chosen);
                document.body.style.fontFamily = chosen;
            }
            if (data.ui_show_duration !== undefined) window.UI_SHOW_DURATION = data.ui_show_duration;
            if (data.ui_show_daily_duration !== undefined) window.UI_SHOW_DAILY_DURATION = data.ui_show_daily_duration;
            if (data.ui_show_watch_time !== undefined) window.UI_SHOW_WATCH_TIME = data.ui_show_watch_time;
            if (data.ui_show_title !== undefined) window.UI_SHOW_TITLE = data.ui_show_title;
            if (data.app_version) {
                const verEl = document.getElementById('about-version');
                if (verEl) verEl.textContent = 'v' + data.app_version;
            }
        }
    } catch (e) {
        console.warn("Could not load UI config", e);
    }
}

export async function loadTranslations() {
    let lang = navigator.language.split('-')[0];
    if (window.DASHBOARD_LANG && window.DASHBOARD_LANG !== "auto") {
        lang = window.DASHBOARD_LANG;
    }
    state.activeLang = lang;
    try {
        let res = await fetch(`locales/${lang}.json?v=${Date.now()}`);
        if (!res.ok) throw new Error("Not found");
        state.currentLangData = await res.json();
    } catch (e) {
        let res = await fetch(`locales/en.json?v=${Date.now()}`);
        state.currentLangData = await res.json();
    }

    document.querySelectorAll('[data-i18n]').forEach(el => {
        let key = el.getAttribute('data-i18n');
        if (state.currentLangData[key]) {
            if (state.currentLangData[key].includes('<')) {
                el.innerHTML = state.currentLangData[key];
            } else {
                el.textContent = state.currentLangData[key];
            }
        }
    });
    document.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
        let key = el.getAttribute('data-i18n-placeholder');
        if (state.currentLangData[key]) el.placeholder = state.currentLangData[key];
    });
    document.querySelectorAll('[data-i18n-title]').forEach(el => {
        let key = el.getAttribute('data-i18n-title');
        if (state.currentLangData[key]) setTooltip(el, state.currentLangData[key]);
    });
}

// --- LOG VIEWER ---
export function openLogViewer() {
    document.getElementById('log-modal').classList.remove('hidden');
    if (state.logInterval) clearInterval(state.logInterval);
    fetchLogs();
    state.logInterval = setInterval(fetchLogs, 5000);
}

export function closeLogViewer() {
    document.getElementById('log-modal').classList.add('hidden');
    if (state.logInterval) {
        clearInterval(state.logInterval);
        state.logInterval = null;
    }
}

export async function fetchLogs() {
    try {
        let res = await apiFetch('/api/logs');
        if (res.ok) {
            let data = await res.json();
            let logEl = document.getElementById('log-content');
            let isAtBottom = (logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 50);
            logEl.textContent = data.logs;
            if (isAtBottom || logEl.scrollTop === 0) {
                logEl.scrollTop = logEl.scrollHeight;
            }
        }
    } catch (e) { }
}

// --- UPDATES ---
export async function checkUpdates() {
    try {
        let res = await apiFetch('/api/update/status');
        if (res.ok) {
            let data = await res.json();
            if (data.has_update) {
                let subtitle = state.currentLangData.update_subtitle || 'Version [VERSION] is available. Do you want to install it now?';
                subtitle = subtitle.replace('[VERSION]', data.version);

                if (data.is_docker) {
                    let dockerMsg = state.currentLangData.update_docker_instructions || 'To update this Docker instance, open your terminal and run: docker compose pull && docker compose up -d';
                    subtitle = `(v${data.version}) ` + dockerMsg;
                    document.getElementById('update-now-btn').style.display = 'none';
                } else {
                    document.getElementById('update-now-btn').style.display = 'inline-block';
                }

                document.getElementById('update-subtitle').textContent = subtitle;
                window.currentUpdateVersion = data.version;
                document.getElementById('update-modal').classList.remove('hidden');
            }
        }
    } catch (e) {
        console.warn("Could not check updates", e);
    }
}

export async function dismissUpdate() {
    document.getElementById('update-modal').classList.add('hidden');

    let ignoreVersion = document.getElementById('updateIgnoreVersion').checked;
    let neverNotify = document.getElementById('updateNeverNotify').checked;

    try {
        await apiFetch('/api/update/ignore', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                ignore_version: ignoreVersion ? window.currentUpdateVersion : "",
                never_notify: neverNotify,
            }),
        });
    } catch (e) {
        console.warn("Could not save ignore update preferences", e);
    }
}

export async function triggerUpdate() {
    document.getElementById('update-modal').classList.add('hidden');
    showProcessingOverlay(
        state.currentLangData.updating_title || 'Updating System',
        state.currentLangData.updating_subtitle || 'Please wait a few minutes while the system updates and restarts...'
    );

    try {
        await apiFetch('/api/update/trigger', { method: 'POST' });
        setTimeout(() => {
            window.location.reload();
        }, 8000);
    } catch (e) {
        updateOverlayResult('error', state.currentLangData.error_state_msg || 'Error', '');
        hideOverlay();
    }
}

// --- CONFIG MODAL & PLEX PIN ---
let plexPinPollingInterval = null;

export function setupConfigModal() {
    const fabConfig = document.getElementById('fab-config');
    const configModal = document.getElementById('config-modal');
    const cancelBtn = document.getElementById('config-cancel-btn');
    const saveBtn = document.getElementById('config-save-btn');
    if (!configModal || !cancelBtn || !saveBtn) return;

    const pwdInput = document.getElementById('config-password');
    const repeatContainer = document.getElementById('config-repeat-password-container');
    const repeatInput = document.getElementById('config-repeat-password');
    const pwdError = document.getElementById('config-password-error');

    const checkPasswords = () => {
        if (pwdInput.value) {
            repeatContainer.classList.remove('hidden');
            if (!repeatInput.value) {
                pwdError.classList.add('hidden');
                saveBtn.disabled = true;
            } else if (pwdInput.value !== repeatInput.value) {
                pwdError.classList.remove('hidden');
                saveBtn.disabled = true;
            } else {
                pwdError.classList.add('hidden');
                saveBtn.disabled = false;
            }
        } else {
            repeatContainer.classList.add('hidden');
            pwdError.classList.add('hidden');
            saveBtn.disabled = false;
        }
    };

    pwdInput.addEventListener('input', checkPasswords);
    repeatInput.addEventListener('input', checkPasswords);

    const mobileSettingsBtn = document.getElementById('settings-menu-btn');

    const openConfigHandler = async () => {
        document.querySelector('.fab-container').classList.remove('active');
        document.getElementById('header-right').classList.remove('open');
        configModal.classList.remove('hidden');

        try {
            let res = await apiFetch('/api/config');
            if (res.ok) {
                let data = await res.json();
                document.getElementById('config-plex-url').value = data.plex_url || '';
                document.getElementById('config-plex-token').value = data.plex_token || '';
                document.getElementById('config-tmdb-api').value = data.tmdb_api_key || '';
                if (document.getElementById('config-omdb-api')) document.getElementById('config-omdb-api').value = data.omdb_api_key || '';
                if (document.getElementById('config-mdblist-api')) document.getElementById('config-mdblist-api').value = data.mdblist_api_key || '';
                document.getElementById('config-plex-client-id').value = data.plex_client_id || '';

                if (data.api_token_raw) {
                    document.getElementById('webhooks-toggle-container').style.display = 'block';
                    const host = window.location.host;
                    document.getElementById('webhook-url-plex').value = `${window.location.protocol}//${host}/webhook/plex?token=${data.api_token_raw}`;
                    document.getElementById('webhook-url-kodi').value = `${window.location.protocol}//${host}/webhook/kodi?token=${data.api_token_raw}`;
                } else {
                    document.getElementById('webhooks-toggle-container').style.display = 'none';
                }

                document.getElementById('config-debug').checked = !!data.debug_mode;
                document.getElementById('config-auto-update').checked = !!data.auto_update;
                document.getElementById('config-notify-updates').checked = !!data.notify_updates;

                let pqDd = document.getElementById('configPosterQuality-dd');
                if (pqDd) {
                    let val = data.poster_quality || 'w185';
                    pqDd.dataset.currentValue = val;
                    pqDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                    let match = Array.from(pqDd.querySelectorAll('.c-dropdown-item')).find(i => i.dataset.value === val);
                    if (match) { match.classList.add('selected'); document.getElementById('configPosterQuality-val').innerText = match.innerText; }
                }
                let fqDd = document.getElementById('configFanartQuality-dd');
                if (fqDd) {
                    let val = data.fanart_quality || 'w300';
                    fqDd.dataset.currentValue = val;
                    fqDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                    let match = Array.from(fqDd.querySelectorAll('.c-dropdown-item')).find(i => i.dataset.value === val);
                    if (match) { match.classList.add('selected'); document.getElementById('configFanartQuality-val').innerText = match.innerText; }
                }
                let posterDd = document.getElementById('configPosterPref-dd');
                if (posterDd) {
                    let val = data.poster_pref || 'show';
                    posterDd.dataset.currentValue = val;
                    posterDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                    let item = posterDd.querySelector(`.c-dropdown-item[data-value="${val}"]`);
                    if (item) {
                        item.classList.add('selected');
                        posterDd.querySelector('.c-dropdown-value').textContent = item.textContent;
                    }
                }

                let fanartDd = document.getElementById('configFanartPref-dd');
                if (fanartDd) {
                    let val = data.fanart_pref || 'episode';
                    fanartDd.dataset.currentValue = val;
                    fanartDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                    let item = fanartDd.querySelector(`.c-dropdown-item[data-value="${val}"]`);
                    if (item) {
                        item.classList.add('selected');
                        fanartDd.querySelector('.c-dropdown-value').textContent = item.textContent;
                    }
                }

                let langValue = data.sync_language || 'es';
                let langDd = document.getElementById('configLang-dd');
                langDd.dataset.currentValue = langValue;
                langDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                let selectedItem = langDd.querySelector(`.c-dropdown-item[data-value="${langValue}"]`);
                if (selectedItem) {
                    selectedItem.classList.add('selected');
                    let valEl = langDd.querySelector('.c-dropdown-value');
                    valEl.textContent = selectedItem.textContent;
                    valEl.setAttribute('data-i18n', selectedItem.getAttribute('data-i18n'));
                }

                let dashLangValue = data.dashboard_language || 'auto';
                let dashLangDd = document.getElementById('configDashboardLang-dd');
                dashLangDd.dataset.currentValue = dashLangValue;
                dashLangDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                let dashSelectedItem = dashLangDd.querySelector(`.c-dropdown-item[data-value="${dashLangValue}"]`);
                if (dashSelectedItem) {
                    dashSelectedItem.classList.add('selected');
                    let dashValEl = dashLangDd.querySelector('.c-dropdown-value');
                    dashValEl.textContent = dashSelectedItem.textContent;
                    dashValEl.setAttribute('data-i18n', dashSelectedItem.getAttribute('data-i18n'));
                }
                configModal.dataset.originalLang = langValue;
                configModal.dataset.originalDashLang = dashLangValue;
                configModal.dataset.originalPoster = data.poster_pref || 'show';
                configModal.dataset.originalFanart = data.fanart_pref || 'episode';
                configModal.dataset.originalPosterQ = data.poster_quality || 'w185';
                configModal.dataset.originalFanartQ = data.fanart_quality || 'w300';
                configModal.dataset.originalPosterW = data.ui_poster_w || 108;
                configModal.dataset.originalFanartW = data.ui_fanart_w || 288;

                document.getElementById('config-poster-w').value = data.ui_poster_w || 108;
                document.getElementById('val-poster-w').value = data.ui_poster_w || 108;
                document.getElementById('config-poster-h').value = data.ui_poster_h || 225;
                document.getElementById('val-poster-h').value = data.ui_poster_h || 225;
                document.getElementById('config-fanart-w').value = data.ui_fanart_w || 288;
                document.getElementById('val-fanart-w').value = data.ui_fanart_w || 288;
                document.getElementById('config-fanart-h').value = data.ui_fanart_h || 168;
                document.getElementById('val-fanart-h').value = data.ui_fanart_h || 168;
                document.getElementById('config-grid-gap').value = data.ui_grid_gap !== undefined ? data.ui_grid_gap : 15;
                document.getElementById('val-gap').value = data.ui_grid_gap !== undefined ? data.ui_grid_gap : 15;
                document.getElementById('config-card-radius').value = data.ui_card_radius !== undefined ? data.ui_card_radius : 8;
                document.getElementById('val-radius').value = data.ui_card_radius !== undefined ? data.ui_card_radius : 8;

                document.getElementById('config-bg-color').value = data.ui_bg_color || '#0d1117';
                if (window.pickrBgColor) { window.pickrBgColor.setColor(data.ui_bg_color || '#0d1117'); window.pickrBgColor.applyColor(); }
                document.getElementById('config-glass-bg').value = data.ui_glass_bg || 'rgba(22,27,34,0.7)';
                if (window.pickrGlassBg) { window.pickrGlassBg.setColor(data.ui_glass_bg || 'rgba(22,27,34,0.7)'); window.pickrGlassBg.applyColor(); }
                document.getElementById('config-glass-border').value = data.ui_glass_border || 'rgba(255,255,255,0.1)';
                if (window.pickrGlassBorder) { window.pickrGlassBorder.setColor(data.ui_glass_border || 'rgba(255,255,255,0.1)'); window.pickrGlassBorder.applyColor(); }
                document.getElementById('config-edit-bg').value = data.ui_edit_bg || 'rgba(22,27,34,0.85)';
                if (window.pickrEditBg) { window.pickrEditBg.setColor(data.ui_edit_bg || 'rgba(22,27,34,0.85)'); window.pickrEditBg.applyColor(); }
                document.getElementById('config-combo-bg').value = data.ui_combo_bg || 'rgba(13,17,23,0.95)';
                if (window.pickrComboBg) { window.pickrComboBg.setColor(data.ui_combo_bg || 'rgba(13,17,23,0.95)'); window.pickrComboBg.applyColor(); }
                document.getElementById('config-panel-bg').value = data.ui_panel_bg || 'rgba(255,255,255,0.03)';
                if (window.pickrPanelBg) { window.pickrPanelBg.setColor(data.ui_panel_bg || 'rgba(255,255,255,0.03)'); window.pickrPanelBg.applyColor(); }
                document.getElementById('config-accent-primary').value = data.ui_accent_primary || '#58a6ff';
                if (window.pickrAccentPrimary) { window.pickrAccentPrimary.setColor(data.ui_accent_primary || '#58a6ff'); window.pickrAccentPrimary.applyColor(); }
                document.getElementById('config-accent-hover').value = data.ui_accent_hover || '#3182ce';
                if (window.pickrAccentHover) { window.pickrAccentHover.setColor(data.ui_accent_hover || '#3182ce'); window.pickrAccentHover.applyColor(); }
                document.getElementById('config-accent-dark').value = data.ui_accent_dark || '#2568a8';
                if (window.pickrAccentDark) { window.pickrAccentDark.setColor(data.ui_accent_dark || '#2568a8'); window.pickrAccentDark.applyColor(); }
                document.getElementById('config-danger').value = data.ui_danger || '#f85149';
                if (window.pickrDanger) { window.pickrDanger.setColor(data.ui_danger || '#f85149'); window.pickrDanger.applyColor(); }
                document.getElementById('config-text-primary').value = data.ui_text_primary || '#c9d1d9';
                if (window.pickrTextPrimary) { window.pickrTextPrimary.setColor(data.ui_text_primary || '#c9d1d9'); window.pickrTextPrimary.applyColor(); }
                document.getElementById('config-text-secondary').value = data.ui_text_secondary || '#8b949e';
                if (window.pickrTextSecondary) { window.pickrTextSecondary.setColor(data.ui_text_secondary || '#8b949e'); window.pickrTextSecondary.applyColor(); }

                document.getElementById('config-glass-blur').value = data.ui_glass_blur !== undefined ? data.ui_glass_blur : 10;
                document.getElementById('val-blur').value = data.ui_glass_blur !== undefined ? data.ui_glass_blur : 10;
                document.getElementById('config-fanart-opacity').value = data.fanart_mask_opacity !== undefined ? data.fanart_mask_opacity : 0.3;
                document.getElementById('val-mask-opacity').value = data.fanart_mask_opacity !== undefined ? data.fanart_mask_opacity : 0.3;
                document.getElementById('config-show-duration').checked = data.ui_show_duration !== false;
                document.getElementById('config-show-daily-duration').checked = data.ui_show_daily_duration !== false;
                document.getElementById('config-show-watch-time').checked = data.ui_show_watch_time !== false;
                document.getElementById('config-show-title').checked = data.ui_show_title !== false;

                let fontDd = document.getElementById('configFont-dd');
                if (fontDd) {
                    let fontVal = data.ui_font || 'inter';
                    fontDd.dataset.currentValue = fontVal;
                    fontDd.querySelectorAll('.c-dropdown-item').forEach(i => i.classList.remove('selected'));
                    let item = fontDd.querySelector(`.c-dropdown-item[data-value="${fontVal}"]`);
                    if (item) {
                        item.classList.add('selected');
                        fontDd.querySelector('.c-dropdown-value').textContent = item.textContent;
                    }
                }

                pwdInput.value = '';
                repeatInput.value = '';
                repeatContainer.classList.add('hidden');
                pwdError.classList.add('hidden');
                saveBtn.disabled = false;
            }
        } catch (e) { console.error(e); }
    };
    if (fabConfig) fabConfig.addEventListener('click', openConfigHandler);
    if (mobileSettingsBtn) mobileSettingsBtn.addEventListener('click', openConfigHandler);

    cancelBtn.addEventListener('click', () => {
        configModal.classList.add('hidden');
        if (plexPinPollingInterval) clearInterval(plexPinPollingInterval);
        document.getElementById('config-pin-status').classList.add('hidden');
    });

    const restoreBtn = document.getElementById('config-restore-btn');
    if (restoreBtn) {
        restoreBtn.addEventListener('click', async () => {
            let confirmed = await window.customConfirm(state.currentLangData.config_restore_confirm || 'Are you sure you want to restore the original configuration? Unsaved changes will be lost.');
            if (!confirmed) return;

            showProcessingOverlay(state.currentLangData.config_restoring || 'Restoring', state.currentLangData.config_restoring_sub || 'Loading backup...');
            try {
                let res = await apiFetch('/api/config/restore', { method: 'POST' });
                if (res.ok) {
                    let data = await res.json();
                    if (data.status === 'success') {
                        updateOverlayResult('success', state.currentLangData.config_restore_success || 'Restored successfully.');
                        setTimeout(() => window.location.reload(), 1500);
                    } else {
                        updateOverlayResult('error', data.message || state.currentLangData.config_restore_error || 'Error restoring');
                        hideOverlay(3000);
                    }
                } else {
                    updateOverlayResult('error', state.currentLangData.network_error || 'Network error');
                    hideOverlay(3000);
                }
            } catch (e) {
                console.error(e);
                updateOverlayResult('error', state.currentLangData.critical_error || 'Critical error');
                hideOverlay(3000);
            }
        });
    }

    document.getElementById('config-get-token-btn').addEventListener('click', async () => {
        const statusEl = document.getElementById('config-pin-status');
        statusEl.classList.remove('hidden');
        statusEl.textContent = state.currentLangData.config_pin_getting || 'Getting PIN...';

        try {
            const formData = new URLSearchParams();
            formData.append("strong", "true");
            formData.append("X-Plex-Product", "SyncPK");
            formData.append("X-Plex-Client-Identifier", "SyncPK-Server-App");

            const pinRes = await fetch("https://plex.tv/api/v2/pins", {
                method: "POST",
                headers: { "Accept": "application/json" },
                body: formData,
            });
            const pinData = await pinRes.json();
            const pinId = pinData.id;
            const pinCode = pinData.code;

            const authAppUrl = `https://app.plex.tv/auth#?clientID=SyncPK-Server-App&code=${pinCode}&context%5Bdevice%5D%5Bproduct%5D=SyncPK`;
            window.open(authAppUrl, '_blank');

            statusEl.textContent = state.currentLangData.config_pin_login || 'Please log in on the new Plex tab...';

            if (plexPinPollingInterval) clearInterval(plexPinPollingInterval);
            plexPinPollingInterval = window.plexPinInterval = setInterval(async () => {
                const checkRes = await fetch(`https://plex.tv/api/v2/pins/${pinId}?X-Plex-Client-Identifier=SyncPK-Server-App`, {
                    headers: { "Accept": "application/json" },
                });
                const checkData = await checkRes.json();
                if (checkData.authToken) {
                    clearInterval(plexPinPollingInterval);
                    document.getElementById('config-plex-token').value = checkData.authToken;
                    statusEl.textContent = state.currentLangData.config_pin_success || 'Token obtained successfully!';
                    setTimeout(() => statusEl.classList.add('hidden'), 3000);
                }
            }, 2000);
        } catch (e) {
            statusEl.textContent = state.currentLangData.config_pin_error || 'Error getting Plex PIN.';
            console.error(e);
        }
    });

    saveBtn.addEventListener('click', async () => {
        const origLang = configModal.dataset.originalLang;
        const origDashLang = configModal.dataset.originalDashLang || 'auto';
        const origPoster = configModal.dataset.originalPoster;
        const origFanart = configModal.dataset.originalFanart;
        const origPosterQ = configModal.dataset.originalPosterQ;
        const origFanartQ = configModal.dataset.originalFanartQ;
        const origPosterW = parseInt(configModal.dataset.originalPosterW) || 108;
        const origFanartW = parseInt(configModal.dataset.originalFanartW) || 288;

        const newLang = document.getElementById('configLang-dd').dataset.currentValue || 'es';
        const newDashLang = document.getElementById('configDashboardLang-dd').dataset.currentValue || 'auto';
        const newPoster = document.getElementById('configPosterPref-dd').dataset.currentValue || 'show';
        const newFanart = document.getElementById('configFanartPref-dd').dataset.currentValue || 'episode';
        const newPosterQ = document.getElementById('configPosterQuality-dd').dataset.currentValue || 'w185';
        const newFanartQ = document.getElementById('configFanartQuality-dd').dataset.currentValue || 'w300';

        const newPosterW = parseInt(document.getElementById('config-poster-w').value) || 108;
        const newFanartW = parseInt(document.getElementById('config-fanart-w').value) || 288;

        const pwd = pwdInput.value;

        const payload = {
            plex_url: document.getElementById('config-plex-url').value,
            plex_token: document.getElementById('config-plex-token').value,
            tmdb_api_key: document.getElementById('config-tmdb-api').value,
            omdb_api_key: document.getElementById('config-omdb-api') ? document.getElementById('config-omdb-api').value : '',
            mdblist_api_key: document.getElementById('config-mdblist-api') ? document.getElementById('config-mdblist-api').value : '',
            plex_client_id: document.getElementById('config-plex-client-id').value,
            debug_mode: document.getElementById('config-debug').checked,
            auto_update: document.getElementById('config-auto-update').checked,
            notify_updates: document.getElementById('config-notify-updates').checked,
            sync_language: newLang,
            dashboard_language: newDashLang,
            poster_pref: newPoster,
            fanart_pref: newFanart,
            poster_quality: newPosterQ,
            fanart_quality: newFanartQ,
            ui_poster_w: String(newPosterW),
            ui_poster_h: document.getElementById('config-poster-h').value,
            ui_fanart_w: String(newFanartW),
            ui_fanart_h: document.getElementById('config-fanart-h').value,
            ui_grid_gap: document.getElementById('config-grid-gap').value,
            ui_card_radius: document.getElementById('config-card-radius').value,
            ui_bg_color: document.getElementById('config-bg-color').value,
            ui_glass_bg: document.getElementById('config-glass-bg').value,
            ui_glass_border: document.getElementById('config-glass-border').value,
            ui_edit_bg: document.getElementById('config-edit-bg').value,
            ui_combo_bg: document.getElementById('config-combo-bg').value,
            ui_panel_bg: document.getElementById('config-panel-bg').value,
            ui_accent_primary: document.getElementById('config-accent-primary').value,
            ui_accent_hover: document.getElementById('config-accent-hover').value,
            ui_accent_dark: document.getElementById('config-accent-dark').value,
            ui_danger: document.getElementById('config-danger').value,
            ui_glass_blur: document.getElementById('config-glass-blur').value,
            ui_font: document.getElementById('configFont-dd').dataset.currentValue || 'inter',
            ui_text_primary: document.getElementById('config-text-primary').value,
            ui_text_secondary: document.getElementById('config-text-secondary').value,
            ui_show_duration: document.getElementById('config-show-duration').checked,
            ui_show_daily_duration: document.getElementById('config-show-daily-duration').checked,
            ui_show_watch_time: document.getElementById('config-show-watch-time').checked,
            ui_show_title: document.getElementById('config-show-title').checked,
            fanart_mask_opacity: document.getElementById('config-fanart-opacity').value,
        };

        if (pwd) payload.master_password = pwd;

        configModal.classList.add('hidden');

        let needsPoster = (newLang !== origLang) || (newPoster !== origPoster) || (newPosterQ !== origPosterQ);
        let needsFanart = (newLang !== origLang) || (newFanart !== origFanart) || (newFanartQ !== origFanartQ);

        if (newPosterQ === 'dynamic') {
            const getPBucket = (w) => w > 500 ? 780 : w > 342 ? 500 : w > 185 ? 342 : w > 154 ? 185 : 154;
            if (getPBucket(newPosterW) > getPBucket(origPosterW)) needsPoster = true;
        }
        if (newFanartQ === 'dynamic') {
            const getFBucket = (w) => w > 780 ? 1280 : w > 300 ? 780 : 300;
            if (getFBucket(newFanartW) > getFBucket(origFanartW)) needsFanart = true;
        }

        if (needsPoster || needsFanart) {
            let rescanConfirmMsg = state.currentLangData.config_rescan_smart_confirm || 'You have modified options that require higher resolution or a different language. Do you want to download the new art with these settings?';
            let confirmed = await window.customConfirm(rescanConfirmMsg);
            if (confirmed) {
                payload.force_rescan = true;
            }
        }

        showProcessingOverlay(state.currentLangData.overlay_processing || 'Processing request', state.currentLangData.overlay_wait || 'Please wait...');

        try {
            let res = await apiFetch('/api/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                const data = await res.json();
                if (data.status === 'success') {
                    if (data.rescan_started) {
                        hideOverlay(0);
                        document.getElementById('bulk-progress-modal').classList.remove('hidden');
                        document.getElementById('bulk-progress-title').textContent = state.currentLangData.bulk_progress_scraping || 'Downloading images...';
                        document.getElementById('bulk-progress-bar').style.width = "0%";
                        document.getElementById('bulk-progress-bar').classList.add('indeterminate');
                        document.getElementById('bulk-progress-warning').classList.add('hidden');
                        document.getElementById('bulk-progress-current').textContent = "0";
                        document.getElementById('bulk-progress-total').textContent = "0";
                    } else {
                        let successTitle = state.currentLangData.config_saved || 'Settings saved.';
                        updateOverlayResult('success', successTitle);
                        if (newDashLang !== origDashLang) {
                            setTimeout(() => window.location.reload(true), 3000);
                        } else {
                            hideOverlay(3000);

                            let visualChanged = (
                                window.UI_SHOW_DURATION !== payload.ui_show_duration ||
                                window.UI_SHOW_DAILY_DURATION !== payload.ui_show_daily_duration ||
                                window.UI_SHOW_WATCH_TIME !== payload.ui_show_watch_time ||
                                window.UI_SHOW_TITLE !== payload.ui_show_title
                            );

                            loadUIConfig().then(() => {
                                if (visualChanged) reloadHistory();
                            });
                        }
                    }
                } else {
                    updateOverlayResult('error', state.currentLangData.config_save_error || 'Error saving settings.');
                    hideOverlay(3000);
                    setTimeout(() => configModal.classList.remove('hidden'), 3000);
                }
            } else {
                updateOverlayResult('error', state.currentLangData.network_error || 'Network error.');
                hideOverlay(3000);
                setTimeout(() => configModal.classList.remove('hidden'), 3000);
            }
        } catch (e) {
            console.error(e);
            updateOverlayResult('error', state.currentLangData.network_error || 'Network error.');
            hideOverlay(3000);
            setTimeout(() => configModal.classList.remove('hidden'), 3000);
        }
    });

    const setupApiTestBtn = (btnId, inputId, statusId, endpoint, successKey, failKey) => {
        const btn = document.getElementById(btnId);
        const inpEl = document.getElementById(inputId);
        if (inpEl) {
            inpEl.addEventListener('input', () => {
                const status = document.getElementById(statusId);
                if (status) {
                    status.style.display = 'none';
                    status.innerHTML = '';
                    status.className = 'test-feedback';
                }
            });
        }
        if (!btn) return;
        btn.addEventListener('click', async () => {
            const input = document.getElementById(inputId);
            const status = document.getElementById(statusId);
            if (!input || !status) return;
            const val = input.value.trim();
            status.style.display = 'block';
            status.className = 'test-feedback checking';
            status.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> ${state.currentLangData.setup_test_checking || 'Checking...'}`;
            if (!val) {
                status.className = 'test-feedback error';
                status.innerHTML = `<i class="fa-solid fa-circle-xmark"></i> ${state.currentLangData[failKey] || 'API Key is required.'}`;
                return;
            }
            try {
                const res = await apiFetch(endpoint, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ api_key: val }),
                });
                const data = await res.json();
                if (data.success) {
                    status.className = 'test-feedback success';
                    status.innerHTML = `<i class="fa-solid fa-circle-check"></i> ${state.currentLangData[successKey] || 'Valid API Key!'}`;
                } else {
                    status.className = 'test-feedback error';
                    const safeFail = escapeHTML(state.currentLangData[failKey] || 'Invalid API Key.');
                    const safeDetail = escapeHTML(String(data.status || data.error || ''));
                    status.innerHTML = `<i class="fa-solid fa-circle-xmark"></i> ${safeFail} (${safeDetail})`;
                }
            } catch (e) {
                status.className = 'test-feedback error';
                status.innerHTML = `<i class="fa-solid fa-circle-xmark"></i> ${state.currentLangData.setup_test_error || 'Network error.'}`;
            }
        });
    };

    setupApiTestBtn('config-test-tmdb-btn', 'config-tmdb-api', 'config-tmdb-status', '/api/setup/test-tmdb', 'setup_test_tmdb_success', 'setup_test_tmdb_fail');
    setupApiTestBtn('config-test-omdb-btn', 'config-omdb-api', 'config-omdb-status', '/api/setup/test-omdb', 'setup_test_omdb_success', 'setup_test_omdb_fail');
    setupApiTestBtn('config-test-mdblist-btn', 'config-mdblist-api', 'config-mdblist-status', '/api/setup/test-mdblist', 'setup_test_mdblist_success', 'setup_test_mdblist_fail');

    const btnCleanCache = document.getElementById('btn-clean-cache');
    if (btnCleanCache) {
        btnCleanCache.addEventListener('click', async () => {
            let msg = state.currentLangData.config_cache_confirm || "Are you sure you want to delete all images that are no longer associated with any card in the database?";
            let confirmed = await window.customConfirm(msg);
            if (!confirmed) return;

            showProcessingOverlay(state.currentLangData.overlay_processing || 'Processing request', state.currentLangData.overlay_wait || 'Please wait...');
            try {
                let res = await apiFetch('/api/cache/clean', { method: 'POST' });
                if (res.ok) {
                    let data = await res.json();
                    let successTitle = (state.currentLangData.config_cache_success || "Cache successfully cleaned. Files deleted: ") + data.deleted;
                    updateOverlayResult('success', successTitle);
                    hideOverlay(3000);
                } else {
                    updateOverlayResult('error', 'Error clearing cache.');
                    hideOverlay(3000);
                }
            } catch (e) {
                console.error(e);
                updateOverlayResult('error', state.currentLangData.network_error || 'Network error.');
                hideOverlay(3000);
            }
        });
    }
}

export function switchTab(prefix, tab) {
    document.querySelectorAll('#' + prefix + '-sys, #' + prefix + '-scrap, #' + prefix + '-ui').forEach(el => el.classList.remove('active'));
    document.getElementById(prefix + '-' + tab).classList.add('active');

    const btns = document.getElementById(prefix + '-' + tab).parentNode.querySelectorAll('.segmented-btn');
    btns.forEach(b => b.classList.remove('active'));
    const evt = window.event;
    if (evt && evt.currentTarget) {
        evt.currentTarget.classList.add('active');
    }
}

export function toggleWebhooks() {
    const content = document.getElementById('webhooks-content');
    const btnSpan = document.querySelector('#webhooks-toggle-btn span');
    content.classList.toggle('hidden');
    if (content.classList.contains('hidden')) {
        btnSpan.textContent = state.currentLangData.show_webhooks || 'Show Webhooks';
    } else {
        btnSpan.textContent = state.currentLangData.hide_webhooks || 'Hide Webhooks';
    }
}

export function toggleAcc(accElement) {
    const wasOpen = accElement.classList.contains('open');
    document.querySelectorAll('.accordion').forEach(a => a.classList.remove('open'));
    if (!wasOpen) {
        accElement.classList.add('open');
    }
}

export function initPickers() {
    if (typeof Pickr === 'undefined') return;

    const createPickr = (elId, inputId, defaultColor) => {
        const el = document.getElementById(elId);
        if (!el) return null;

        const pickr = Pickr.create({
            el: el,
            theme: 'nano',
            default: defaultColor,
            swatches: [
                '#0d1117',
                'rgba(22, 27, 34, 0.7)',
                '#3584e4',
                '#1a5fb4',
                '#242424',
            ],
            components: {
                preview: true,
                opacity: true,
                hue: true,
                interaction: {
                    hex: true,
                    rgba: true,
                    input: true,
                    save: true,
                    cancel: true,
                },
            },
            i18n: {
                'btn:save': state.currentLangData.btn_save || 'Save',
                'btn:cancel': state.currentLangData.btn_cancel || 'Cancel',
                'btn:clear': state.currentLangData.btn_clear || 'Clear',
            },
        });

        pickr.on('init', instance => {
            instance.setColor(defaultColor);
        });

        pickr.on('init', instance => {
            let val = document.getElementById(inputId).value || defaultColor;
            instance.setColor(val);
        });

        pickr.on('save', (color, instance) => {
            if (color) {
                document.getElementById(inputId).value = color.toRGBA().toString(0);
                instance.hide();
            }
        });

        return pickr;
    };

    window.pickrBgColor = createPickr('pickr-bg-color', 'config-bg-color', '#0d1117');
    window.pickrGlassBg = createPickr('pickr-glass-bg', 'config-glass-bg', 'rgba(22,27,34,0.7)');
    window.pickrGlassBorder = createPickr('pickr-glass-border', 'config-glass-border', 'rgba(255,255,255,0.1)');
    window.pickrEditBg = createPickr('pickr-edit-bg', 'config-edit-bg', 'rgba(22,27,34,0.85)');
    window.pickrComboBg = createPickr('pickr-combo-bg', 'config-combo-bg', 'rgba(13,17,23,0.95)');
    window.pickrPanelBg = createPickr('pickr-panel-bg', 'config-panel-bg', 'rgba(255,255,255,0.03)');
    window.pickrAccentPrimary = createPickr('pickr-accent-primary', 'config-accent-primary', '#58a6ff');
    window.pickrAccentHover = createPickr('pickr-accent-hover', 'config-accent-hover', '#3182ce');
    window.pickrAccentDark = createPickr('pickr-accent-dark', 'config-accent-dark', '#2568a8');
    window.pickrDanger = createPickr('pickr-danger', 'config-danger', '#f85149');
    window.pickrTextPrimary = createPickr('pickr-text-primary', 'config-text-primary', '#c9d1d9');
    window.pickrTextSecondary = createPickr('pickr-text-secondary', 'config-text-secondary', '#8b949e');
}

export function copyWebhookUrl(inputId) {
    let el = document.getElementById(inputId);
    if (!el || !el.value) return;
    let url = el.value;
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(url).then(() => {
            showToast(state.currentLangData.config_copied || "Copied to clipboard", "success");
        }).catch(err => {
            console.error("Clipboard API error:", err);
        });
    } else {
        el.select();
        try {
            document.execCommand('copy');
            showToast(state.currentLangData.config_copied || "Copied to clipboard", "success");
        } catch (err) {
            console.error("Fallback copy error:", err);
        }
    }
}

