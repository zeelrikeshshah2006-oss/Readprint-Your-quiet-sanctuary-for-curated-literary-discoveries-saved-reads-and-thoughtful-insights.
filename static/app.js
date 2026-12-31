(function () {
    const TOKEN_KEY = "readprintAuthToken";
    const THEME_KEY = "readprintTheme";
    const SAVED_KEY = "readprintSavedBooks";
    const READ_KEY = "readprintReadBooks";
    const COVER_FALLBACK = "/static/cover-placeholder.svg";

    window.ReadPrintCoverFallback = COVER_FALLBACK;

    /* ── Unified inline SVG Moon / Sun theme toggle across ALL 5 pages ── */
    const MOON_SVG = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
    const SUN_SVG = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>';

    function isExploreDarkPage() {
        return window.location.pathname === "/explore";
    }

    function getThemeButtons() {
        return document.querySelectorAll("#themeButton, .theme-btn, .theme-button");
    }

    function updateThemeButtons(dark) {
        // Light mode (toggle to night mode) -> Moon SVG
        // Night/dark mode (toggle to light mode) -> Sun SVG
        const svg = dark ? SUN_SVG : MOON_SVG;
        const label = dark ? "Switch to light mode" : "Switch to night mode";
        getThemeButtons().forEach(btn => {
            btn.innerHTML = svg;
            btn.setAttribute("aria-label", label);
            btn.setAttribute("title", label);
            btn.setAttribute("data-theme-state", dark ? "dark" : "light");
        });
    }

    function applyTheme(dark) {
        document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
        if (isExploreDarkPage()) {
            document.body.classList.toggle("dark", dark);
            document.body.classList.remove("dark-mode");
        } else {
            document.body.classList.toggle("dark-mode", dark);
            document.body.classList.remove("dark");
        }
        updateThemeButtons(dark);
    }

    function isDarkNow() {
        return document.body.classList.contains("dark") || document.body.classList.contains("dark-mode");
    }

    function initTheme() {
        const saved = localStorage.getItem(THEME_KEY);
        const startDark = saved === "dark";
        applyTheme(startDark);

        // Replace any conflicting per-page listeners with ONE consistent handler
        getThemeButtons().forEach(btn => {
            const clone = btn.cloneNode(true);
            clone.removeAttribute("onclick");
            btn.parentNode.replaceChild(clone, btn);
            clone.addEventListener("click", (e) => {
                e.preventDefault();
                const nextDark = !isDarkNow();
                localStorage.setItem(THEME_KEY, nextDark ? "dark" : "light");
                applyTheme(nextDark);
            });
        });
        updateThemeButtons(startDark);
    }

    window.toggleTheme = function () {
        const nextDark = !isDarkNow();
        localStorage.setItem(THEME_KEY, nextDark ? "dark" : "light");
        applyTheme(nextDark);
    };

    /* ── Auth state & library sync ── */
    let currentUser = null;
    const GUEST_AVATAR_SVG = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>';

    function getToken() {
        return localStorage.getItem(TOKEN_KEY) || "";
    }

    function getLocalSaved() {
        try {
            return JSON.parse(localStorage.getItem(SAVED_KEY) || "[]");
        } catch {
            return [];
        }
    }

    function getLocalRead() {
        try {
            return JSON.parse(localStorage.getItem(READ_KEY) || "[]");
        } catch {
            return [];
        }
    }

    function updateAvatarUI() {
        const avatars = document.querySelectorAll(".profile, .profile-img, .profile-image");
        const isLoggedIn = Boolean(currentUser && currentUser.name);
        const title = isLoggedIn
            ? currentUser.name + " (" + currentUser.email + ") — My Account"
            : "Sign in to ReadPrint";
        avatars.forEach(el => {
            if (isLoggedIn) {
                el.textContent = currentUser.name.trim().charAt(0).toUpperCase();
                el.classList.remove("rp-avatar-guest");
                el.classList.add("rp-avatar-user");
            } else {
                el.innerHTML = GUEST_AVATAR_SVG;
                el.classList.add("rp-avatar-guest");
                el.classList.remove("rp-avatar-user");
            }
            el.title = title;
            el.setAttribute("role", "button");
            el.setAttribute("tabindex", "0");
            el.setAttribute("aria-label", title);
        });
    }

    async function syncLibrary() {
        const token = getToken();
        if (!token || !currentUser) return;
        try {
            await fetch("/api/auth/library", {
                method: "PUT",
                headers: {
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token
                },
                body: JSON.stringify({
                    saved_books: getLocalSaved(),
                    read_books: getLocalRead()
                })
            });
        } catch (err) {
            console.warn("Library sync failed:", err);
        }
    }

    async function fetchMe() {
        const token = getToken();
        if (!token) {
            currentUser = null;
            updateAvatarUI();
            return;
        }
        try {
            const res = await fetch("/api/auth/me", {
                headers: { "Authorization": "Bearer " + token }
            });
            if (!res.ok) {
                localStorage.removeItem(TOKEN_KEY);
                currentUser = null;
                updateAvatarUI();
                return;
            }
            const data = await res.json();
            currentUser = data.user;
            if (Array.isArray(data.saved_books) && data.saved_books.length > 0) {
                const local = getLocalSaved();
                const merged = [...data.saved_books];
                local.forEach(b => {
                    const t = b && (b.title || b);
                    if (t && !merged.some(m => (m.title || m) === t)) merged.push(b);
                });
                suppressDiffNotify = true;
                localStorage.setItem(SAVED_KEY, JSON.stringify(merged));
                suppressDiffNotify = false;
            }
            if (Array.isArray(data.read_books) && data.read_books.length > 0) {
                const localRead = getLocalRead();
                const mergedRead = [...data.read_books];
                localRead.forEach(item => {
                    const t = typeof item === "string" ? item : (item && item.title);
                    if (t && !mergedRead.some(r => (typeof r === "string" ? r : r.title) === t)) {
                        mergedRead.push(item);
                    }
                });
                suppressDiffNotify = true;
                localStorage.setItem(READ_KEY, JSON.stringify(mergedRead));
                suppressDiffNotify = false;
            }
            updateAvatarUI();
        } catch (err) {
            console.warn("Could not check session:", err);
        }
    }

    function ensureAuthModal() {
        if (document.getElementById("rpAuthBackdrop")) return;
        const backdrop = document.createElement("div");
        backdrop.id = "rpAuthBackdrop";
        backdrop.className = "rp-auth-backdrop";
        backdrop.innerHTML = `
            <div class="rp-auth-card" role="dialog" aria-modal="true" aria-labelledby="rpAuthTitle">
                <button class="rp-auth-close" id="rpAuthClose" aria-label="Close">&times;</button>
                <div class="rp-auth-header">
                    <img src="/static/logo.svg" alt="ReadPrint">
                    <h3 id="rpAuthTitle">ReadPrint Account</h3>
                </div>
                <div id="rpAuthBody"></div>
            </div>
        `;
        document.body.appendChild(backdrop);

        backdrop.addEventListener("click", (e) => {
            if (e.target === backdrop) closeAuthModal();
        });
        document.getElementById("rpAuthClose").addEventListener("click", closeAuthModal);
        document.addEventListener("keydown", (e) => {
            if (e.key === "Escape") closeAuthModal();
        });
    }

    function closeAuthModal() {
        const el = document.getElementById("rpAuthBackdrop");
        if (el) el.classList.remove("open");
    }

    function renderLoggedOutModal(mode = "login", message = "", isOk = false) {
        const title = document.getElementById("rpAuthTitle");
        const body = document.getElementById("rpAuthBody");
        const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
        if (title) title.textContent = mode === "login" ? "Welcome Back" : "Create Account";

        body.innerHTML = `
            <div class="rp-auth-tabs">
                <button type="button" class="rp-auth-tab ${mode === "login" ? "active" : ""}" data-mode="login">Sign In</button>
                <button type="button" class="rp-auth-tab ${mode === "register" ? "active" : ""}" data-mode="register">Create Account</button>
            </div>
            <form id="rpAuthForm">
                ${mode === "register" ? `
                <div class="rp-auth-field">
                    <label for="rpName">Your Name</label>
                    <input type="text" id="rpName" placeholder="e.g. Zeel" required autocomplete="name">
                </div>` : ""}
                <div class="rp-auth-field">
                    <label for="rpEmail">Email</label>
                    <input type="email" id="rpEmail" placeholder="you@example.com" required autocomplete="email">
                </div>
                <div class="rp-auth-field">
                    <label for="rpPassword">Password</label>
                    <input type="password" id="rpPassword" placeholder="${mode === "register" ? "At least 6 characters" : "Enter password"}" required minlength="${mode === "register" ? 6 : 1}" autocomplete="${mode === "login" ? "current-password" : "new-password"}">
                </div>
                <button type="submit" class="rp-auth-submit">${mode === "login" ? "Sign In" : "Create Account"}</button>
                <a href="/login?next=${nextUrl}" class="rp-auth-submit secondary" style="display:block;text-align:center;text-decoration:none;box-sizing:border-box;">Open Full Login Page →</a>
                <div class="rp-auth-msg ${isOk ? "ok" : ""}" id="rpAuthMsg"></div>
            </form>
        `;
        const msgEl = document.getElementById("rpAuthMsg");
        if (msgEl && message) msgEl.textContent = message;

        body.querySelectorAll(".rp-auth-tab").forEach(tab => {
            tab.addEventListener("click", () => renderLoggedOutModal(tab.dataset.mode));
        });

        document.getElementById("rpAuthForm").addEventListener("submit", async (e) => {
            e.preventDefault();
            const email = document.getElementById("rpEmail").value.trim();
            const password = document.getElementById("rpPassword").value;
            const nameInput = document.getElementById("rpName");
            const payload = mode === "register"
                ? { name: nameInput.value.trim(), email, password }
                : { email, password };

            msgEl.className = "rp-auth-msg";
            msgEl.textContent = "Please wait...";

            try {
                const endpoint = mode === "register" ? "/api/auth/register" : "/api/auth/login";
                const res = await fetch(endpoint, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload)
                });
                const data = await res.json();
                if (!res.ok) {
                    msgEl.textContent = data.detail || "Something went wrong.";
                    return;
                }
                localStorage.setItem(TOKEN_KEY, data.token);
                currentUser = data.user;

                // Merge account library & local library
                const localSaved = getLocalSaved();
                const mergedSaved = [...(data.saved_books || [])];
                localSaved.forEach(b => {
                    const t = b && (b.title || b);
                    if (t && !mergedSaved.some(m => (m.title || m) === t)) mergedSaved.push(b);
                });
                suppressDiffNotify = true;
                localStorage.setItem(SAVED_KEY, JSON.stringify(mergedSaved));

                const mergedRead = [...(data.read_books || [])];
                getLocalRead().forEach(item => {
                    const t = typeof item === "string" ? item : (item && item.title);
                    if (t && !mergedRead.some(r => (typeof r === "string" ? r : r.title) === t)) {
                        mergedRead.push(item);
                    }
                });
                localStorage.setItem(READ_KEY, JSON.stringify(mergedRead));
                suppressDiffNotify = false;

                updateAvatarUI();
                await syncLibrary();
                let okMsg = "Signed in! Your library is synced.";
                if (mode === "register") {
                    if (data.email_status === "sent") {
                        okMsg = "Account created! Welcome email sent to " + data.user.email + ".";
                    } else if (data.email_status === "failed") {
                        okMsg = "Account created! (Welcome email failed — check SMTP settings in .env.)";
                    } else {
                        okMsg = "Account created! (Add SMTP settings in .env to receive welcome emails.)";
                    }
                }
                renderLoggedInModal(okMsg);
            } catch (err) {
                msgEl.textContent = "Could not reach the server. Please try again.";
            }
        });
    }

    function renderLoggedInModal(message = "") {
        const title = document.getElementById("rpAuthTitle");
        const body = document.getElementById("rpAuthBody");
        if (title) title.textContent = "My Account";

        const savedCount = getLocalSaved().length;
        const readCount = getLocalRead().length;
        const initial = currentUser.name ? currentUser.name.trim().charAt(0).toUpperCase() : "Z";

        body.innerHTML = `
            <div class="rp-account-profile">
                <div class="rp-account-badge"></div>
                <div>
                    <strong id="rpAccName" style="display:block;font-size:15px;"></strong>
                    <span id="rpAccEmail" style="font-size:13px;opacity:0.78;"></span>
                </div>
            </div>
            <div class="rp-account-stats">
                <div class="rp-stat-box"><strong>${savedCount}</strong><span>Saved Books</span></div>
                <div class="rp-stat-box"><strong>${readCount}</strong><span>Marked Read</span></div>
            </div>
            <a href="/saved" class="rp-auth-submit" style="display:block;text-align:center;text-decoration:none;box-sizing:border-box;">View Saved Books</a>
            <a href="/login" class="rp-auth-submit secondary" style="display:block;text-align:center;text-decoration:none;box-sizing:border-box;">Open Account Page</a>
            <button type="button" class="rp-auth-submit secondary" id="rpLogoutBtn">Sign Out</button>
            <div class="rp-auth-msg ok" id="rpAuthMsg"></div>
        `;
        body.querySelector(".rp-account-badge").textContent = initial;
        document.getElementById("rpAccName").textContent = currentUser.name || "Reader";
        document.getElementById("rpAccEmail").textContent = currentUser.email || "";
        if (message) document.getElementById("rpAuthMsg").textContent = message;

        document.getElementById("rpLogoutBtn").addEventListener("click", async () => {
            const token = getToken();
            try {
                if (token) {
                    await fetch("/api/auth/logout", {
                        method: "POST",
                        headers: { "Authorization": "Bearer " + token }
                    });
                }
            } catch {}
            localStorage.removeItem(TOKEN_KEY);
            currentUser = null;
            updateAvatarUI();
            renderLoggedOutModal("login", "You have signed out.", true);
        });
    }

    function openAuthModal(promptMessage = "") {
        ensureAuthModal();
        if (currentUser) renderLoggedInModal();
        else renderLoggedOutModal("login", promptMessage, false);
        document.getElementById("rpAuthBackdrop").classList.add("open");
    }

    function wireAvatars() {
        document.querySelectorAll(".profile, .profile-img, .profile-image").forEach(el => {
            el.addEventListener("click", openAuthModal);
            el.addEventListener("keydown", (e) => {
                if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    openAuthModal();
                }
            });
        });
        updateAvatarUI();
    }

    /* ── Logo click -> Home ── */
    function wireBrandHome() {
        document.querySelectorAll(".logo-section, .logo-area, .brand, header .logo").forEach(el => {
            el.style.cursor = "pointer";
            el.addEventListener("click", () => {
                window.location.href = "/";
            });
        });
    }

    /* ── Global Toast & Saved-Book Notification System ── */
    function ensureToastStack() {
        let stack = document.getElementById("rpToastStack");
        if (!stack && document.body) {
            stack = document.createElement("div");
            stack.id = "rpToastStack";
            stack.className = "rp-toast-stack";
            document.body.appendChild(stack);
        }
        return stack;
    }

    function showToast(message, linkHref = "", linkText = "") {
        const stack = ensureToastStack();
        if (!stack) return;
        const toast = document.createElement("div");
        toast.className = "rp-toast";
        const span = document.createElement("span");
        span.textContent = message;
        toast.appendChild(span);
        if (linkHref && linkText) {
            const a = document.createElement("a");
            a.href = linkHref;
            a.textContent = linkText;
            toast.appendChild(a);
        }
        stack.appendChild(toast);
        setTimeout(() => {
            toast.classList.add("rp-toast-hide");
            setTimeout(() => toast.remove(), 260);
        }, 4200);
    }

    window.ReadPrintNotify = showToast;

    function extractTitleList(jsonStr) {
        try {
            const arr = JSON.parse(jsonStr || "[]");
            if (!Array.isArray(arr)) return [];
            return arr.map(item => {
                if (typeof item === "string") return { title: item.trim(), author: "", pageCount: "" };
                return {
                    title: ((item && item.title) || "").trim(),
                    author: (item && (item.author || (Array.isArray(item.authors) ? item.authors[0] : ""))) || "",
                    pageCount: String((item && (item.pageCount || item.pages)) || "")
                };
            }).filter(b => b.title);
        } catch {
            return [];
        }
    }

    async function sendSavedBookEmailNotify(action, book) {
        try {
            const headers = { "Content-Type": "application/json" };
            const token = getToken();
            if (token) headers["Authorization"] = "Bearer " + token;
            await fetch("/api/notify/saved", {
                method: "POST",
                headers,
                body: JSON.stringify({
                    action,
                    title: book.title,
                    author: book.author || "",
                    page_count: book.pageCount || ""
                })
            });
        } catch {}
    }

    function notifyListDiff(key, oldRaw, newRaw) {
        const oldList = extractTitleList(oldRaw);
        const newList = extractTitleList(newRaw);
        const oldKeys = new Set(oldList.map(b => b.title.toLowerCase()));
        const newKeys = new Set(newList.map(b => b.title.toLowerCase()));

        const added = newList.filter(b => !oldKeys.has(b.title.toLowerCase()));
        const removed = oldList.filter(b => !newKeys.has(b.title.toLowerCase()));

        if (key === SAVED_KEY) {
            added.forEach(book => {
                showToast('🔖 Added "' + book.title + '" to Saved Books', "/saved", "View");
                sendSavedBookEmailNotify("saved", book);
            });
            removed.forEach(book => {
                showToast('Removed "' + book.title + '" from Saved Books');
            });
        } else if (key === READ_KEY) {
            added.forEach(book => {
                showToast('📖 Marked "' + book.title + '" as Already Read', "/read", "View");
                sendSavedBookEmailNotify("read", book);
            });
            removed.forEach(book => {
                showToast('Removed "' + book.title + '" from Read Books');
            });
        }
    }

    /* ── Hook localStorage saves so logged-in accounts sync & notify automatically ── */
    let suppressDiffNotify = false;
    const origSetItem = localStorage.setItem.bind(localStorage);
    localStorage.setItem = function (key, value) {
        const prev = (key === SAVED_KEY || key === READ_KEY) ? localStorage.getItem(key) : null;
        origSetItem(key, value);
        if (key === SAVED_KEY || key === READ_KEY) {
            if (!suppressDiffNotify && prev !== value) {
                notifyListDiff(key, prev, value);
            }
            if (currentUser) {
                syncLibrary();
            }
        }
    };

    window.ReadPrintAuth = {
        getUser: () => currentUser,
        openModal: openAuthModal,
        syncLibrary
    };

    async function boot() {
        initTheme();
        wireBrandHome();
        wireAvatars();
        await fetchMe();
        // Ask users to log in when visiting Explore while signed out
        if (window.location.pathname === "/explore" && !currentUser) {
            openAuthModal("Sign in or create an account to save your discoveries.");
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
