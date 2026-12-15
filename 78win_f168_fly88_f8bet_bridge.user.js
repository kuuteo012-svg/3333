// ==UserScript==
// @name         78WIN / F168 / FLY88 / F8BET — AutoBot Tampermonkey Bridge v2.0 (4 Sites Chung 1 Script)
// @namespace    http://tampermonkey.net/
// @version      2.0
// @description  Gom chung 4 trang (code78k.online, f168km.info, fly88code.com, f8bet9.co): nhận mã từ AutoBot (:1942) theo từng tài khoản, chống trùng 2 tầng, tự nhập mã + tài khoản, nhấn Kiểm tra và tự click Xác thực/Xác nhận ngay khi mở khóa.
// @author       AutoBot
// @match        https://code78k.online/*
// @match        https://*.code78k.online/*
// @match        https://f168km.info/*
// @match        https://*.f168km.info/*
// @match        https://fly88code.com/*
// @match        https://*.fly88code.com/*
// @match        https://f8bet9.co/*
// @match        https://*.f8bet9.co/*
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_addValueChangeListener
// @grant        unsafeWindow
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

(function () {
    'use strict';

    if (window.top !== window.self) return;
    if (window.__AUTOBOT_MULTI_BRIDGE_V2__) return;
    window.__AUTOBOT_MULTI_BRIDGE_V2__ = true;

    // ── CẤU HÌNH CẦU NỐI PYTHON (khớp .env) ────────────────────────────────
    const BRIDGE_URL = 'http://127.0.0.1:1942';
    const BRIDGE_KEY = '1dc7eacfb6f4e64c95c7740bc5f6ff87a7af0c056755d1d8';
    const POLL_WAIT_MS = 8000;
    const VERIFY_UNLOCK_TIMEOUT_MS = 90000;
    const RESULT_WAIT_TIMEOUT_MS = 12000;
    const SEEN_TTL_MS = 24 * 60 * 60 * 1000;
    const DEBUG = false;

    // ── HỒ SƠ DOM RIÊNG TỪNG SITE TRONG CÙNG 1 SCRIPT ──────────────────────
    const SITE_CONFIGS = [
        {
            match: /(^|\.)code78k\.online$/i,
            domain: 'code78k.online',
            tag: '78WIN',
            accounts: ['okletgo12', 'dad123'],
            codeSelectors: ['#promo-code', 'input[placeholder*="Nhập code" i]'],
            accountSelectors: ['#account-name', 'input[placeholder*="Nhập tài khoản" i]'],
            checkImgSelectors: ['img.submit-btn-78win', 'img[alt="Kiểm tra"]', 'img[alt*="Kiểm tra" i]'],
            checkBtnRegex: /^(kiểm tra|kiem tra)$/i,
            verifyBtnRegex: /^(xác thực|xac thuc|verify)$/i,
        },
        {
            match: /(^|\.)f168km\.info$/i,
            domain: 'f168km.info',
            tag: 'F168',
            accounts: ['hugolan0123', 'kuuteo0123', 'ola12'],
            codeSelectors: ['#promo-code', 'input[placeholder*="Nhập mã CODE" i]'],
            accountSelectors: ['#account-code', 'input[placeholder*="Nhập tài khoản" i]'],
            checkImgSelectors: [],
            checkBtnRegex: /^(kiểm tra ngay|kiem tra ngay|kiểm tra|kiem tra)$/i,
            verifyBtnRegex: /^(xác nhận|xac nhan|xác thực|xac thuc|verify)$/i,
        },
        {
            match: /(^|\.)fly88code\.com$/i,
            domain: 'fly88code.com',
            tag: 'FLY88',
            accounts: ['kaoboy012', 'conve99sau'],
            codeSelectors: ['#promo-code', 'input[placeholder*="Nhập mã CODE" i]'],
            accountSelectors: ['#account-code', 'input[placeholder*="Nhập tài khoản" i]'],
            checkImgSelectors: [],
            checkBtnRegex: /^(kiểm tra ngay|kiem tra ngay|kiểm tra|kiem tra)$/i,
            verifyBtnRegex: /^(xác nhận|xac nhan|xác thực|xac thuc|verify)$/i,
        },
        {
            match: /(^|\.)f8bet9\.co$/i,
            domain: 'f8bet9.co',
            tag: 'F8BET',
            accounts: ['kaoboy012', 'conve99sau'],
            codeSelectors: ['#promo-code', 'input[placeholder*="nhập mã CODE" i]'],
            accountSelectors: ['#account-code', 'input[placeholder*="nhập tài khoản" i]'],
            checkImgSelectors: ['img[alt="Kiểm tra code"]', 'img[src*="button-f8bet"]', 'img[alt*="Kiểm tra" i]'],
            checkBtnRegex: /^(kiểm tra code|kiem tra code|kiểm tra ngay|kiểm tra)$/i,
            verifyBtnRegex: /^(xác thực|xac thuc|xác nhận|xac nhan|verify)$/i,
        },
    ];

    function resolveSite() {
        const host = (location.hostname || '').toLowerCase().replace(/^www\./, '');
        for (const cfg of SITE_CONFIGS) {
            if (cfg.match.test(host)) return cfg;
        }
        return null;
    }

    const SITE = resolveSite();
    if (!SITE) return;

    const CLIENT_ID = `tm_${SITE.tag.toLowerCase()}_${Math.random().toString(36).slice(2, 10)}`;
    const ACC_KEY = `tm_multi_acc_${SITE.domain}`;
    const SEEN_KEY = `tm_multi_seen_${SITE.domain}`;
    const pageWin = (typeof unsafeWindow !== 'undefined' && unsafeWindow) ? unsafeWindow : window;
    const log = (...a) => DEBUG && console.log(`[${SITE.tag}-TM]`, ...a);
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

    // ── NHẬN DIỆN TÀI KHOẢN RIÊNG TỪNG TAB / PROFILE CHROME ───────────────
    function detectInitialAccount() {
        try {
            const hash = String(location.hash || '');
            const m = hash.match(/tm_acc=([A-Za-z0-9_.-]+)/i);
            if (m && m[1]) {
                const acc = m[1].trim();
                try { sessionStorage.setItem(ACC_KEY, acc); } catch { /* ignore */ }
                GM_setValue(ACC_KEY, acc);
                try {
                    history.replaceState(null, '', location.pathname + location.search);
                } catch { /* ignore */ }
                return acc;
            }
        } catch { /* ignore */ }

        try {
            const tabSaved = String(sessionStorage.getItem(ACC_KEY) || '').trim();
            if (tabSaved) return tabSaved;
        } catch { /* ignore */ }

        const saved = String(GM_getValue(ACC_KEY, '') || '').trim();
        if (saved) return saved;

        for (const sel of SITE.accountSelectors) {
            const el = document.querySelector(sel);
            if (el && el.value && el.value.trim().length >= 3) {
                const v = el.value.trim();
                GM_setValue(ACC_KEY, v);
                return v;
            }
        }
        const fallback = SITE.accounts[0] || '';
        if (fallback) GM_setValue(ACC_KEY, fallback);
        return fallback;
    }

    let currentAccount = detectInitialAccount();
    let paused = false;
    let busy = false;
    let totalDone = 0;

    // ── GẮN THẺ TIÊU ĐỀ CỬA SỔ ĐỂ PYTHON XẾP 2 CỬA SỔ CHROME SÁT NHAU ────
    function syncWindowTitleTag() {
        const tag = `[${SITE.tag}:${currentAccount}]`;
        const cleanTitle = String(document.title || SITE.tag)
            .replace(/\[(?:78WIN|F168|FLY88|F8BET):[^\]]+\]\s*/gi, '')
            .trim();
        if (!String(document.title || '').includes(tag)) {
            document.title = `${tag} ${cleanTitle || SITE.tag}`;
        }
    }
    syncWindowTitleTag();
    setInterval(syncWindowTitleTag, 1500);

    // ── CHỐNG TRÙNG 2 TẦNG (THEO TỪNG SITE) ────────────────────────────────
    const localInflightCodes = new Set();

    function loadSeenMap() {
        let map = {};
        try {
            const raw = GM_getValue(SEEN_KEY, '{}');
            map = typeof raw === 'string' ? JSON.parse(raw || '{}') : (raw || {});
        } catch {
            map = {};
        }
        const now = Date.now();
        let changed = false;
        for (const [k, ts] of Object.entries(map)) {
            if (!ts || (now - Number(ts)) > SEEN_TTL_MS) {
                delete map[k];
                changed = true;
            }
        }
        if (changed) {
            try { GM_setValue(SEEN_KEY, JSON.stringify(map)); } catch { /* ignore */ }
        }
        return map;
    }

    function isCodeDuplicate(code) {
        const key = String(code || '').trim().toUpperCase();
        if (!key) return true;
        if (localInflightCodes.has(key)) return true;
        const map = loadSeenMap();
        return Boolean(map[key]);
    }

    function markCodeSeen(code) {
        const key = String(code || '').trim().toUpperCase();
        if (!key) return;
        localInflightCodes.add(key);
        const map = loadSeenMap();
        map[key] = Date.now();
        try { GM_setValue(SEEN_KEY, JSON.stringify(map)); } catch { /* ignore */ }
    }

    function unmarkCodeSeen(code) {
        const key = String(code || '').trim().toUpperCase();
        if (!key) return;
        localInflightCodes.delete(key);
        const map = loadSeenMap();
        if (map[key]) {
            delete map[key];
            try { GM_setValue(SEEN_KEY, JSON.stringify(map)); } catch { /* ignore */ }
        }
    }

    if (typeof GM_addValueChangeListener === 'function') {
        try { GM_addValueChangeListener(SEEN_KEY, () => {}); } catch { /* ignore */ }
    }

    // ── BẮT PHẢN HỒI API THẬT CỦA TRANG (FETCH & XHR SNIFFER) ──────────────
    let apiWaiter = null;

    function looksLikeRedeemEndpoint(url) {
        if (typeof url !== 'string' || !url) return false;
        if (/127\.0\.0\.1|localhost|captcha|turnstile|cloudflare|analytics|google|sentry/i.test(url)) {
            return false;
        }
        return /(code|promo|gift|redeem|claim|verify|check|reward|submit|use-code)/i.test(url);
    }

    function notifyApiResponse(status, text, url) {
        if (!apiWaiter) return;
        if (!text && status < 200) return;
        const resolver = apiWaiter;
        apiWaiter = null;
        resolver({ status: Number(status || 0), text: String(text || ''), url: String(url || '') });
    }

    function armApiResponseWaiter() {
        let resolveFn = null;
        const promise = new Promise((resolve) => { resolveFn = resolve; });
        apiWaiter = resolveFn;
        return {
            promise,
            cancel() {
                if (apiWaiter === resolveFn) apiWaiter = null;
            },
        };
    }

    (function installNetworkSniffer() {
        try {
            if (pageWin.__AUTOBOT_MULTI_V2_SNIFFER__) return;
            pageWin.__AUTOBOT_MULTI_V2_SNIFFER__ = true;

            if (typeof pageWin.fetch === 'function') {
                const origFetch = pageWin.fetch.bind(pageWin);
                pageWin.fetch = function (input, init) {
                    const url = typeof input === 'string' ? input : (input && input.url) || '';
                    const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
                    const p = origFetch(input, init);
                    if (method === 'POST' && looksLikeRedeemEndpoint(url)) {
                        p.then((res) => {
                            try {
                                const cloned = res.clone();
                                cloned.text().then((txt) => {
                                    notifyApiResponse(res.status, txt, url);
                                }).catch(() => {});
                            } catch { /* ignore */ }
                        }).catch(() => {});
                    }
                    return p;
                };
            }

            if (pageWin.XMLHttpRequest && pageWin.XMLHttpRequest.prototype) {
                const origOpen = pageWin.XMLHttpRequest.prototype.open;
                const origSend = pageWin.XMLHttpRequest.prototype.send;
                pageWin.XMLHttpRequest.prototype.open = function (method, url) {
                    this.__tm_m_method = typeof method === 'string' ? method.toUpperCase() : 'GET';
                    this.__tm_m_url = typeof url === 'string' ? url : '';
                    return origOpen.apply(this, arguments);
                };
                pageWin.XMLHttpRequest.prototype.send = function () {
                    if (this.__tm_m_method === 'POST' && looksLikeRedeemEndpoint(this.__tm_m_url)) {
                        this.addEventListener('load', () => {
                            try {
                                notifyApiResponse(this.status, this.responseText, this.__tm_m_url);
                            } catch { /* ignore */ }
                        });
                    }
                    return origSend.apply(this, arguments);
                };
            }
        } catch (e) {
            log('sniffer err:', e);
        }
    })();

    // ── HTTP BRIDGE CALLS (:1942) ──────────────────────────────────────────
    function bridgeGet(path, timeoutMs = 12000) {
        return new Promise((resolve, reject) => {
            GM_xmlhttpRequest({
                method: 'GET',
                url: `${BRIDGE_URL}${path}`,
                headers: { 'X-AutoBot-Key': BRIDGE_KEY, 'Cache-Control': 'no-store' },
                timeout: timeoutMs,
                onload: (r) => {
                    if (r.status === 204) return resolve(null);
                    if (r.status < 200 || r.status >= 300) return reject(new Error(`HTTP ${r.status}`));
                    try { resolve(JSON.parse(r.responseText)); } catch { resolve(null); }
                },
                onerror: () => reject(new Error('network')),
                ontimeout: () => reject(new Error('timeout')),
            });
        });
    }

    function bridgePost(path, payload, timeoutMs = 5000) {
        return new Promise((resolve, reject) => {
            GM_xmlhttpRequest({
                method: 'POST',
                url: `${BRIDGE_URL}${path}`,
                headers: {
                    'Content-Type': 'application/json',
                    'X-AutoBot-Key': BRIDGE_KEY,
                },
                data: JSON.stringify(payload || {}),
                timeout: timeoutMs,
                onload: (r) => {
                    if (r.status < 200 || r.status >= 300) return reject(new Error(`HTTP ${r.status}`));
                    try { resolve(JSON.parse(r.responseText)); } catch { resolve({ ok: true }); }
                },
                onerror: () => reject(new Error('network')),
                ontimeout: () => reject(new Error('timeout')),
            });
        });
    }

    // ── DOM HELPERS CHUNG CHO 4 SITE ───────────────────────────────────────
    function isVisible(el) {
        if (!el || !el.isConnected) return false;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    }

    function setNativeInputValue(el, value) {
        const proto = el.tagName === 'TEXTAREA'
            ? window.HTMLTextAreaElement.prototype
            : window.HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        el.focus();
        if (setter) {
            setter.call(el, '');
            setter.call(el, value);
        } else {
            el.value = value;
        }
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function findFirstVisible(selectors) {
        for (const sel of selectors) {
            let el = null;
            try { el = document.querySelector(sel); } catch { continue; }
            if (el && isVisible(el)) return el;
        }
        return null;
    }

    function findCodeInput() {
        return findFirstVisible(SITE.codeSelectors) || findFirstVisible(['#promo-code', 'input[placeholder*="code" i]']);
    }

    function findAccountInput() {
        return findFirstVisible(SITE.accountSelectors) || findFirstVisible(['#account-code', '#account-name', 'input[placeholder*="tài khoản" i]']);
    }

    function findCheckButton() {
        for (const imgSel of SITE.checkImgSelectors) {
            const img = document.querySelector(imgSel);
            if (img && isVisible(img)) {
                return img.closest('button, [role="button"], a') || img;
            }
        }
        const btns = [...document.querySelectorAll('button, [role="button"]')];
        for (const b of btns) {
            if (!isVisible(b)) continue;
            const txt = (b.innerText || b.textContent || '').replace(/\s+/g, ' ').trim();
            if (SITE.checkBtnRegex.test(txt)) return b;
        }
        return btns.find((b) => isVisible(b) && /kiểm tra|kiem tra/i.test((b.innerText || b.textContent || '').trim())) || null;
    }

    function findVerifyButton() {
        const btns = [...document.querySelectorAll('button[type="button"], button, [role="button"]')];
        for (let i = btns.length - 1; i >= 0; i--) {
            const b = btns[i];
            if (!isVisible(b)) continue;
            const txt = (b.innerText || b.textContent || '').replace(/\s+/g, ' ').trim();
            if (SITE.verifyBtnRegex.test(txt)) {
                return b;
            }
        }
        return null;
    }

    function findCaptchaInput(verifyBtn) {
        const sels = [
            'input[placeholder*="captcha" i]',
            'input[placeholder*="mã xác thực" i]',
            'input[placeholder*="ma xac thuc" i]',
            'input[placeholder*="mã xác nhận" i]',
        ];
        const direct = findFirstVisible(sels);
        if (direct) return direct;
        if (verifyBtn) {
            const modal = verifyBtn.closest('[role="dialog"], [role="alertdialog"], .fixed, .modal') || verifyBtn.parentElement?.parentElement;
            if (modal) {
                const inps = [...modal.querySelectorAll('input[type="text"], input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])')];
                for (const inp of inps) {
                    if (inp.id === 'promo-code' || inp.id === 'account-code' || inp.id === 'account-name') continue;
                    if (isVisible(inp)) return inp;
                }
            }
        }
        return null;
    }

    function isVerifyButtonUnlocked(btn) {
        if (!btn || !isVisible(btn)) return false;
        if (btn.disabled) return false;
        if (btn.getAttribute('aria-disabled') === 'true') return false;
        const opacity = parseFloat(getComputedStyle(btn).opacity || '1');
        if (!Number.isNaN(opacity) && opacity < 0.80) return false;
        const capInput = findCaptchaInput(btn);
        if (capInput && String(capInput.value || '').trim().length < 2) {
            return false;
        }
        return true;
    }

    function humanClick(el) {
        if (!el) return false;
        try {
            el.focus && el.focus();
            const opts = { bubbles: true, cancelable: true, view: window };
            el.dispatchEvent(new PointerEvent('pointerdown', opts));
            el.dispatchEvent(new MouseEvent('mousedown', opts));
            el.dispatchEvent(new PointerEvent('pointerup', opts));
            el.dispatchEvent(new MouseEvent('mouseup', opts));
            el.click();
            return true;
        } catch {
            try { el.click(); return true; } catch { return false; }
        }
    }

    function dismissOldResultPopups() {
        const closeWords = /^(đóng|dong|ok|tiếp tục|tiep tuc|close|thử lại|thu lai|đồng ý|dong y|hủy|huy)$/i;
        const dialogs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"], .swal2-container, .modal, .fixed')];
        for (const dlg of dialogs) {
            if (!isVisible(dlg)) continue;
            if (dlg.querySelector('#promo-code, #account-code, #account-name')) continue;
            const btns = [...dlg.querySelectorAll('button, [role="button"]')];
            for (const b of btns) {
                if (!isVisible(b)) continue;
                const t = (b.innerText || b.textContent || '').trim();
                if (closeWords.test(t) && !SITE.verifyBtnRegex.test(t)) {
                    humanClick(b);
                }
            }
        }
    }

    function readVisibleResultText(beforeSnapshot) {
        const selectors = [
            '.swal2-html-container', '.swal2-title', '.swal2-popup',
            '[role="alertdialog"]', '[role="alert"]', '[role="status"]',
            '.Toastify__toast-body', '[data-sonner-toast]', '.ant-message-notice-content',
            '.text-red-600', '.text-red-500', '.text-green-600', '.text-green-500',
            '.fixed p', '.modal p',
        ];
        const skipRe = /^(mã xác thực|nhập đúng mã trong ảnh\.?|làm mới ảnh|hủy|xác thực|xác nhận|gợi ý:.*|đang xử lý.*|vui lòng đợi.*)$/i;
        const decisiveRe = /(thành công|thanh cong|cộng|điểm|diem|không hợp lệ|khong hop le|không đúng|khong dung|không tồn tại|khong ton tai|đã sử dụng|da su dung|hết hạn|het han|đạt giới hạn|dat gioi han|captcha|xác thực không đúng|thất bại|that bai|lỗi|loi|success|invalid|used|expired)/i;

        for (const sel of selectors) {
            let els = [];
            try { els = [...document.querySelectorAll(sel)]; } catch { continue; }
            for (const el of els) {
                if (!isVisible(el)) continue;
                const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
                if (txt.length < 4 || skipRe.test(txt)) continue;
                if (beforeSnapshot && beforeSnapshot.includes(txt)) continue;
                if (decisiveRe.test(txt)) return txt;
            }
        }
        return '';
    }

    function isCaptchaWrongText(text) {
        const low = String(text || '').toLowerCase();
        return /(captcha|mã xác thực|ma xac thuc|xác minh|xac minh)/.test(low)
            && /(sai|không đúng|khong dung|không hợp lệ|khong hop le|hết hạn|het han|invalid|wrong|expired|thử lại|thu lai)/.test(low);
    }

    // ── ĐỢI NÚT XÁC THỰC / XÁC NHẬN MỞ KHÓA RỒI CLICK NGAY LẬP TỨC ────────
    function waitAndClickVerifyUnlocked(timeoutMs) {
        return new Promise((resolve) => {
            let finished = false;
            let focusedCaptchaOnce = false;
            const deadline = Date.now() + timeoutMs;

            const done = (ok, reason) => {
                if (finished) return;
                finished = true;
                try { observer.disconnect(); } catch { /* ignore */ }
                clearInterval(timer);
                resolve({ clicked: ok, reason });
            };

            const check = () => {
                if (finished) return;
                const vBtn = findVerifyButton();
                if (vBtn) {
                    if (!focusedCaptchaOnce) {
                        const capInput = findCaptchaInput(vBtn);
                        if (capInput && !capInput.value) {
                            focusedCaptchaOnce = true;
                            try { capInput.focus(); } catch { /* ignore */ }
                        }
                    }
                    if (isVerifyButtonUnlocked(vBtn)) {
                        humanClick(vBtn);
                        done(true, 'unlocked_clicked');
                        return;
                    }
                }
                if (Date.now() >= deadline) {
                    done(false, 'verify_unlock_timeout');
                }
            };

            const observer = new MutationObserver(check);
            try {
                observer.observe(document.body || document.documentElement, {
                    subtree: true,
                    childList: true,
                    attributes: true,
                    attributeFilter: ['disabled', 'aria-disabled', 'class', 'style', 'value'],
                });
            } catch { /* ignore */ }
            const timer = setInterval(check, 35);
            check();
        });
    }

    // ── HUD GỌN KÉO THẢ ĐƯỢC ───────────────────────────────────────────────
    const hud = document.createElement('div');
    hud.style.cssText = `
        position: fixed; top: 8px; right: 8px; z-index: 2147483647;
        padding: 6px 10px; border-radius: 8px; cursor: pointer;
        font-family: Consolas, monospace; font-size: 12px; font-weight: 700;
        color: #fff; background: #0f172a; border: 1px solid rgba(255,255,255,.22);
        box-shadow: 0 4px 14px rgba(0,0,0,.35); user-select: none;
        display: flex; align-items: center; gap: 8px;
    `;
    hud.title = 'Click trái: Đổi tài khoản | Click phải: Tạm dừng / Chạy lại | Kéo để di chuyển';

    const hudText = document.createElement('span');
    hud.appendChild(hudText);

    function setHud(msg, bg = '#0284c7') {
        hudText.textContent = `[${SITE.tag} | ${currentAccount || '?'}] ${msg}`;
        hud.style.background = bg;
    }

    let dragging = false, moved = false, sx = 0, sy = 0, ol = 0, ot = 0;
    hud.addEventListener('mousedown', (e) => {
        if (e.button !== 0) return;
        dragging = true;
        moved = false;
        sx = e.clientX;
        sy = e.clientY;
        const r = hud.getBoundingClientRect();
        ol = r.left;
        ot = r.top;
    });
    window.addEventListener('mousemove', (e) => {
        if (!dragging) return;
        const dx = e.clientX - sx, dy = e.clientY - sy;
        if (Math.abs(dx) > 4 || Math.abs(dy) > 4) moved = true;
        if (moved) {
            hud.style.right = 'auto';
            hud.style.left = Math.max(0, ol + dx) + 'px';
            hud.style.top = Math.max(0, ot + dy) + 'px';
        }
    });
    window.addEventListener('mouseup', () => { dragging = false; });

    hud.addEventListener('click', () => {
        if (moved) return;
        const pool = SITE.accounts.length ? SITE.accounts : [currentAccount].filter(Boolean);
        if (!pool.length) return;
        const idx = pool.findIndex((a) => a.toLowerCase() === currentAccount.toLowerCase());
        const nextAcc = pool[(idx + 1) % pool.length];
        currentAccount = nextAcc;
        try { sessionStorage.setItem(ACC_KEY, currentAccount); } catch { /* ignore */ }
        GM_setValue(ACC_KEY, currentAccount);
        syncWindowTitleTag();
        const accInput = findAccountInput();
        if (accInput && !busy) setNativeInputValue(accInput, currentAccount);
        setHud('Đã đổi tài khoản', '#0284c7');
    });

    hud.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        paused = !paused;
        setHud(paused ? '⏸️ Tạm dừng' : '▶️ Chạy lại', paused ? '#64748b' : '#16a34a');
    });

    (document.body || document.documentElement).appendChild(hud);

    setTimeout(() => {
        const accEl = findAccountInput();
        if (accEl && !accEl.value && currentAccount) {
            setNativeInputValue(accEl, currentAccount);
        }
    }, 600);

    // ── XỬ LÝ 1 LỆNH NHẬP MÃ TỪ BOT PYTHON ─────────────────────────────────
    async function executeJob(job) {
        const jobId = String(job.id || '');
        const code = String(job.code || '').trim();
        const account = String(job.account || currentAccount).trim() || currentAccount;

        if (!code) {
            await bridgePost('/report', {
                id: jobId, event: 'not_sent', reason: 'empty_code',
                domain: SITE.domain, account, client: CLIENT_ID,
            }).catch(() => {});
            return;
        }

        if (isCodeDuplicate(code)) {
            setHud(`⏭️ Trùng ${code}`, '#475569');
            await bridgePost('/report', {
                id: jobId, event: 'result', evidence: 'duplicate_skip',
                domain: SITE.domain, account, client: CLIENT_ID,
            }).catch(() => {});
            return;
        }

        markCodeSeen(code);
        busy = true;
        try {
            bridgePost('/focus', {
                tag: `[${SITE.tag}:${account}]`,
                domain: SITE.domain,
                account,
            }).catch(() => {});
            dismissOldResultPopups();
            await sleep(40);

            const codeEl = findCodeInput();
            const accEl = findAccountInput();
            const checkBtn = findCheckButton();

            if (!codeEl || !accEl || !checkBtn) {
                unmarkCodeSeen(code);
                setHud('⚠️ Thiếu ô nhập / nút Kiểm tra', '#dc2626');
                await bridgePost('/report', {
                    id: jobId, event: 'not_sent', reason: 'missing_form_elements',
                    domain: SITE.domain, account, client: CLIENT_ID,
                }).catch(() => {});
                return;
            }

            setHud(`⌨️ Nhập ${code}...`, '#2563eb');
            setNativeInputValue(codeEl, code);
            setNativeInputValue(accEl, account);
            await sleep(30);

            if (String(codeEl.value || '').trim() !== code) {
                setNativeInputValue(codeEl, code);
            }
            if (String(accEl.value || '').trim().toLowerCase() !== account.toLowerCase()) {
                setNativeInputValue(accEl, account);
            }

            const beforeSnap = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : '';
            const earlyApi = armApiResponseWaiter();

            humanClick(checkBtn);
            setHud(`🛡️ Đợi mở khóa xác thực (${code})...`, '#7c3aed');

            const jobDeadline = Date.now() + VERIFY_UNLOCK_TIMEOUT_MS;
            let finalResult = null;
            let verifyAttempts = 0;

            while (Date.now() < jobDeadline && !finalResult) {
                const quickDom = readVisibleResultText(beforeSnap);
                if (quickDom && !isCaptchaWrongText(quickDom)) {
                    finalResult = { status: 200, text: quickDom };
                    break;
                }

                const remMs = Math.max(1000, jobDeadline - Date.now());
                const unlockState = await waitAndClickVerifyUnlocked(remMs);
                if (!unlockState.clicked) {
                    const lateDom = readVisibleResultText(beforeSnap);
                    if (lateDom) {
                        finalResult = { status: 200, text: lateDom };
                    }
                    break;
                }

                verifyAttempts++;
                setHud(`🚀 Đã click xác thực #${verifyAttempts} (${code})`, '#0ea5e9');
                if (verifyAttempts === 1) {
                    bridgePost('/report', {
                        id: jobId, event: 'clicked',
                        domain: SITE.domain, account, client: CLIENT_ID,
                    }).catch(() => {});
                }

                const postApi = armApiResponseWaiter();
                const waitResEnd = Date.now() + RESULT_WAIT_TIMEOUT_MS;
                let stepResp = null;

                const apiRace = Promise.race([earlyApi.promise, postApi.promise]).then((r) => {
                    stepResp = r;
                });
                void apiRace;

                while (Date.now() < waitResEnd && !stepResp) {
                    const domTxt = readVisibleResultText(beforeSnap);
                    if (domTxt) {
                        stepResp = { status: 200, text: domTxt };
                        break;
                    }
                    await sleep(60);
                }
                postApi.cancel();

                if (stepResp && isCaptchaWrongText(stepResp.text) && findVerifyButton()) {
                    setHud(`🔄 Captcha sai — chờ mở khóa lại (${code})`, '#d97706');
                    await sleep(250);
                    continue;
                }

                if (stepResp) {
                    finalResult = stepResp;
                    break;
                }

                if (findVerifyButton()) {
                    await sleep(150);
                    continue;
                }
                break;
            }
            earlyApi.cancel();

            if (finalResult) {
                totalDone++;
                const okTxt = String(finalResult.text || '').slice(0, 500);
                setHud(`✅ Xong ${code} (#${totalDone})`, '#15803d');
                await bridgePost('/report', {
                    id: jobId,
                    event: 'result',
                    http_status: Number(finalResult.status || 200),
                    text: okTxt,
                    domain: SITE.domain,
                    account,
                    client: CLIENT_ID,
                }).catch(() => {});
            } else {
                setHud(`⚠️ Không rõ KQ (${code})`, '#b45309');
                await bridgePost('/report', {
                    id: jobId,
                    event: 'uncertain',
                    domain: SITE.domain,
                    account,
                    client: CLIENT_ID,
                }).catch(() => {});
            }

            await sleep(250);
            dismissOldResultPopups();
            const cEl = findCodeInput();
            if (cEl) setNativeInputValue(cEl, '');
        } finally {
            busy = false;
        }
    }

    // ── VÒNG LẶP LONG-POLL NHẬN MÃ TỪ BOT PYTHON (:1942) ───────────────────
    async function mainLoop() {
        setHud('🔌 Kết nối Bot :1942...', '#0284c7');
        while (true) {
            if (paused) {
                await sleep(400);
                continue;
            }
            try {
                const q = `/next?domain=${encodeURIComponent(SITE.domain)}&account=${encodeURIComponent(currentAccount)}&client=${encodeURIComponent(CLIENT_ID)}&wait=${POLL_WAIT_MS}`;
                const job = await bridgeGet(q, POLL_WAIT_MS + 4000);
                if (job && job.code) {
                    await executeJob(job);
                } else {
                    setHud(`🟢 Sẵn sàng | +${totalDone}`, '#15803d');
                }
            } catch {
                setHud('🔴 Chờ Bot Python :1942...', '#dc2626');
                await sleep(1500);
            }
        }
    }

    log('Multi-site bridge v2.0 ready:', SITE.domain, currentAccount, CLIENT_ID);
    mainLoop();
})();
