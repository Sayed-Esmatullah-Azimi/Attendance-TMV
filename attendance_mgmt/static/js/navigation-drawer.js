document.querySelectorAll("[data-nav-drawer]").forEach(drawer => {
    const trigger = document.querySelector(`[data-nav-open="${drawer.id}"]`);
    if (!trigger) return;

    trigger.addEventListener("click", () => {
        if (!drawer.open) drawer.showModal();
        trigger.setAttribute("aria-expanded", "true");
    });
    drawer.addEventListener("close", () => {
        trigger.setAttribute("aria-expanded", "false");
    });
    drawer.addEventListener("click", event => {
        if (event.target.closest("nav a")) drawer.close();
    });
    const mobile = window.matchMedia("(max-width: 920px)");
    mobile.addEventListener("change", () => {
        if (!mobile.matches && drawer.open) drawer.close();
    });
});
