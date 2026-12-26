(() => {
    const key = "attendflow-theme";
    const sidebarKey = "attendflow-sidebar-collapsed";
    const options = new Set(["light", "dark", "maarif", "auto"]);
    const root = document.documentElement;

    function selectedTheme() {
        try {
            const value = localStorage.getItem(key);
            return options.has(value) ? value : "maarif";
        } catch (_) {
            return "maarif";
        }
    }

    function applyTheme(theme) {
        root.dataset.theme = options.has(theme) ? theme : "maarif";
        const label = root.dataset.theme === "maarif" ? "Maarif" : root.dataset.theme.charAt(0).toUpperCase() + root.dataset.theme.slice(1);
        document.querySelectorAll("[data-theme-label]").forEach(node => { node.textContent = label; });
        document.querySelectorAll("[data-theme-choice]").forEach(button => {
            const active = button.dataset.themeChoice === root.dataset.theme;
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        });
    }

    function applySidebar(collapsed) {
        const shell = document.querySelector(".app-shell");
        const toggle = document.querySelector("[data-sidebar-toggle]");
        if (!shell || !toggle) return;
        shell.classList.toggle("is-sidebar-collapsed", collapsed);
        toggle.setAttribute("aria-expanded", String(!collapsed));
        toggle.setAttribute("aria-label", collapsed ? "Expand sidebar" : "Collapse sidebar");
        toggle.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
    }

    document.addEventListener("DOMContentLoaded", () => {
        applyTheme(selectedTheme());
        document.querySelectorAll("[data-theme-choice]").forEach(button => {
            button.addEventListener("click", () => {
                const theme = button.dataset.themeChoice;
                try { localStorage.setItem(key, theme); } catch (_) { /* Keep the in-page choice. */ }
                applyTheme(theme);
                button.closest("details")?.removeAttribute("open");
            });
        });

        let collapsed = false;
        try { collapsed = localStorage.getItem(sidebarKey) === "true"; } catch (_) { /* Use expanded sidebar. */ }
        applySidebar(collapsed);
        document.querySelector("[data-sidebar-toggle]")?.addEventListener("click", () => {
            collapsed = !document.querySelector(".app-shell")?.classList.contains("is-sidebar-collapsed");
            applySidebar(collapsed);
            try { localStorage.setItem(sidebarKey, String(collapsed)); } catch (_) { /* Keep the in-page choice. */ }
        });

        const current = document.querySelector(".app-sidebar .task-link[aria-current]");
        const breadcrumb = document.querySelector("[data-current-page]");
        if (current && breadcrumb) breadcrumb.textContent = current.querySelector(".nav-text")?.textContent.trim() || current.textContent.trim();
    });

    window.addEventListener("storage", event => {
        if (event.key === key) applyTheme(selectedTheme());
    });
})();
