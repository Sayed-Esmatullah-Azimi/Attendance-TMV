(() => {
    const menus = [...document.querySelectorAll("[data-header-menu]")];

    function position(menu) {
        if (!menu.open) return;
        const trigger = menu.querySelector("summary");
        const panel = menu.querySelector(".header-menu-panel");
        if (!trigger || !panel) return;
        const anchor = trigger.getBoundingClientRect();
        const width = panel.getBoundingClientRect().width;
        const height = panel.getBoundingClientRect().height;
        const margin = 8;
        const left = Math.max(margin, Math.min(anchor.right - width, innerWidth - width - margin));
        const below = anchor.bottom + 6;
        const top = below + height <= innerHeight - margin
            ? below
            : Math.max(margin, anchor.top - height - 6);
        panel.style.left = `${left}px`;
        panel.style.top = `${top}px`;
    }

    menus.forEach(menu => {
        const panel = menu.querySelector(".header-menu-panel");
        new MutationObserver(() => {
            if (menu.open) {
                menus.forEach(other => { if (other !== menu) other.open = false; });
                position(menu);
            } else if (panel) {
                panel.style.left = "";
                panel.style.top = "";
            }
        }).observe(menu, { attributes: true, attributeFilter: ["open"] });
    });

    document.addEventListener("pointerdown", event => {
        menus.forEach(menu => {
            if (menu.open && !menu.contains(event.target)) menu.open = false;
        });
    });

    document.addEventListener("keydown", event => {
        if (event.key !== "Escape") return;
        const open = menus.find(menu => menu.open);
        if (!open) return;
        open.open = false;
        open.querySelector("summary")?.focus();
    });

    window.addEventListener("resize", () => menus.forEach(position));
    window.addEventListener("scroll", () => menus.forEach(position), true);
})();
