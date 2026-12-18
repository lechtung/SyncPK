// Media Detail Modal (TMDB + OMDb/MDBList integrated cinematic view)

import { state, apiFetch, setTooltip, escapeHTML } from './state.js';

let _detailSeq = 0;
let _currentRatingLinks = { tmdb: null, imdb: null };

function _buildRatingLinks(data) {
    if (!data) return { tmdb: null, imdb: null };
    if (data.media_type === 'movie') {
        return {
            tmdb: data.tmdb_id ? `https://www.themoviedb.org/movie/${data.tmdb_id}` : null,
            imdb: data.imdb_id ? `https://www.imdb.com/title/${data.imdb_id}/` : null,
        };
    }
    if (data.media_type === 'episode') {
        const hasEp = data.show_tmdb_id && data.season !== undefined && data.season !== null && data.episode !== undefined && data.episode !== null;
        return {
            tmdb: hasEp ? `https://www.themoviedb.org/tv/${data.show_tmdb_id}/season/${data.season}/episode/${data.episode}` : null,
            imdb: data.ep_imdb_id
                ? `https://www.imdb.com/title/${data.ep_imdb_id}/`
                : (data.show_imdb_id && data.season !== undefined && data.season !== null
                    ? `https://www.imdb.com/title/${data.show_imdb_id}/episodes/?season=${data.season}`
                    : (data.show_imdb_id ? `https://www.imdb.com/title/${data.show_imdb_id}/` : null)),
        };
    }
    if (data.media_type === 'season') {
        return {
            tmdb: (data.show_tmdb_id && data.season_number !== undefined && data.season_number !== null)
                ? `https://www.themoviedb.org/tv/${data.show_tmdb_id}/season/${data.season_number}`
                : null,
            imdb: (data.show_imdb_id && data.season_number !== undefined && data.season_number !== null)
                ? `https://www.imdb.com/title/${data.show_imdb_id}/episodes/?season=${data.season_number}`
                : null,
        };
    }
    // TV show / seasons overview
    const showId = data.tmdb_id || data.show_tmdb_id;
    return {
        tmdb: showId ? `https://www.themoviedb.org/tv/${showId}` : null,
        imdb: data.imdb_id ? `https://www.imdb.com/title/${data.imdb_id}/` : null,
    };
}

function _createRatingPill(className, href, tooltipText) {
    const pill = document.createElement(href ? 'a' : 'div');
    pill.className = `media-rating-pill ${className}`;
    if (href) {
        pill.href = href;
        pill.target = '_blank';
        pill.rel = 'noopener noreferrer';
    }
    setTooltip(pill, href ? `${tooltipText} ↗` : tooltipText);
    return pill;
}

async function _loadExternalRatingsAsync(seq, params) {
    try {
        const qs = new URLSearchParams();
        for (const [k, v] of Object.entries(params)) {
            if (v !== null && v !== undefined && v !== '') qs.set(k, String(v));
        }
        const res = await apiFetch(`/api/media/ratings?${qs.toString()}`);
        if (!res.ok) return;
        const payload = await res.json();
        const modal = document.getElementById('media-detail-modal');
        if (seq !== _detailSeq || !modal || modal.classList.contains('hidden')) return;
        _appendExternalRatings(payload.ratings || {});
    } catch (e) {
        // Non-blocking: TMDB rating is already rendered
    }
}

function _formatStatus(st) {
    if (!st) return '';
    if (st === 'Returning Series') return state.currentLangData.status_returning || 'Returning Series';
    if (st === 'Ended') return state.currentLangData.status_ended || 'Ended';
    if (st === 'Released') return state.currentLangData.status_released || 'Released';
    if (st === 'In Production') return state.currentLangData.status_in_production || 'In Production';
    if (st === 'Canceled') return state.currentLangData.status_canceled || 'Canceled';
    return st;
}

function _formatSeasonsEpisodes(numSeasons, numEpisodes) {
    let parts = [];
    if (numSeasons) {
        const sWord = numSeasons === 1
            ? (state.currentLangData.unit_season || 'season')
            : (state.currentLangData.unit_seasons || 'seasons');
        parts.push(`${numSeasons} ${sWord}`);
    }
    if (numEpisodes) {
        parts.push(`${numEpisodes} ${state.currentLangData.unit_episodes_short || 'eps.'}`);
    }
    return parts.join(' • ');
}

function _showModalLoading() {
    const modal = document.getElementById('media-detail-modal');
    const wrapper = document.getElementById('media-detail-wrapper');
    const loadingEl = document.getElementById('media-detail-loading');
    const errorEl = document.getElementById('media-detail-error');
    const contentEl = document.getElementById('media-detail-content');

    modal.classList.remove('hidden');
    if (wrapper) wrapper.classList.add('hidden');
    if (loadingEl) loadingEl.classList.remove('hidden');
    if (errorEl) errorEl.classList.add('hidden');
    if (contentEl) contentEl.classList.add('hidden');
}

function _resetModalScroll() {
    const box = document.querySelector('.media-detail-box');
    if (box) box.scrollTop = 0;
    const modal = document.getElementById('media-detail-modal');
    if (modal) modal.scrollTop = 0;
    const contentEl = document.getElementById('media-detail-content');
    if (contentEl) contentEl.scrollTop = 0;
}

function _showModalContent() {
    const wrapper = document.getElementById('media-detail-wrapper');
    const loadingEl = document.getElementById('media-detail-loading');
    const contentEl = document.getElementById('media-detail-content');

    if (loadingEl) loadingEl.classList.add('hidden');
    if (wrapper) wrapper.classList.remove('hidden');
    if (contentEl) contentEl.classList.remove('hidden');

    const syncEl = document.getElementById('media-detail-sync-info');
    if (syncEl) {
        syncEl.innerHTML = '';
        syncEl.classList.add('hidden');
    }

    _resetModalScroll();
    requestAnimationFrame(_resetModalScroll);
}

function _showModalError(msg) {
    const wrapper = document.getElementById('media-detail-wrapper');
    const loadingEl = document.getElementById('media-detail-loading');
    const errorEl = document.getElementById('media-detail-error');
    const contentEl = document.getElementById('media-detail-content');

    if (loadingEl) loadingEl.classList.add('hidden');
    if (wrapper) wrapper.classList.remove('hidden');
    if (errorEl) {
        errorEl.classList.remove('hidden');
        const msgEl = document.getElementById('media-detail-error-msg');
        if (msgEl) msgEl.textContent = msg;
    }
    if (contentEl) contentEl.classList.add('hidden');
}

function _buildCastCards(castList) {
    const castListEl = document.getElementById('media-detail-cast');
    const castSection = document.getElementById('media-detail-cast-section');
    if (!castListEl || !castSection) return;
    castListEl.innerHTML = '';
    if (!castList || castList.length === 0) { castSection.classList.add('hidden'); return; }
    castSection.classList.remove('hidden');
    castList.forEach(actor => {
        const card = document.createElement('div');
        card.className = 'cast-card';
        if (actor.profile_path) {
            const img = document.createElement('img');
            img.className = 'cast-photo';
            img.src = actor.profile_path;
            img.alt = actor.name || '';
            img.loading = 'lazy';
            card.appendChild(img);
        } else {
            const ph = document.createElement('div');
            ph.className = 'cast-photo-placeholder';
            ph.textContent = actor.name ? actor.name.charAt(0) : '?';
            card.appendChild(ph);
        }
        const info = document.createElement('div');
        info.className = 'cast-info';
        const nameEl = document.createElement('div');
        nameEl.className = 'cast-name';
        nameEl.textContent = actor.name || '';
        info.appendChild(nameEl);
        if (actor.character) {
            const charEl = document.createElement('div');
            charEl.className = 'cast-character';
            charEl.textContent = actor.character;
            info.appendChild(charEl);
        }
        card.appendChild(info);
        castListEl.appendChild(card);
    });
}

function _setBackdrop(imgUrl) {
    const el = document.getElementById('media-detail-backdrop');
    if (el) el.style.backgroundImage = imgUrl ? `url('${imgUrl}')` : 'none';
}

function _setPoster(imgUrl, altText) {
    const el = document.getElementById('media-detail-poster');
    if (!el) return;
    if (imgUrl) {
        el.src = imgUrl;
        el.alt = altText || '';
        el.style.display = 'block';
    } else {
        el.src = '';
        el.style.display = 'none';
    }
}

function _setBreadcrumb() {
    const nav = document.getElementById('media-detail-nav');
    if (nav) {
        nav.classList.add('hidden');
        nav.style.display = 'none';
    }
}

// ---- ENTRY POINT: open from a history card click ----
export async function openMediaDetailModal(item) {
    const modal = document.getElementById('media-detail-modal');
    if (!modal) return;

    if (item.media_type === 'episode') {
        const showTmdbId = item.show_tmdb_id || item.tmdb_id;
        const season = item.season;
        const episode = item.episode;
        if (!showTmdbId || season === null || season === undefined || episode === null || episode === undefined) {
            _showModalError(state.currentLangData.media_detail_no_tmdb_ep || 'This episode has no associated TMDB data.');
            return;
        }
        await openEpisodeView(showTmdbId, season, episode, item);
    } else {
        const tmdbId = item.tmdb_id;
        if (!tmdbId) {
            _showModalError(state.currentLangData.media_detail_no_tmdb_movie || 'This movie has no associated TMDB ID.');
            return;
        }
        await openMovieView(tmdbId, item);
    }
}

// ---- MOVIE VIEW ----
export async function openMovieView(tmdbId, localItem) {
    const seq = ++_detailSeq;
    _showModalLoading();
    _setBreadcrumb([{ label: localItem ? (localItem.title || (state.currentLangData.media_type_movie || 'Movie')) : (state.currentLangData.media_type_movie || 'Movie') }]);
    try {
        const res = await apiFetch(`/api/media/details_live?media_type=movie&tmdb_id=${tmdbId}&include_ratings=false`);
        if (!res.ok) throw new Error(`Error ${res.status}`);
        const data = await res.json();
        if (seq !== _detailSeq) return;
        _renderMovieContent(data, localItem);
        if (data.has_external_ratings_provider) {
            _loadExternalRatingsAsync(seq, { media_type: 'movie', tmdb_id: tmdbId, imdb_id: data.imdb_id });
        }
    } catch (err) {
        if (seq !== _detailSeq) return;
        console.error('Error fetching movie details:', err);
        _showModalError((state.currentLangData.media_detail_load_error || 'Could not load details: ') + err.message);
    }
}

function _renderMovieContent(data, localItem) {
    _showModalContent();
    _setBackdrop(data.backdrop_path || (localItem && _resolveLocalPath(localItem.fanart_path, 'fanarts')));
    _setPoster(data.poster_path || (localItem && _resolveLocalPath(localItem.poster_path, 'posters')), data.title);

    _setBreadcrumb([{ label: data.title || (state.currentLangData.media_type_movie || 'Movie') }]);

    const titleEl = document.getElementById('media-detail-title');
    if (titleEl) {
        titleEl.classList.remove('is-link');
        titleEl.onclick = null;
        setTooltip(titleEl, '');
    }
    const taglineEl = document.getElementById('media-detail-tagline');
    if (taglineEl) {
        taglineEl.classList.remove('is-link');
        taglineEl.onclick = null;
        setTooltip(taglineEl, '');
    }

    _setHeaderInfo(data, localItem, null);
    _setRatings(data);
    _setSyncInfo(localItem);

    const ovSec = document.getElementById('media-detail-overview-section');
    if (ovSec) ovSec.classList.remove('hidden');
    _setOverview(data.overview);
    _setCreators(data.creators, state.currentLangData.media_detail_directed_by || 'Directed by');
    _buildCastCards(data.cast);
    _hideSeasonsSection();
}

// ---- SHOW VIEW ----
export async function openShowView(showTmdbId, localItem) {
    const seq = ++_detailSeq;
    _showModalLoading();
    _setBreadcrumb([{ label: '...' }]);
    try {
        const res = await apiFetch(`/api/media/details_live?media_type=tv&tmdb_id=${showTmdbId}&include_ratings=false`);
        if (!res.ok) throw new Error(`Error ${res.status}`);
        const data = await res.json();
        if (seq !== _detailSeq) return;
        _renderShowContent(data, showTmdbId, localItem);
        if (data.has_external_ratings_provider) {
            _loadExternalRatingsAsync(seq, { media_type: 'tv', tmdb_id: showTmdbId, imdb_id: data.imdb_id });
        }
    } catch (err) {
        if (seq !== _detailSeq) return;
        console.error('Error fetching show details:', err);
        _showModalError((state.currentLangData.media_detail_load_error || 'Could not load details: ') + err.message);
    }
}

function _renderShowContent(data, showTmdbId, localItem) {
    _showModalContent();
    _setBackdrop(data.backdrop_path);
    const poster = data.poster_path || (localItem && _resolveLocalPath(localItem.poster_path, 'posters'));
    _setPoster(poster, data.title);

    _setBreadcrumb([{ label: data.title || (state.currentLangData.media_type_tv || 'TV Show') }]);

    const titleEl = document.getElementById('media-detail-title');
    if (titleEl) {
        titleEl.classList.remove('is-link');
        titleEl.onclick = null;
        setTooltip(titleEl, '');
    }
    const taglineEl = document.getElementById('media-detail-tagline');
    if (taglineEl) {
        taglineEl.classList.remove('is-link');
        taglineEl.onclick = null;
        setTooltip(taglineEl, '');
    }

    _setHeaderInfo(data, localItem, null);
    _setRatings(data);

    // CRITICAL: A full series never has a single watch event – clear and hide sync-info completely
    const syncEl = document.getElementById('media-detail-sync-info');
    if (syncEl) {
        syncEl.innerHTML = '';
        syncEl.classList.add('hidden');
    }

    const ovSec = document.getElementById('media-detail-overview-section');
    if (ovSec) ovSec.classList.remove('hidden');
    _setOverview(data.overview);
    _setCreators(data.creators, state.currentLangData.media_detail_created_by || 'Created by');
    _buildCastCards(data.cast);

    _renderSeasonsButton(showTmdbId, data, localItem);
}

// ---- SEASONS LIST VIEW ----
export async function openSeasonsView(showTmdbId, showName, localItem, backdropUrl) {
    const seq = ++_detailSeq;
    _showModalLoading();
    try {
        const [showRes, seasonsRes] = await Promise.all([
            apiFetch(`/api/media/details_live?media_type=tv&tmdb_id=${showTmdbId}&include_ratings=false`),
            apiFetch(`/api/media/show_seasons?show_tmdb_id=${showTmdbId}`),
        ]);
        if (!showRes.ok) throw new Error(`Error fetching details: ${showRes.status}`);
        const showData = await showRes.json();
        const seasonsData = seasonsRes.ok ? await seasonsRes.json() : { seasons: [] };
        if (seq !== _detailSeq) return;
        _renderSeasonsContent(showData, seasonsData, showTmdbId, localItem);
        if (showData.has_external_ratings_provider) {
            _loadExternalRatingsAsync(seq, { media_type: 'tv', tmdb_id: showTmdbId, imdb_id: showData.imdb_id });
        }
    } catch (err) {
        if (seq !== _detailSeq) return;
        _showModalError((state.currentLangData.media_detail_seasons_error || 'Could not load seasons: ') + err.message);
    }
}

function _renderSeasonsContent(showData, seasonsData, showTmdbId, localItem) {
    _showModalContent();
    _setBackdrop(showData.backdrop_path);
    const poster = showData.poster_path || (localItem && _resolveLocalPath(localItem.poster_path, 'posters'));
    _setPoster(poster, showData.title);

    _setBreadcrumb([{ label: showData.title || (state.currentLangData.media_type_tv || 'TV Show') }]);

    const titleEl = document.getElementById('media-detail-title');
    if (titleEl) {
        titleEl.textContent = showData.title || (showData.name || (state.currentLangData.media_type_tv || 'TV Show'));
        titleEl.classList.add('is-link');
        setTooltip(titleEl, (state.currentLangData.media_detail_back_to_show || 'Back to overview of {show}').replace('{show}', showData.title));
        titleEl.onclick = () => openShowView(showTmdbId, localItem);
    }
    const yearEl = document.getElementById('media-detail-year');
    if (yearEl) yearEl.textContent = showData.release_year ? `(${showData.release_year})` : '';

    const taglineEl = document.getElementById('media-detail-tagline');
    if (taglineEl) {
        if (showData.tagline) {
            taglineEl.textContent = `"${showData.tagline}"`;
            taglineEl.classList.remove('hidden');
            taglineEl.classList.remove('is-link');
            taglineEl.style.color = '#ffca28';
            taglineEl.style.fontStyle = 'italic';
            taglineEl.style.fontWeight = '400';
            taglineEl.style.fontSize = '0.95rem';
            taglineEl.style.lineHeight = '1.35';
            taglineEl.onclick = null;
            setTooltip(taglineEl, '');
        } else {
            taglineEl.textContent = '';
            taglineEl.classList.add('hidden');
        }
    }

    const ageEl = document.getElementById('media-detail-age');
    if (ageEl) {
        if (showData.age_rating) { ageEl.textContent = `+${showData.age_rating}`; ageEl.classList.remove('hidden'); }
        else ageEl.classList.add('hidden');
    }

    const typeEl = document.getElementById('media-detail-type');
    if (typeEl) { typeEl.textContent = state.currentLangData.media_type_tv || 'TV Show'; typeEl.classList.remove('hidden'); }

    const genresEl = document.getElementById('media-detail-genres');
    if (genresEl) {
        genresEl.innerHTML = '';
        (showData.genres || []).forEach(g => {
            const chip = document.createElement('span');
            chip.className = 'genre-chip';
            chip.textContent = g;
            genresEl.appendChild(chip);
        });
    }

    const statusEl = document.getElementById('media-detail-status');
    if (statusEl) {
        if (showData.status) {
            statusEl.textContent = _formatStatus(showData.status);
            statusEl.classList.remove('hidden');
        } else statusEl.classList.add('hidden');
    }

    const durEl = document.getElementById('media-detail-seasons-runtime');
    if (durEl) {
        const parts = _formatSeasonsEpisodes(showData.number_of_seasons, showData.number_of_episodes);
        durEl.textContent = parts;
        durEl.classList.toggle('hidden', !parts);
    }

    _setRatings(showData);

    const btnArea = document.getElementById('media-detail-seasons-btn-area');
    if (btnArea) btnArea.classList.add('hidden');
    const syncEl = document.getElementById('media-detail-sync-info');
    if (syncEl) { syncEl.innerHTML = ''; syncEl.classList.add('hidden'); }

    const ovSec = document.getElementById('media-detail-overview-section');
    if (ovSec) ovSec.classList.add('hidden');
    const creatorsSection = document.getElementById('media-detail-creators-section');
    if (creatorsSection) creatorsSection.classList.add('hidden');
    const castSection = document.getElementById('media-detail-cast-section');
    if (castSection) castSection.classList.add('hidden');

    const seasons = seasonsData.seasons || [];
    const seasonsSection = document.getElementById('media-detail-seasons-section');
    const heading = document.getElementById('media-detail-seasons-heading');
    if (heading) heading.textContent = (state.currentLangData.media_detail_seasons_title || 'Seasons') + ' (' + seasons.length + ')';
    if (seasonsSection) {
        seasonsSection.classList.remove('hidden');
        const list = document.getElementById('media-detail-seasons-list');
        if (list) {
            list.innerHTML = '';
            seasons.forEach(s => {
                const row = document.createElement('div');
                row.className = 'season-row';
                setTooltip(row, (state.currentLangData.media_detail_view_episodes_of || 'View episodes of {name}').replace(
                    '{name}',
                    s.name || ((state.currentLangData.unit_season || 'Season') + ' ' + s.season_number)
                ));
                row.addEventListener('click', () => openSeasonEpisodesView(showTmdbId, s.season_number, showData.title, localItem, showData.backdrop_path));

                const posterWrap = document.createElement('div');
                posterWrap.className = 'season-poster-wrap';
                if (s.poster_path) {
                    const img = document.createElement('img');
                    img.className = 'season-poster-img';
                    img.src = s.poster_path;
                    img.alt = s.name;
                    img.loading = 'lazy';
                    posterWrap.appendChild(img);
                } else {
                    posterWrap.innerHTML = `<div class="season-poster-ph">${s.season_number || '?'}</div>`;
                }

                const info = document.createElement('div');
                info.className = 'season-info-col';

                const nameEl = document.createElement('div');
                nameEl.className = 'season-name';
                nameEl.textContent = s.name || ((state.currentLangData.unit_season || 'Season') + ' ' + s.season_number);

                const meta = document.createElement('div');
                meta.className = 'season-meta-row';
                const scoreBadge = s.vote_average > 0 ? `<span class="season-score-badge">★ ${Number(s.vote_average).toFixed(1)}</span>` : '';
                const year = s.air_date ? s.air_date.substring(0, 4) : '';
                const eps = s.episode_count ? `${s.episode_count} ${state.currentLangData.unit_episodes || 'episodes'}` : '';
                const parts = [scoreBadge, year, eps].filter(Boolean);
                meta.innerHTML = parts.join(' <span style="opacity:0.4">•</span> ');

                info.appendChild(nameEl);
                info.appendChild(meta);

                if (s.air_date) {
                    const airEl = document.createElement('div');
                    airEl.className = 'season-air-date';
                    let formattedDate = s.air_date;
                    try {
                        const dp = s.air_date.split('-');
                        if (dp.length === 3) {
                            formattedDate = new Date(parseInt(dp[0]), parseInt(dp[1]) - 1, parseInt(dp[2])).toLocaleDateString(
                                state.activeLang,
                                { day: 'numeric', month: 'long', year: 'numeric' }
                            );
                        }
                    } catch (e) { }
                    airEl.textContent = (state.currentLangData.season_premiered_text || '{season} of {show} premiered on {date}.')
                        .replace('{season}', s.name || ((state.currentLangData.unit_season || 'Season') + ' ' + s.season_number))
                        .replace('{show}', showData.title)
                        .replace('{date}', formattedDate);
                    info.appendChild(airEl);
                }

                if (s.overview) {
                    const ov = document.createElement('div');
                    ov.className = 'season-overview';
                    ov.textContent = s.overview;
                    info.appendChild(ov);
                }

                row.appendChild(posterWrap);
                row.appendChild(info);
                list.appendChild(row);
            });
        }
    }
    _resetModalScroll();
}

// ---- SEASON EPISODES VIEW ----
export async function openSeasonEpisodesView(showTmdbId, seasonNum, showName, localItem, backdropUrl) {
    const seq = ++_detailSeq;
    _showModalLoading();
    try {
        const [seasonRes, showRes] = await Promise.all([
            apiFetch(`/api/media/season_details?show_tmdb_id=${showTmdbId}&season=${seasonNum}`),
            apiFetch(`/api/media/details_live?media_type=tv&tmdb_id=${showTmdbId}&include_ratings=false`),
        ]);
        if (!seasonRes.ok) throw new Error(`Error ${seasonRes.status}`);
        const seasonData = await seasonRes.json();
        const showData = showRes.ok ? await showRes.json() : null;
        if (seq !== _detailSeq) return;
        _renderSeasonEpisodesContent(seasonData, showData, showTmdbId, localItem);
    } catch (err) {
        if (seq !== _detailSeq) return;
        _showModalError((state.currentLangData.media_detail_episodes_error || 'Could not load episodes: ') + err.message);
    }
}

function _renderSeasonEpisodesContent(data, showData, showTmdbId, localItem) {
    _showModalContent();
    const bd = data.backdrop_path || (showData && showData.backdrop_path);
    _setBackdrop(bd);
    const poster = data.poster_path || (showData && showData.poster_path);
    _setPoster(poster, data.season_name);

    const showTitle = (showData && showData.title) || data.show_name || (state.currentLangData.media_type_tv || 'TV Show');
    const seasonName = data.season_name || ((state.currentLangData.unit_season || 'Season') + ' ' + data.season_number);
    _setBreadcrumb([{ label: showTitle }]);

    const titleEl = document.getElementById('media-detail-title');
    if (titleEl) {
        titleEl.textContent = `${showTitle} – ${seasonName}`;
        titleEl.classList.add('is-link');
        setTooltip(titleEl, (state.currentLangData.media_detail_view_seasons_of || 'View seasons of {show}').replace('{show}', showTitle));
        titleEl.onclick = () => openSeasonsView(showTmdbId, showTitle, localItem, bd);
    }
    const yearEl = document.getElementById('media-detail-year');
    if (yearEl) {
        const sYear = data.air_date ? data.air_date.substring(0, 4) : ((showData && showData.release_year) || '');
        yearEl.textContent = sYear ? `(${sYear})` : '';
    }

    const taglineEl = document.getElementById('media-detail-tagline');
    if (taglineEl) {
        const synText = data.overview || (showData && showData.overview) || '';
        if (synText) {
            taglineEl.textContent = synText;
            taglineEl.classList.remove('hidden');
            taglineEl.classList.remove('is-link');
            taglineEl.style.color = '#cbd5e1';
            taglineEl.style.fontStyle = 'normal';
            taglineEl.style.fontWeight = '400';
            taglineEl.style.fontSize = '0.92rem';
            taglineEl.style.lineHeight = '1.45';
            taglineEl.onclick = null;
            setTooltip(taglineEl, '');
        } else {
            taglineEl.textContent = '';
            taglineEl.classList.add('hidden');
        }
    }

    const ageEl = document.getElementById('media-detail-age');
    if (ageEl) {
        const age = showData && showData.age_rating;
        if (age) { ageEl.textContent = `+${age}`; ageEl.classList.remove('hidden'); }
        else ageEl.classList.add('hidden');
    }

    const typeEl = document.getElementById('media-detail-type');
    if (typeEl) { typeEl.textContent = state.currentLangData.media_type_tv || 'TV Show'; typeEl.classList.remove('hidden'); }

    const genresEl = document.getElementById('media-detail-genres');
    if (genresEl) {
        genresEl.innerHTML = '';
        const genres = (showData && showData.genres) || [];
        genres.forEach(g => {
            const chip = document.createElement('span');
            chip.className = 'genre-chip';
            chip.textContent = g;
            genresEl.appendChild(chip);
        });
    }

    const statusEl = document.getElementById('media-detail-status');
    if (statusEl) {
        const st = showData && showData.status;
        if (st) {
            statusEl.textContent = _formatStatus(st);
            statusEl.classList.remove('hidden');
        } else statusEl.classList.add('hidden');
    }

    const epCountEl = document.getElementById('media-detail-seasons-runtime');
    if (epCountEl) {
        const epCount = data.episodes ? data.episodes.length : 0;
        epCountEl.textContent = `${epCount} ${state.currentLangData.unit_episodes || 'episodes'}`;
        epCountEl.classList.remove('hidden');
    }

    const ratingsEl = document.getElementById('media-detail-ratings');
    if (ratingsEl) {
        ratingsEl.innerHTML = '';
        const seasonLinks = _buildRatingLinks({
            media_type: 'season',
            show_tmdb_id: showTmdbId,
            season_number: data.season_number,
            show_imdb_id: showData && showData.imdb_id,
        });
        _currentRatingLinks = seasonLinks;
        const score = data.vote_average || (showData && showData.tmdb_vote_average) || 0;
        if (score > 0) {
            const pill = _createRatingPill('rating-tmdb', seasonLinks.tmdb, 'The Movie Database (TMDB)');
            const votes = data.vote_count ? ` <span class="rating-votes">(${data.vote_count.toLocaleString()})</span>` : '';
            const tmdbScore = Number(score).toFixed(1);
            pill.innerHTML = `<span>⭐ TMDB</span> <span>${tmdbScore}</span>${votes}`;
            ratingsEl.appendChild(pill);
        }
    }

    const syncEl = document.getElementById('media-detail-sync-info');
    if (syncEl) { syncEl.innerHTML = ''; syncEl.classList.add('hidden'); }
    _renderSeasonsButton(
        showTmdbId,
        {
            title: showTitle,
            number_of_seasons: (showData && showData.number_of_seasons) || null,
            backdrop_path: bd,
        },
        localItem,
        false
    );

    const ovSec = document.getElementById('media-detail-overview-section');
    if (ovSec) {
        ovSec.classList.add('hidden');
        const ovText = document.getElementById('media-detail-overview');
        if (ovText) ovText.textContent = '';
    }
    const creatorsSection = document.getElementById('media-detail-creators-section');
    if (creatorsSection) creatorsSection.classList.add('hidden');
    const castSection = document.getElementById('media-detail-cast-section');
    if (castSection) castSection.classList.add('hidden');

    const seasonsSection = document.getElementById('media-detail-seasons-section');
    const heading = document.getElementById('media-detail-seasons-heading');
    if (heading) heading.textContent = (state.currentLangData.media_detail_episodes_title || 'Episodes') + ' (' + (data.episodes || []).length + ')';
    if (seasonsSection) {
        seasonsSection.classList.remove('hidden');
        const list = document.getElementById('media-detail-seasons-list');
        if (list) {
            list.innerHTML = '';
            (data.episodes || []).forEach(ep => {
                const row = document.createElement('div');
                row.className = 'episode-row';
                setTooltip(row, (state.currentLangData.media_detail_view_details_of || 'View details of {name}').replace(
                    '{name}',
                    ep.name || ((state.currentLangData.unit_episode || 'Episode') + ' ' + ep.episode_number)
                ));
                row.addEventListener('click', () => openEpisodeView(showTmdbId, data.season_number, ep.episode_number, localItem));

                const stillWrap = document.createElement('div');
                stillWrap.className = 'episode-still-wrap';
                if (ep.still_path) {
                    const img = document.createElement('img');
                    img.className = 'episode-still-img';
                    img.src = ep.still_path;
                    img.alt = ep.name || '';
                    img.loading = 'lazy';
                    stillWrap.appendChild(img);
                } else {
                    stillWrap.innerHTML = `<div class="episode-still-ph">E${ep.episode_number}</div>`;
                }

                const info = document.createElement('div');
                info.className = 'episode-info-col';

                const titleRow = document.createElement('div');
                titleRow.className = 'episode-title-row';
                const safeEpNum = escapeHTML(String(ep.episode_number ?? ''));
                const safeEpName = escapeHTML(ep.name || ((state.currentLangData.unit_episode || 'Episode') + ' ' + ep.episode_number));
                titleRow.innerHTML = `<span class="episode-num">${safeEpNum}</span> <span class="episode-name">${safeEpName}</span>`;

                const meta = document.createElement('div');
                meta.className = 'episode-meta-row';
                const scoreBadge = ep.vote_average > 0 ? `<span class="season-score-badge">★ ${Number(ep.vote_average).toFixed(1)}</span>` : '';
                let airDateFormatted = '';
                if (ep.air_date) {
                    try {
                        const dp = ep.air_date.split('-');
                        if (dp.length === 3) {
                            airDateFormatted = new Date(parseInt(dp[0]), parseInt(dp[1]) - 1, parseInt(dp[2])).toLocaleDateString(
                                state.activeLang,
                                { day: 'numeric', month: 'long', year: 'numeric' }
                            );
                        }
                    } catch (e) {
                        airDateFormatted = ep.air_date;
                    }
                }
                const rt = ep.runtime ? `${escapeHTML(String(ep.runtime))}m` : '';
                const parts = [scoreBadge, escapeHTML(airDateFormatted), rt].filter(Boolean);
                meta.innerHTML = parts.join(' <span style="opacity:0.4">•</span> ');

                info.appendChild(titleRow);
                info.appendChild(meta);

                if (ep.overview) {
                    const ov = document.createElement('div');
                    ov.className = 'episode-overview';
                    ov.textContent = ep.overview;
                    info.appendChild(ov);
                }

                row.appendChild(stillWrap);
                row.appendChild(info);
                list.appendChild(row);
            });
        }
    }
    _resetModalScroll();
}

// ---- EPISODE VIEW ----
export async function openEpisodeView(showTmdbId, seasonNum, episodeNum, localItem) {
    const seq = ++_detailSeq;
    _showModalLoading();
    try {
        const res = await apiFetch(`/api/media/episode_details?show_tmdb_id=${showTmdbId}&season=${seasonNum}&episode=${episodeNum}&include_ratings=false`);
        if (!res.ok) throw new Error(`Error ${res.status}`);
        const data = await res.json();
        if (seq !== _detailSeq) return;
        _renderEpisodeContent(data, showTmdbId, localItem);
        if (data.has_external_ratings_provider) {
            _loadExternalRatingsAsync(seq, {
                media_type: 'episode',
                show_tmdb_id: showTmdbId,
                season: seasonNum,
                episode: episodeNum,
                ep_imdb_id: data.ep_imdb_id,
                show_imdb_id: data.show_imdb_id,
            });
        }
    } catch (err) {
        if (seq !== _detailSeq) return;
        console.error('Error fetching episode details:', err);
        _showModalError((state.currentLangData.media_detail_episode_error || 'Could not load episode details: ') + err.message);
    }
}

function _renderEpisodeContent(data, showTmdbId, localItem) {
    _showModalContent();
    _setBackdrop(data.backdrop_path || (localItem && _resolveLocalPath(localItem.fanart_path, 'fanarts')));

    const isExactEpisode = localItem && localItem.media_type === 'episode'
        && Number(localItem.season) === Number(data.season)
        && Number(localItem.episode) === Number(data.episode);
    const localPoster = isExactEpisode ? _resolveLocalPath(localItem.poster_path, 'posters') : null;
    const posterToUse = data.season_poster_path || localPoster || data.show_poster_path;
    _setPoster(posterToUse, data.title);

    const showName = data.show_name || (localItem ? localItem.show_title : (state.currentLangData.media_type_tv || 'TV Show'));
    const showYear = data.show_year ? `(${data.show_year})` : '';

    const epLabel = state.currentLangData.unit_episode || 'Episode';
    const seasonLabel = state.currentLangData.unit_season || 'Season';
    _setBreadcrumb([
        { label: showName, onClick: () => openShowView(showTmdbId, localItem) },
        { label: `${seasonLabel} ${data.season}`, onClick: () => openSeasonEpisodesView(showTmdbId, data.season, showName, localItem, data.backdrop_path) },
        { label: `E${String(data.episode).padStart(2, '0')} – ${data.title || epLabel}` },
    ]);

    const titleEl = document.getElementById('media-detail-title');
    if (titleEl) {
        titleEl.textContent = showName;
        titleEl.classList.add('is-link');
        setTooltip(titleEl, (state.currentLangData.media_detail_view_details_of || 'View details of {name}').replace('{name}', showName));
        titleEl.onclick = () => openShowView(showTmdbId, localItem);
    }
    const yearEl = document.getElementById('media-detail-year');
    if (yearEl) yearEl.textContent = showYear;

    const taglineEl = document.getElementById('media-detail-tagline');
    if (taglineEl) {
        const epNum = `T${String(data.season).padStart(2, '0')}xE${String(data.episode).padStart(2, '0')}`;
        let epDateStr = '';
        if (data.air_date) {
            try {
                const parts = data.air_date.split('-');
                if (parts.length === 3) {
                    const d = new Date(parseInt(parts[0]), parseInt(parts[1]) - 1, parseInt(parts[2]));
                    epDateStr = ` (${d.toLocaleDateString(state.activeLang, { day: 'numeric', month: 'short', year: 'numeric' })})`;
                }
            } catch (e) {
                epDateStr = ` (${data.air_date})`;
            }
        }
        taglineEl.textContent = `${data.title || (state.currentLangData.unit_episode || 'Episode') + ' ' + data.episode} • ${epNum}${epDateStr}`;
        taglineEl.classList.remove('hidden');
        taglineEl.classList.add('is-link');
        taglineEl.style.color = '#38bdf8';
        taglineEl.style.fontStyle = 'normal';
        setTooltip(taglineEl, (state.currentLangData.media_detail_view_season_episodes || 'View episodes of Season {season}').replace('{season}', data.season));
        taglineEl.onclick = () => openSeasonEpisodesView(showTmdbId, data.season, showName, localItem, data.backdrop_path);
    }

    const ageEl = document.getElementById('media-detail-age');
    if (ageEl) {
        if (data.age_rating) {
            ageEl.textContent = `+${data.age_rating}`;
            ageEl.classList.remove('hidden');
        } else {
            ageEl.classList.add('hidden');
        }
    }
    const typeEl = document.getElementById('media-detail-type');
    if (typeEl) { typeEl.textContent = state.currentLangData.media_type_episode || 'Episode'; typeEl.classList.remove('hidden'); }
    const statusEl = document.getElementById('media-detail-status');
    if (statusEl) statusEl.classList.add('hidden');
    const durEl = document.getElementById('media-detail-seasons-runtime');
    if (durEl) {
        durEl.textContent = data.runtime ? `${data.runtime}m` : '';
        if (data.runtime) durEl.classList.remove('hidden'); else durEl.classList.add('hidden');
    }
    const genresEl = document.getElementById('media-detail-genres');
    if (genresEl) {
        genresEl.innerHTML = '';
        (data.genres || []).forEach(g => {
            const chip = document.createElement('span');
            chip.className = 'genre-chip';
            chip.textContent = g;
            genresEl.appendChild(chip);
        });
    }

    _setRatings(data);
    _setSyncInfoForEpisode(showTmdbId, data.season, data.episode, localItem);

    const ovSec = document.getElementById('media-detail-overview-section');
    if (ovSec) ovSec.classList.remove('hidden');
    _setOverview(data.overview || (state.currentLangData.media_detail_no_overview || 'Episode synopsis not available.'));
    _setCreators(data.directors, state.currentLangData.media_detail_directed_by || 'Directed by');

    const fullCast = [...(data.cast || []), ...(data.guest_stars || [])];
    _buildCastCards(fullCast);
    _renderSeasonsButton(
        showTmdbId,
        {
            title: showName,
            number_of_seasons: data.number_of_seasons,
            backdrop_path: data.backdrop_path,
        },
        localItem,
        true
    );
}

// ---- SHARED HELPERS ----
function _setHeaderInfo(data, localItem) {
    const titleEl = document.getElementById('media-detail-title');
    if (titleEl) {
        titleEl.textContent = data.title || (localItem ? (localItem.media_type === 'movie' ? localItem.title : localItem.show_title) : (state.currentLangData.untitled || 'Untitled'));
    }

    const yearEl = document.getElementById('media-detail-year');
    if (yearEl) yearEl.textContent = data.release_year ? `(${data.release_year})` : '';

    const taglineEl = document.getElementById('media-detail-tagline');
    if (taglineEl) {
        if (data.tagline) {
            taglineEl.textContent = `"${data.tagline}"`;
            taglineEl.classList.remove('hidden');
            taglineEl.style.color = '#ffca28';
            taglineEl.style.fontStyle = 'italic';
        } else {
            taglineEl.textContent = '';
            taglineEl.classList.add('hidden');
        }
    }

    const ageEl = document.getElementById('media-detail-age');
    if (ageEl) {
        if (data.age_rating) { ageEl.textContent = `+${data.age_rating}`; ageEl.classList.remove('hidden'); }
        else ageEl.classList.add('hidden');
    }

    const typeEl = document.getElementById('media-detail-type');
    if (typeEl) typeEl.textContent = data.media_type === 'tv'
        ? (state.currentLangData.media_type_tv || 'TV Show')
        : (state.currentLangData.media_type_movie || 'Movie');

    const statusEl = document.getElementById('media-detail-status');
    if (statusEl) {
        if (data.status) {
            statusEl.textContent = _formatStatus(data.status);
            statusEl.classList.remove('hidden');
        } else statusEl.classList.add('hidden');
    }

    const durEl = document.getElementById('media-detail-seasons-runtime');
    if (durEl) {
        if (data.media_type === 'tv') {
            const parts = _formatSeasonsEpisodes(data.number_of_seasons, data.number_of_episodes);
            durEl.textContent = parts;
            durEl.classList.toggle('hidden', !parts);
        } else if (data.runtime) {
            let h = Math.floor(data.runtime / 60), m = data.runtime % 60;
            durEl.textContent = (h > 0 ? `${h}h ` : '') + `${m}m`;
            durEl.classList.remove('hidden');
        } else durEl.classList.add('hidden');
    }

    const genresEl = document.getElementById('media-detail-genres');
    if (genresEl) {
        genresEl.innerHTML = '';
        (data.genres || []).forEach(g => {
            const chip = document.createElement('span');
            chip.className = 'genre-chip';
            chip.textContent = g;
            genresEl.appendChild(chip);
        });
    }
}

function _appendExternalRatings(omdb, links = _currentRatingLinks) {
    const ratingsEl = document.getElementById('media-detail-ratings');
    if (!ratingsEl || !omdb) return;

    if (omdb.imdb && omdb.imdb.score && !ratingsEl.querySelector('.rating-imdb')) {
        const pill = _createRatingPill('rating-imdb', links && links.imdb, 'IMDb');
        const votes = omdb.imdb.votes ? ` <span class="rating-votes">(${escapeHTML(String(omdb.imdb.votes))})</span>` : '';
        const rawScore = Number(omdb.imdb.score);
        const imdbScore = !isNaN(rawScore) ? rawScore.toFixed(1) : escapeHTML(String(omdb.imdb.score));
        pill.innerHTML = `<span><i class="fa-brands fa-imdb" style="font-size:1.15em; vertical-align:middle; margin-right:3px;"></i>IMDb</span> <span>${imdbScore}</span>${votes}`;
        ratingsEl.appendChild(pill);
    }
    if (omdb.rotten_tomatoes && !ratingsEl.querySelector('.rating-rt')) {
        const pill = _createRatingPill('rating-rt', null, 'Rotten Tomatoes');
        const rawRt = String(omdb.rotten_tomatoes).replace('%', '').trim();
        const numRt = parseFloat(rawRt);
        const rtScore = !isNaN(numRt) ? (numRt / 10).toFixed(1) : escapeHTML(rawRt);
        pill.innerHTML = `<span>🍅 RT</span> <span>${rtScore}</span>`;
        ratingsEl.appendChild(pill);
    }
    if (omdb.metacritic && !ratingsEl.querySelector('.rating-meta')) {
        const pill = _createRatingPill('rating-meta', null, 'Metacritic');
        const rawMeta = String(omdb.metacritic).replace('/100', '').replace('%', '').trim();
        const numMeta = parseFloat(rawMeta);
        const metaScore = !isNaN(numMeta) ? (numMeta / 10).toFixed(1) : escapeHTML(rawMeta);
        pill.innerHTML = `<span>Ⓜ️ Meta</span> <span>${metaScore}</span>`;
        ratingsEl.appendChild(pill);
    }
}

function _setRatings(data) {
    const ratingsEl = document.getElementById('media-detail-ratings');
    if (!ratingsEl) return;
    ratingsEl.innerHTML = '';

    const links = _buildRatingLinks(data);
    _currentRatingLinks = links;

    if (data.tmdb_vote_average) {
        const pill = _createRatingPill('rating-tmdb', links.tmdb, 'The Movie Database (TMDB)');
        const votes = data.tmdb_vote_count ? ` <span class="rating-votes">(${data.tmdb_vote_count.toLocaleString()})</span>` : '';
        const tmdbScore = Number(data.tmdb_vote_average).toFixed(1);
        pill.innerHTML = `<span>⭐ TMDB</span> <span>${tmdbScore}</span>${votes}`;
        ratingsEl.appendChild(pill);
    }

    _appendExternalRatings(data.ratings || {}, links);
}

function _setSyncInfo(localItem) {
    const syncEl = document.getElementById('media-detail-sync-info');
    if (!syncEl) return;
    if (!localItem || !localItem.watched_at) { syncEl.innerHTML = ''; syncEl.classList.add('hidden'); return; }

    const dateStr = new Date(localItem.watched_at).toLocaleDateString(state.activeLang, { day: 'numeric', month: 'long', year: 'numeric' });
    const timeStr = new Date(localItem.watched_at).toLocaleTimeString(state.activeLang, { hour: '2-digit', minute: '2-digit' });

    const origin = localItem.origin || localItem.source || '';
    const srcBadge = origin === 'plex'
        ? '<span class="sync-source-tag sync-source-plex">Plex</span>'
        : origin === 'kodi'
            ? '<span class="sync-source-tag sync-source-kodi">Kodi</span>'
            : '';

    const watchedTpl = state.currentLangData.sync_watched_on || "Watched on {date} at {time}";
    const viaWord = state.currentLangData.sync_via || "via";
    const watchedText = watchedTpl.replace('{date}', dateStr).replace('{time}', timeStr);
    const viaPart = srcBadge ? ` ${viaWord}&nbsp;${srcBadge}` : '';
    syncEl.innerHTML = `<span>👁️ ${watchedText}${viaPart}</span>`;
    syncEl.classList.remove('hidden');
}

async function _setSyncInfoForEpisode(showTmdbId, season, episode, localItem) {
    const syncEl = document.getElementById('media-detail-sync-info');
    if (!syncEl) return;
    syncEl.innerHTML = '';
    syncEl.classList.add('hidden');
    try {
        const res = await apiFetch(`/api/history/watch_date?media_type=episode&show_tmdb_id=${showTmdbId}&season=${season}&episode=${episode}`);
        if (!res.ok) {
            _setSyncInfo(localItem);
            return;
        }
        const d = await res.json();
        if (d && d.watched_at) {
            const fakeItem = { watched_at: d.watched_at, origin: d.origin || (localItem && localItem.origin) || '' };
            _setSyncInfo(fakeItem);
        }
    } catch (e) {
        _setSyncInfo(localItem);
    }
}

function _setOverview(text) {
    const el = document.getElementById('media-detail-overview');
    if (el) el.textContent = text || '';
}

function _setCreators(creators, label) {
    const section = document.getElementById('media-detail-creators-section');
    const labelEl = document.getElementById('media-detail-creators-label');
    const textEl = document.getElementById('media-detail-creators');
    if (!section || !textEl) return;
    if (creators && creators.length > 0) {
        if (labelEl) labelEl.textContent = label || (state.currentLangData.media_detail_created_by || 'Created by');
        textEl.textContent = creators.join(', ');
        section.classList.remove('hidden');
    } else {
        section.classList.add('hidden');
    }
}

function _renderSeasonsButton(showTmdbId, data, localItem, hideListSection = true) {
    const btnArea = document.getElementById('media-detail-seasons-btn-area');
    if (!btnArea) return;
    btnArea.classList.remove('hidden');
    btnArea.innerHTML = '';
    const btn = document.createElement('button');
    btn.className = 'media-seasons-btn';
    btn.innerHTML = '📺 ' + (state.currentLangData.media_detail_btn_seasons || 'View seasons ({count})').replace('{count}', data.number_of_seasons || '?');
    btn.addEventListener('click', () => openSeasonsView(showTmdbId, data.title, localItem, data.backdrop_path));
    btnArea.appendChild(btn);
    if (hideListSection) {
        const seasonsSection = document.getElementById('media-detail-seasons-section');
        if (seasonsSection) seasonsSection.classList.add('hidden');
    }
}

function _hideSeasonsSection() {
    const s = document.getElementById('media-detail-seasons-section');
    if (s) s.classList.add('hidden');
    const b = document.getElementById('media-detail-seasons-btn-area');
    if (b) b.classList.add('hidden');
}

function _resolveLocalPath(p, type) {
    if (!p) return null;
    if (p.startsWith('http') || p.startsWith('/')) return p;
    return `/cache/${type}/${p}`;
}

