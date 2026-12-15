// ==UserScript==
// @name         Multi-Site Turnstile Harvester & Cookie Sync — HYBRID v5.2 (7 Sites / 8 Tokens)
// @namespace    http://tampermonkey.net/
// @version      5.2
// @description  Giải Turnstile + tích sẵn 8 Token/site & đồng bộ Cookie/API về Bot Python (:5000) cho RR88, XX88, GG88, MM88, B33, E39, V79
// @author       You
// @match        https://rr88live01.com/*
// @match        https://*.rr88live01.com/*
// @match        https://rr88live02.com/*
// @match        https://*.rr88live02.com/*
// @match        https://liverr88.net/*
// @match        https://*.liverr88.net/*
// @match        https://rr88live.live/*
// @match        https://*.rr88live.live/*
// @match        https://xx88code.com/*
// @match        https://*.xx88code.com/*
// @match        https://gg88live.tv/*
// @match        https://*.gg88live.tv/*
// @match        https://livemm88.net/*
// @match        https://*.livemm88.net/*
// @match        https://mm88live.live/*
// @match        https://*.mm88live.live/*
// @match        https://b33code.net/*
// @match        https://*.b33code.net/*
// @match        https://e39code.com/*
// @match        https://*.e39code.com/*
// @match        https://v79code.com/*
// @match        https://*.v79code.com/*
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      localhost
// @connect      127.0.0.1
// @run-at       document-idle
// ==/UserScript==

(function () {
    'use strict';

    if (window.top !== window.self) return;
    if (window.__MULTI_SITE_HYBRID_V5__) return;
    window.__MULTI_SITE_HYBRID_V5__ = true;

    const BOT_URL = 'http://127.0.0.1:5000';
    const TAB_ID = Math.random().toString(36).slice(2, 10);
    const POLL_TOKEN_MS = 200;
    const POOL_FULL_SLEEP_MS = 2500;
    const QUOTA_DONE_SLEEP_MS = 15000;
    const DISABLED_SITE_SLEEP_MS = 30000;
    const RESET_COOLDOWN_MS = 900;
    const OFFLINE_RETRY_MS = 1500;
    const DEBUG = false;

    const SITE_MAP = [
        { match: /(^|\.)(rr88live01\.com|rr88live02\.com|liverr88\.net|rr88live\.live)$/i, domain: 'rr88live02.com', tag: 'RR88' },
        { match: /(^|\.)xx88code\.com$/i, domain: 'xx88code.com', tag: 'XX88' },
        { match: /(^|\.)gg88live\.tv$/i, domain: 'gg88live.tv', tag: 'GG88' },
        { match: /(^|\.)(livemm88\.net|mm88live\.live)$/i, domain: 'livemm88.net', tag: 'MM88' },
        { match: /(^|\.)b33code\.net$/i, domain: 'b33code.net', tag: 'B33' },
        { match: /(^|\.)e39code\.com$/i, domain: 'e39code.com', tag: 'E39' },
        { match: /(^|\.)v79code\.com$/i, domain: 'v79code.com', tag: 'V79' },
    ];

    function resolveSiteInfo() {
        const host = (location.hostname || '').toLowerCase().replace(/^www\./, '');
        for (const item of SITE_MAP) {
            if (item.match.test(host)) return item;
        }
        return { domain: host, tag: host.split('.')[0].toUpperCase() || 'SITE' };
    }

    const SITE = resolveSiteInfo();
    const log = (...a) => DEBUG && console.log(`[HYBRID-v5.1|${SITE.tag}]`, ...a);
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const pageWin = (typeof unsafeWindow !== 'undefined' && unsafeWindow) ? unsafeWindow : window;

    let paused = false;
    let lastSentToken = '';
    let lastResetAt = 0;
    let harvestedCount = 0;

    function httpGet(url, timeoutMs = 3000) {
        return new Promise((resolve, reject) => {
            GM_xmlhttpRequest({
                method: 'GET',
                url,
                timeout: timeoutMs,
                onload: r => {
                    if (r.status < 200 || r.status >= 300) return reject(new Error(`HTTP ${r.status}`));
                    try { resolve(JSON.parse(r.responseText)); } catch { reject(new Error('bad json')); }
                },
                onerror: () => reject(new Error('network')),
                ontimeout: () => reject(new Error('timeout')),
            });
        });
    }

    function httpPost(url, body, timeoutMs = 3000) {
        return new Promise((resolve, reject) => {
            GM_xmlhttpRequest({
                method: 'POST',
                url,
                headers: { 'Content-Type': 'application/json' },
                data: JSON.stringify(body),
                timeout: timeoutMs,
                onload: r => {
                    if (r.status < 200 || r.status >= 300) return reject(new Error(`HTTP ${r.status}`));
                    try { resolve(JSON.parse(r.responseText)); } catch { resolve({ ok: true }); }
                },
                onerror: () => reject(new Error('network')),
                ontimeout: () => reject(new Error('timeout')),
            });
        });
    }

    function looksLikeCodeEndpoint(url) {
        if (typeof url !== 'string' || !/^https?:\/\//i.test(url)) return false;
        if (/challenges\.cloudflare\.com|turnstile|cdn-cgi|google-analytics|googletagmanager|facebook|tiktok|sentry/i.test(url)) {
            return false;
        }
        return /(use-code|giftcode|redeem|claim|promo|check-code|apply-code|\/codes?\/)/i.test(url);
    }

    function detectAndSyncApiRequest(url, headersObj, bodyRaw) {
        if (!looksLikeCodeEndpoint(url)) return;
        let parsed = null;
        let contentType = 'json';
        try {
            if (typeof bodyRaw === 'string' && bodyRaw.trim()) {
                if (bodyRaw.trim().startsWith('{')) {
                    parsed = JSON.parse(bodyRaw);
                    contentType = 'json';
                } else if (bodyRaw.includes('=')) {
                    const params = new URLSearchParams(bodyRaw);
                    const obj = {};
                    params.forEach((v, k) => { obj[k] = v; });
                    if (Object.keys(obj).length) {
                        parsed = obj;
                        contentType = 'form';
                    }
                }
            }
        } catch { /* ignore */ }

        const payload = {
            domain: SITE.domain,
            origin: location.origin,
            referer: location.href,
            url,
            content_type: contentType,
            headers: {},
        };
        if (headersObj && typeof headersObj === 'object') {
            for (const [k, v] of Object.entries(headersObj)) {
                if (typeof v === 'string') payload.headers[k] = v;
            }
        }
        if (parsed && typeof parsed === 'object') {
            const extra = {};
            for (const [k, v] of Object.entries(parsed)) {
                const kl = k.toLowerCase();
                if (kl.includes('user') || kl.includes('account')) payload.field_user = k;
                else if (kl === 'code' || kl.includes('giftcode') || kl.includes('promo')) payload.field_code = k;
                else if (kl.includes('captcha') || kl.includes('turnstile') || kl.includes('token')) payload.field_token = k;
                else extra[k] = v;
            }
            if (Object.keys(extra).length) payload.extra_body = extra;
        }
        if (!payload.field_code) return;

        httpPost(`${BOT_URL}/api/api-config`, payload).then(() => {
            log('Đã đồng bộ API config sang Python:', payload.url);
        }).catch(() => {});
    }

    (function installApiSniffer() {
        try {
            if (pageWin.__MULTI_SITE_V5_SNIFFER__) return;
            pageWin.__MULTI_SITE_V5_SNIFFER__ = true;

            if (typeof pageWin.fetch === 'function') {
                const origFetch = pageWin.fetch.bind(pageWin);
                pageWin.fetch = function (input, init) {
                    try {
                        const url = typeof input === 'string' ? input : (input && input.url) || '';
                        const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
                        if (method === 'POST' && looksLikeCodeEndpoint(url)) {
                            const hdrs = {};
                            const rawH = init && init.headers;
                            if (rawH instanceof Headers) rawH.forEach((v, k) => { hdrs[k] = v; });
                            else if (rawH && typeof rawH === 'object') Object.assign(hdrs, rawH);
                            detectAndSyncApiRequest(url, hdrs, init && init.body);
                        }
                    } catch { /* ignore */ }
                    return origFetch(input, init);
                };
            }

            if (pageWin.XMLHttpRequest && pageWin.XMLHttpRequest.prototype) {
                const origOpen = pageWin.XMLHttpRequest.prototype.open;
                const origSetHdr = pageWin.XMLHttpRequest.prototype.setRequestHeader;
                const origSend = pageWin.XMLHttpRequest.prototype.send;
                pageWin.XMLHttpRequest.prototype.open = function (method, url) {
                    this.__v5_method = typeof method === 'string' ? method.toUpperCase() : 'GET';
                    this.__v5_url = typeof url === 'string' ? url : '';
                    this.__v5_hdrs = {};
                    return origOpen.apply(this, arguments);
                };
                pageWin.XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
                    if (this.__v5_hdrs) this.__v5_hdrs[k] = v;
                    return origSetHdr.apply(this, arguments);
                };
                pageWin.XMLHttpRequest.prototype.send = function (body) {
                    try {
                        if (this.__v5_method === 'POST' && this.__v5_url && looksLikeCodeEndpoint(this.__v5_url)) {
                            detectAndSyncApiRequest(this.__v5_url, this.__v5_hdrs, body);
                        }
                    } catch { /* ignore */ }
                    return origSend.apply(this, arguments);
                };
            }
        } catch (e) {
            log('Sniffer skip:', e);
        }
    })();

    function getFilledUsername() {
        const selectors = [
            '#enter-code-username', '#enter-code-account', '#enter-code-user',
            '#account-code', '#input-account', '#b33-account',
            '#username', '#user', '#account',
            'input[name="username"]', 'input[name="account"]',
            'input[autocomplete="username"]',
            'input[placeholder*="tài khoản" i]',
            'input[placeholder*="người dùng" i]',
            'input[placeholder*="đăng nhập" i]',
        ];
        for (const sel of selectors) {
            const el = document.querySelector(sel);
            if (el && el.value && el.value.trim().length >= 3) {
                return el.value.trim();
            }
        }
        return '';
    }

    function readTurnstileToken() {
        const inputs = document.querySelectorAll(
            '[name="cf-turnstile-response"], [data-cf-turnstile-response]'
        );
        for (let i = 0; i < inputs.length; i++) {
            const el = inputs[i];
            const val = String(el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || '').trim();
            if (val.length > 20) return val;
        }
        try {
            if (pageWin.turnstile && typeof pageWin.turnstile.getResponse === 'function') {
                const tok = String(pageWin.turnstile.getResponse() || '').trim();
                if (tok.length > 20) return tok;
            }
        } catch { /* ignore */ }
        return '';
    }

    function resetTurnstile() {
        const now = Date.now();
        if (now - lastResetAt < RESET_COOLDOWN_MS) return false;
        lastResetAt = now;

        document.querySelectorAll('[name="cf-turnstile-response"]').forEach(el => {
            try { el.value = ''; } catch { /* ignore */ }
        });

        try {
            if (pageWin.turnstile && typeof pageWin.turnstile.reset === 'function') {
                const containers = document.querySelectorAll('.cf-turnstile, [data-sitekey]');
                if (containers.length) {
                    containers.forEach(c => {
                        try { pageWin.turnstile.reset(c); } catch { /* ignore */ }
                    });
                } else {
                    pageWin.turnstile.reset();
                }
                return true;
            }
        } catch (e) {
            log('turnstile.reset err:', e);
        }
        return false;
    }

    // Compact draggable HUD
    const hud = document.createElement('div');
    hud.setAttribute('data-bot-hud', '1');
    hud.style.cssText = `
        position: fixed; top: 10px; right: 10px; z-index: 999999;
        padding: 6px 11px; border-radius: 7px; cursor: pointer;
        font-family: Consolas, monospace; font-size: 12px; font-weight: 700;
        color: #fff; background: #1e293b; border: 1px solid rgba(255,255,255,.18);
        box-shadow: 0 4px 12px rgba(0,0,0,.35); user-select: none;
    `;
    hud.title = 'Click: Tạm dừng / Chạy lại | Kéo giữ để di chuyển';

    let dragging = false;
    let moved = false;
    let startX = 0, startY = 0, origLeft = 0, origTop = 0;

    hud.addEventListener('mousedown', (e) => {
        dragging = true;
        moved = false;
        startX = e.clientX;
        startY = e.clientY;
        const rect = hud.getBoundingClientRect();
        origLeft = rect.left;
        origTop = rect.top;
    });
    window.addEventListener('mousemove', (e) => {
        if (!dragging) return;
        const dx = e.clientX - startX;
        const dy = e.clientY - startY;
        if (Math.abs(dx) > 4 || Math.abs(dy) > 4) moved = true;
        if (moved) {
            hud.style.right = 'auto';
            hud.style.left = Math.max(0, origLeft + dx) + 'px';
            hud.style.top = Math.max(0, origTop + dy) + 'px';
        }
    });
    window.addEventListener('mouseup', () => { dragging = false; });

    hud.addEventListener('click', () => {
        if (moved) return;
        paused = !paused;
        setHud(
            paused ? `⏸️ [${SITE.tag}] Tạm dừng` : `▶️ [${SITE.tag}] Đang chạy lại...`,
            paused ? '#64748b' : '#0ea5e9'
        );
    });
    (document.body || document.documentElement).appendChild(hud);

    function setHud(text, bg = '#16a34a', visible = true) {
        hud.style.display = visible ? 'block' : 'none';
        hud.textContent = text;
        hud.style.background = bg;
    }

    async function harvestLoop() {
        setHud(`🔌 [${SITE.tag}] Kết nối :5000...`, '#0284c7');
        const statusUrl = `${BOT_URL}/api/pool-status?domain=${encodeURIComponent(SITE.domain)}`;

        while (true) {
            if (paused) {
                await sleep(300);
                continue;
            }

            try {
                let st;
                try {
                    st = await httpGet(statusUrl, 2500);
                } catch {
                    setHud(`🔴 [${SITE.tag}] Mất kết nối Python :5000`, '#dc2626');
                    await sleep(OFFLINE_RETRY_MS);
                    continue;
                }

                if (st.harvest_enabled === false) {
                    if (st.pause_reason === 'quota_exhausted') {
                        setHud(`✅ [${SITE.tag}] HẾT SUẤT HÔM NAY — nghỉ đào`, '#0f766e');
                        await sleep(QUOTA_DONE_SLEEP_MS);
                    } else {
                        setHud(`⚪ [${SITE.tag}] Tắt HybridV5 — nghỉ đào`, '#475569', false);
                        await sleep(DISABLED_SITE_SLEEP_MS);
                    }
                    continue;
                }

                if (!st.need_more) {
                    const apiBadge = st.api_ready ? 'API✓' : 'API?';
                    setHud(
                        `🟢 [${SITE.tag}] ĐẦY [${st.pool_size}/${st.target_size}] | ${apiBadge} | +${harvestedCount}`,
                        '#15803d'
                    );
                    await sleep(POOL_FULL_SLEEP_MS);
                    continue;
                }

                let token = readTurnstileToken();
                if (!token || token === lastSentToken) {
                    setHud(`🛡️ [${SITE.tag}] Giải Turnstile... [${st.pool_size}/${st.target_size}]`, '#4f46e5');
                    if (token && token === lastSentToken && Date.now() - lastResetAt > 1500) {
                        resetTurnstile();
                    }
                    // Chờ tối đa 1.5s ngay trên trình duyệt để bắt token, tránh spam 5 GET /api/pool-status mỗi giây
                    const waitUntil = Date.now() + 1500;
                    while (Date.now() < waitUntil && !paused) {
                        await sleep(POLL_TOKEN_MS);
                        token = readTurnstileToken();
                        if (token && token !== lastSentToken) break;
                    }
                    if (!token || token === lastSentToken) {
                        continue;
                    }
                }

                const resp = await httpPost(`${BOT_URL}/api/harvest`, {
                    domain: SITE.domain,
                    token,
                    cookie: document.cookie || '',
                    ua: navigator.userAgent || '',
                    origin: location.origin,
                    referer: location.href,
                    user: getFilledUsername(),
                    tab_id: TAB_ID,
                }, 3000);

                lastSentToken = token;
                if (resp && resp.accepted) {
                    harvestedCount++;
                }

                const ps = resp ? resp.pool_size : st.pool_size;
                const tgt = resp ? resp.target_size : st.target_size;

                if (resp && resp.need_more) {
                    setHud(`⚡ [${SITE.tag}] Nạp OK [${ps}/${tgt}] | +${harvestedCount}`, '#0ea5e9');
                    await sleep(250);
                    resetTurnstile();
                } else {
                    const apiBadge = (resp && resp.api_ready) ? 'API✓' : 'API?';
                    setHud(`🟢 [${SITE.tag}] ĐẦY [${ps}/${tgt}] | ${apiBadge} | +${harvestedCount}`, '#15803d');
                    await sleep(POOL_FULL_SLEEP_MS);
                }
            } catch (e) {
                log('Harvest loop err:', e);
                await sleep(500);
            }
        }
    }

    log('HYBRID v5.2 ready ->', BOT_URL, 'domain=', SITE.domain, 'tab=', TAB_ID);
    harvestLoop();
})();
