const authentication = document.querySelector("[data-employee-authentication]");
const authenticationFilter = authentication?.querySelector("[data-auth-filter]");
authenticationFilter?.addEventListener("change", () => {
    const device = authenticationFilter.value;
    for (const cards of authentication.querySelectorAll("[data-auth-summary]")) {
        cards.hidden = cards.dataset.authSummary !== device;
    }
    for (const row of authentication.querySelectorAll("[data-auth-device]")) {
        row.hidden = Boolean(device && row.dataset.authDevice !== device);
    }
});
