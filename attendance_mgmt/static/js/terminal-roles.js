(() => {
    const role = document.getElementById("id_role");
    if (role) {
        const summaries = JSON.parse(document.getElementById("role-descriptions").textContent);
        const describe = () => {
            document.getElementById("role-summary").textContent = summaries[role.value] || "";
        };
        role.addEventListener("change", describe);
        describe();
    }
    const revision = document.currentScript.dataset.roleRevision;
    const form = document.getElementById("sync-role");
    if (revision) {
        setInterval(async () => {
            if (document.hidden || Swal.isVisible()) return;
            const url = new URL(location.href);
            url.searchParams.set("role_revision", "1");
            try {
                const response = await fetch(url, {cache: "no-store"});
                if (!response.ok || response.redirected) return;
                const data = await response.json();
                if (String(data.revision) !== revision && !Swal.isVisible()) {
                    location.reload();
                }
            } catch {
                return;
            }
        }, 30000);
    }
    if (!form) return;
    form.addEventListener("submit", () => {
        form.querySelector("button").disabled = true;
        window.appAlerts.loading("Checking assigned devices…");
    });
    for (const control of document.querySelectorAll("[data-policy]")) {
        control.addEventListener("click", async () => {
            const row = control.closest("[data-role-row]").dataset;
            let decision = control.dataset.policy;
            const content = document.createElement("div");
            const summary = document.createElement("p");
            summary.textContent = [row.employee, row.device, "Previously synchronized: " + row.previous,
                "Current Django role: " + row.current, "Device privilege: " + row.actual].join("\n");
            content.append(summary);
            const propagate = document.createElement("input");
            propagate.type = "checkbox";
            if (decision === "resolve") {
                const allowImport = row.import === "yes";
                const note = document.createElement("p");
                note.textContent = allowImport
                    ? "Device choice sets the application role to " + (row.actual === "14" ? "Supervisor" : "User") + "."
                    : "Import requires a saved employee terminal profile, no linked Django account and supervisor authorization.";
                content.append(note);
                if (allowImport && row.propagate === "yes") {
                    const label = document.createElement("label");
                    label.append(propagate, " If using the device role, also apply it to all other authorized terminals, including administrator access for privilege 14.");
                    content.append(label);
                }
                const result = await window.appAlerts.show({
                    titleText: "Resolve role conflict", icon: "warning", html: content,
                    showCancelButton: true, showDenyButton: allowImport, showConfirmButton: row.export === "yes",
                    confirmButtonText: "Use Django Role", denyButtonText: "Use Device Role",
                    customClass: {popup: "flow-dialog flow-destructive"}
                });
                if (!result.isConfirmed && !result.isDenied) return;
                decision = result.isConfirmed ? "django" : "device";
            } else {
                if (!await window.appAlerts.ask({
                    title: "Revoke terminal trust?",
                    message: row.employee + " · " + row.device + "\n\nFuture device changes will require approval.",
                    label: "Revoke trust", destructive: true
                })) return;
            }
            const request = document.getElementById("role-decision");
            request.elements.event.value = row.event;
            request.elements.decision.value = decision;
            request.elements.enrollments.value = row.roleRow;
            request.elements.propagate.value = decision === "device" && propagate.checked ? "yes" : "no";
            window.appAlerts.loading("Synchronizing…");
            request.requestSubmit();
        });
    }
})();
