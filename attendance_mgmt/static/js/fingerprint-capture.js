(() => {
    const dialog = document.getElementById("capture-dialog");
    const form = document.getElementById("fingerprint-capture");
    const url = form.getAttribute("action");
    const status = dialog.querySelector("[data-capture-state]");
    const message = dialog.querySelector("[data-capture-message]");
    const finger = document.getElementById("capture-finger");
    const fingers = [...dialog.querySelectorAll("[data-finger]")];
    const progress = dialog.querySelector('[role="progressbar"]');
    const read = form.querySelector('[value="read"]');
    const start = form.querySelector('[value="start"]');
    const manual = form.querySelector('[value="manual"]');
    const cancel = form.querySelector('[value="cancel"]');
    const close = form.querySelector("[data-close]");
    const ok = form.querySelector("[data-ok]");
    const replacement = form.querySelector("[data-replacement]");
    const setup = form.querySelector("[data-slot-setup]");
    const slotHelp = form.querySelector("[data-slot-help]");
    const owner = form.querySelector("[data-owner-confirmation]");
    const manualGuide = form.querySelector("[data-manual-guide]");
    const manualSlot = form.querySelector("[data-manual-slot]");
    const blocker = form.querySelector("[data-blocker]");
    const blockerLink = form.querySelector("[data-blocker-link]");
    const blockerDescription = form.querySelector("[data-blocker-description]");
    const remoteCapture = dialog.dataset.remoteCapture !== "false";
    let mappingReady = dialog.dataset.mappingReady === "true";
    let operation;
    let cancelling = false;
    let busy = false;
    let running = false;
    let closed = false;
    let cancelRequested = false;
    let revision = 0;
    let polling = false;
    let finished = dialog.dataset.state === "saved";
    let recoveredSlot = dialog.dataset.state === "pending";
    let lockedFinger = finger.dataset.locked === "true";

    function buttons() {
        const scanning = Boolean(operation) || running;
        const blocked = busy || scanning || cancelling || cancelRequested || finished || closed;
        const cannotPrepare = blocked || !mappingReady || recoveredSlot || !finger.value;
        start.disabled = cannotPrepare || !remoteCapture;
        if (manual) manual.disabled = cannotPrepare;
        read.disabled = blocked;
        ok.disabled = !finished;
        cancel.disabled = cancelling;
        close.disabled = cancelling;
        for (const node of fingers) {
            node.setAttribute("aria-checked", String(node.dataset.finger === finger.value));
            node.setAttribute("aria-disabled", String(lockedFinger || scanning || cancelling || finished));
        }
    }

    function choose(node) {
        if (node.getAttribute("aria-disabled") !== "true") {
            finger.value = node.dataset.finger;
            mappingReady = node.dataset.slotReady === "true";
            slotHelp.hidden = mappingReady;
            if (!busy) {
                status.textContent = mappingReady ? "Ready" : "Finger-slot setup required";
                message.textContent = mappingReady ? "Ready to start." : "Configure the selected finger before starting.";
            }
            if (setup) {
                const url = new URL(setup.href);
                url.searchParams.set("finger", finger.value);
                setup.href = url;
            }
            buttons();
        }
    }

    fingers.forEach((node, index) => {
        node.addEventListener("click", () => choose(node));
        node.addEventListener("keydown", event => {
            if (event.key === " " || event.key === "Enter") {
                event.preventDefault();
                choose(node);
            } else if (["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"].includes(event.key)) {
                event.preventDefault();
                const direction = ["ArrowRight", "ArrowDown"].includes(event.key) ? 1 : -1;
                const next = fingers[(index + direction + fingers.length) % fingers.length];
                next.focus();
                choose(next);
            }
        });
    });

    function display(data, initial = false) {
        finished = data.saved && data.verified;
        recoveredSlot = data.read_only ?? (data.verified && !data.saved);
        busy = Boolean(data.busy);
        running = Boolean(data.running);
        closed = Boolean(data.closed);
        cancelRequested = Boolean(data.cancel_requested);
        dialog.dataset.state = data.state;
        if (!initial || busy || running) {
            status.textContent = data.cancelling ? "Cancelling…" : data.state === "ready" && !busy && !finger.value
                ? "Choose a finger" : data.label;
            message.textContent = data.state === "waiting" && running && !data.cancelling
                ? "Place your finger on the device" : data.message;
        }
        if (blocker) {
            blocker.hidden = !data.blocker;
            if (data.blocker) {
                blockerLink.href = data.blocker.url;
                blockerDescription.textContent = data.blocker.description;
            }
        }
        if (data.state === "waiting") progress.removeAttribute("aria-valuenow");
        else progress.setAttribute("aria-valuenow", finished ? "1" : "0");
        replacement.hidden = !data.replacement_required;
        owner.hidden = !data.owner_confirmation_required;
        manualGuide.hidden = data.state !== "manual";
        if (data.slot !== null) manualSlot.textContent = data.slot;
        read.hidden = !data.read_allowed;
        if (data.finger) {
            finger.value = data.finger;
            lockedFinger = true;
            mappingReady = true;
        }
        for (const field of ["registered", "verified", "saved"]) {
            dialog.querySelector("[data-" + field + "]").textContent = data[field] ? "Yes" : "Pending";
        }
        buttons();
    }

    async function send(data) {
        const response = await fetch(url, {method: "POST", body: data});
        if (!response.ok || response.redirected) throw new Error();
        return response.json();
    }

    function leave() {
        window.location.assign(dialog.dataset.employeeUrl);
    }

    async function cancelCapture() {
        if (finished || closed) return leave();
        if (cancelling) return;
        const data = new FormData(form, cancel);
        revision++;
        cancelling = true;
        buttons();
        try {
            const result = await send(data);
            revision++;
            cancelling = result.cancelling;
            display(result);
            if (result.state === "cancelled" || result.saved) return leave();
        } catch {
            message.textContent = "Unable to cancel. Check the connection and try again.";
            cancelling = false;
        } finally {
            buttons();
        }
    }

    form.addEventListener("submit", async event => {
        event.preventDefault();
        const submitter = event.submitter;
        if (!submitter) return;
        if (submitter === cancel) return cancelCapture();
        if (operation || cancelling || finished || submitter.disabled) return;
        const data = new FormData(form, submitter);
        const job = {};
        operation = job;
        revision++;
        status.textContent = submitter === start ? "Starting enrollment…" : "Checking the terminal…";
        message.textContent = "";
        buttons();
        let result;
        try {
            result = await send(data);
        } catch {
            status.textContent = "Enrollment request interrupted";
            message.textContent = "The request was interrupted. Check the dialog status before retrying.";
        } finally {
            revision++;
            operation = null;
            buttons();
        }
        if (result) {
            const wasCancelling = cancelling || cancelRequested;
            cancelling = result.cancelling;
            display(result);
            if (wasCancelling && (result.closed || result.saved)) leave();
        }
    });
    setInterval(async () => {
        if (polling || !(operation || busy || running || cancelling)) return;
        const stamp = revision;
        polling = true;
        try {
            const response = await fetch(url + "?status=1");
            if (!response.ok || response.redirected) return;
            const result = await response.json();
            if (stamp !== revision || (operation && !result.running && !result.cancelling)) return;
            const wasCancelling = cancelling;
            cancelling = result.cancelling;
            display(result);
            if (wasCancelling && (result.closed || result.saved)) leave();
        } catch {
            // Keep the last known state until a status request succeeds.
        } finally {
            polling = false;
        }
    }, 600);
    close.addEventListener("click", cancelCapture);
    ok.addEventListener("click", leave);
    dialog.addEventListener("cancel", event => {
        event.preventDefault();
        cancelCapture();
    });
    const initial = document.getElementById("fingerprint-status");
    if (initial) display(JSON.parse(initial.textContent), true);
    else buttons();
    if (dialog.open && typeof dialog.showModal === "function") {
        dialog.close();
        dialog.showModal();
    }
})();
