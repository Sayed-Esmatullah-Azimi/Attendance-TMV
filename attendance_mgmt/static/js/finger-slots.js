for (const form of document.querySelectorAll("[data-finger-slot-editor]")) {
    const fields = [...form.querySelectorAll(".slot-field select")];
    const count = form.querySelector("[data-slot-count]");
    function updateCount() {
        const configured = fields.filter(field => field.value !== "").length;
        count.textContent = `${configured} of ${fields.length} fingers configured`;
    }
    form.addEventListener("change", updateCount);
    updateCount();
}

const approvalForm = document.querySelector("[data-approve-global]");
approvalForm?.addEventListener("submit", async event => {
    event.preventDefault();
    if (typeof Swal === "undefined") return;
    const result = await Swal.fire({
        title: "Approve Global Mapping for All Devices?",
        text: "Left hand slots 0–4 and right hand slots 5–9 will apply to every registered device. Physical verification results remain separate. Existing fingerprints and known conflicts are preserved.",
        icon: "warning",
        showCancelButton: true,
        confirmButtonText: "Approve all devices",
        confirmButtonColor: "#187443"
    });
    if (result.isConfirmed) approvalForm.submit();
});

const globalMode = document.getElementById("id_use_global_finger_slots");
const preview = document.querySelector("[data-device-slot-preview]");
if (globalMode && preview) {
    function showSelectedMode() {
        preview.querySelector("[data-global-slot-preview]").hidden = !globalMode.checked;
        preview.querySelector("[data-custom-slot-preview]").hidden = globalMode.checked;
    }
    globalMode.addEventListener("change", showSelectedMode);
    showSelectedMode();
}

const inventory = document.querySelector(".slot-inventory");
if (inventory?.querySelector("[data-check-all]")) {
    const progress = inventory.querySelector("[data-check-progress]");
    const table = inventory.querySelector(".slot-table");
    const csrf = document.querySelector("[name=csrfmiddlewaretoken]").value;

    async function run(queue) {
        const total = queue.length;
        let done = 0;
        const failures = new Map();
        const disable = value => inventory.querySelectorAll("button").forEach(b => b.disabled = value);
        disable(true);
        progress.textContent = "Checking…";
        async function worker() {
            while (queue.length) {
                const {url, body} = queue.shift();
                const button = [...table.querySelectorAll("[data-check]")].find(b => b.dataset.check === url);
                const result = button.parentElement.querySelector("[data-check-result]");
                result.textContent = "Checking…";
                try {
                    const response = await fetch(url, {
                        method: "POST", body, headers: {"X-CSRFToken": csrf}, redirect: "error"
                    });
                    const data = await response.json();
                    if (!response.ok) failures.set(url, data.error || "Retry required.");
                } catch {
                    failures.set(url, "Request failed. Retry.");
                }
                result.textContent = failures.get(url) || "Done";
                progress.textContent = `${++done} / ${total}`;
            }
        }
        try {
            await Promise.all(Array.from({length: Math.min(4, total)}, worker));
            const response = await fetch(location.href, {cache: "no-store", redirect: "error"});
            const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
            const updated = fresh.querySelector(".slot-inventory table");
            if (!updated) throw new Error();
            table.replaceChildren(updated);
            for (const button of updated.querySelectorAll("[data-check]")) {
                const error = failures.get(button.dataset.check);
                if (error) button.parentElement.querySelector("[data-check-result]").textContent = error;
            }
            if (failures.size) progress.textContent += ` · ${failures.size} failed`;
        } catch {
            progress.textContent = "Refresh to see the latest results.";
        } finally {
            disable(false);
        }
    }
    inventory.addEventListener("click", event => {
        const button = event.target.closest("[data-check-all], [data-check]");
        if (!button) return;
        const buttons = button.dataset.check ? [button] : [...table.querySelectorAll("[data-check]")];
        run(buttons.map(b => ({url: b.dataset.check, body: new URLSearchParams({action: "check"})})));
    });
    inventory.addEventListener("submit", event => {
        event.preventDefault();
        const form = event.target;
        const body = new FormData(form);
        body.set("observation", event.submitter.value);
        run([{url: form.getAttribute("action"), body}]);
    });
}
