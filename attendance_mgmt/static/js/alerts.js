(() => {
    const dialog = Swal.mixin({
        customClass: {
            popup: "flow-dialog", confirmButton: "flow-button flow-primary", cancelButton: "flow-button flow-cancel"
        },
        buttonsStyling: false,
        heightAuto: false,
        reverseButtons: true,
        confirmButtonText: "OK",
        cancelButtonText: "Cancel",
        showCloseButton: true,
        focusCancel: true
    });
    let pending = Promise.resolve();
    let blocking = 0;

    function show(options) {
        blocking++;
        const result = pending.then(() => dialog.fire(options));
        pending = result.catch(() => {}).finally(() => { blocking--; });
        return result;
    }

    function toast(icon, message) {
        if (blocking) return pending.then(() => toast(icon, message));
        return Swal.fire({
            toast: true, position: "top-end", icon, titleText: String(message),
            timer: 3000, timerProgressBar: true, showConfirmButton: false,
            customClass: {popup: "app-toast", title: "app-toast-title"}
        });
    }

    function notify(icon, message) {
        if (icon === "error") {
            return show({icon, titleText: "Operation failed", text: String(message),
                allowOutsideClick: false, allowEscapeKey: false, showCloseButton: false, focusCancel: false});
        }
        if (icon === "warning") return show({icon, titleText: "Please review", text: String(message)});
        return toast(icon, message);
    }

    function loading(message) {
        if (blocking) return () => {};
        dialog.fire({
            titleText: message, showConfirmButton: false, showCloseButton: false,
            allowOutsideClick: false, allowEscapeKey: false,
            didOpen: popup => {
                if (Swal.getPopup() === popup) Swal.showLoading();
            }
        });
        const popup = Swal.getPopup();
        return () => {
            if (popup && Swal.getPopup() === popup) Swal.close();
        };
    }

    async function ask({title, message, label, destructive = false, icon = "warning"}) {
        const result = await show({
            titleText: title, icon, showCancelButton: true,
            willOpen: () => { Swal.getConfirmButton().textContent = label; },
            customClass: {popup: destructive ? "flow-dialog flow-destructive" : "flow-dialog"},
            ...(message instanceof HTMLElement ? {html: message} : {text: String(message)})
        });
        return result.isConfirmed;
    }

    function confirmDelete(name, counts = {}) {
        const content = document.createElement("div");
        const warning = document.createElement("p");
        warning.textContent = "This action cannot be undone.";
        content.append(warning);
        if (name) {
            const selected = document.createElement("p");
            selected.textContent = name;
            content.append(selected);
        }
        const entries = Object.entries(counts).filter(([, count]) => count > 0);
        if (entries.length) {
            const list = document.createElement("ul");
            for (const [label, count] of entries) {
                const item = document.createElement("li");
                item.textContent = `${count} ${label}`;
                list.append(item);
            }
            content.append(list);
        }
        return ask({title: "Are you sure?", message: content, label: "Yes, Delete", destructive: true});
    }

    function confirmTransfer(job) {
        const move = job.operation === "move";
        const content = document.createElement("div");
        const details = document.createElement("dl");
        details.className = "flow-summary";
        const original = job.status !== "Preview";
        for (const [key, value] of [
            ["Source device", job.source], ["Destination device", job.destination],
            [original ? "Original selection" : "Selected employees", job.counts.total],
            [original ? "Original fingerprints" : "Fingerprint templates", job.counts.fingerprints]
        ]) {
            const term = document.createElement("dt");
            const description = document.createElement("dd");
            term.textContent = key;
            description.textContent = value;
            details.append(term, description);
        }
        const message = document.createElement("p");
        message.textContent = move
            ? "Selected employees will be transferred to the destination device and removed from the source device only after successful verification."
            : "Selected employees will be copied to the destination device and will remain on the source device.";
        content.append(details, message);
        if (!original && job.items?.length) {
            const roster = document.createElement("details");
            const summary = document.createElement("summary");
            summary.textContent = "Review selected employees";
            roster.append(summary);
            for (const item of job.items) {
                const person = document.createElement("div");
                person.textContent = item.name + " · " + item.pin + " · " + item.status;
                roster.append(person);
            }
            content.append(roster);
        }
        if (original) {
            const scope = document.createElement("p");
            scope.textContent = job.status === "Running"
                ? "Only unfinished work will resume." : "Only failed transfers and pending removals will be retried.";
            content.append(scope);
        }
        if (move && (job.counts.synchronized || original)) {
            const warning = document.createElement("strong");
            warning.textContent = "Already synchronized employees included in this move will also be removed from the source after verification.";
            content.append(warning);
        }
        return ask({title: move ? "Confirm Employee Transfer" : "Confirm Employee Copy",
            icon: move ? "warning" : "info", message: content, destructive: move,
            label: move ? "Confirm Move" : "Confirm Copy"});
    }

    async function promptText(title, message, initial = "") {
        const result = await show({titleText: title, text: message, input: "text", inputValue: initial,
            showCancelButton: true, focusCancel: false});
        return result.isConfirmed ? result.value : null;
    }

    const pendingForms = new Set();
    let approvedForm;
    function guardForm(form, confirmation) {
        form.addEventListener("submit", async event => {
            if (event.defaultPrevented || approvedForm === form) return;
            if (pendingForms.has(form)) {
                event.preventDefault();
                return;
            }
            const submitter = event.submitter;
            const decision = confirmation(submitter);
            if (!decision) return;
            event.preventDefault();
            pendingForms.add(form);
            try {
                if (!await decision || !form.isConnected || submitter?.disabled) return;
                approvedForm = form;
                form.requestSubmit(submitter ?? undefined);
            } finally {
                approvedForm = null;
                pendingForms.delete(form);
            }
        });
    }

    window.appNotify = notify;
    window.appAlerts = {
        success: message => notify("success", message),
        error: message => notify("error", message),
        warning: message => notify("warning", message),
        info: message => notify("info", message),
        ask, confirmDelete, confirmTransfer, promptText, loading, guardForm, show
    };

    document.querySelectorAll("form[data-confirm-delete]").forEach(form => {
        guardForm(form, () => confirmDelete(form.dataset.confirmDelete));
    });

    function csrfCookie() {
        const part = document.cookie.split("; ").find(item => item.startsWith("csrftoken="));
        return part ? decodeURIComponent(part.slice("csrftoken=".length)) : "";
    }
    let deleting = false;
    document.addEventListener("click", async event => {
        const link = event.target.closest("a.row-danger[href], a.deletelink[href]");
        if (!link || !/\/(delete|remove)\/?(?:\?|$)/.test(link.pathname)) return;
        event.preventDefault();
        if (deleting) return;
        deleting = true;
        try {
            const preview = await fetch(link.href, {credentials: "same-origin", headers: {Accept: "application/json"}});
            if (!preview.ok) throw new Error("Could not load deletion details.");
            const details = await preview.json();
            if (!await confirmDelete(details.label, details.counts)) return;
            const result = await fetch(link.href, {
                method: "POST", credentials: "same-origin", redirect: "follow",
                headers: {"X-CSRFToken": csrfCookie(), Accept: "application/json"}
            });
            if (!result.ok) {
                const body = await result.json().catch(() => ({}));
                throw new Error(body.error || "Deletion failed.");
            }
            location.assign(result.url);
        } catch (error) {
            toast("error", error.message || "Deletion failed.");
        } finally {
            deleting = false;
        }
    });

    const submitted = new Set();
    document.addEventListener("submit", event => {
        const form = event.target;
        if (event.defaultPrevented || form.method !== "post" || form.target || event.submitter?.formTarget) return;
        if (submitted.has(form)) {
            event.preventDefault();
            return;
        }
        submitted.add(form);
        queueMicrotask(() => {
            if (event.defaultPrevented) submitted.delete(form);
        });
    });
    window.addEventListener("pageshow", () => submitted.clear());

    const successes = [...document.querySelectorAll(".workspace-messages li.success, .messagelist li.success")];
    if (successes.length) {
        notify("success", successes.map(item => item.textContent.trim()).join(" · "));
        successes.filter(item => !item.querySelector("a")).forEach(item => item.remove());
        document.querySelectorAll(".workspace-messages, .messagelist").forEach(list => {
            if (!list.children.length) list.remove();
        });
    }
})();
