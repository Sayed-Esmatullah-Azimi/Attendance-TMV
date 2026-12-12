(() => {
    const section = document.getElementById("fingerprint-target");
    const form = section.closest("form");
    const branch = form.elements.namedItem("branch");
    const select = document.getElementById("fingerprint-device");
    const enroll = form.querySelector('[value="save_enroll"]');
    const status = section.querySelector("[data-terminal-status]");
    const label = section.querySelector("[data-terminal-label]");
    const checked = section.querySelector("[data-terminal-checked]");
    const details = section.querySelector("[data-terminal-message]");
    const slotMode = section.querySelector("[data-terminal-slot-mode]");
    const retry = section.querySelector("[data-terminal-retry]");
    const pickerState = section.querySelector("[data-picker-state]");
    const pickerRetry = section.querySelector("[data-picker-retry]");
    const unassigned = section.querySelector("[data-unassigned-help]");
    let activeCheck;
    let activeLoad;

    async function request(url, controller) {
        const body = new FormData();
        body.set("csrfmiddlewaretoken", form.elements.namedItem("csrfmiddlewaretoken").value);
        body.set("branch", branch.value);
        body.set("employee", section.dataset.employee);
        const response = await fetch(url, {method: "POST", body, signal: controller.signal});
        if (!response.ok || response.redirected) throw new Error();
        return response.json();
    }

    function clearStatus() {
        activeCheck?.abort();
        enroll.disabled = true;
        status.textContent = "";
        checked.textContent = "";
        checked.removeAttribute("datetime");
        details.textContent = "";
        slotMode.textContent = "";
        label.textContent = "";
        retry.hidden = true;
    }

    async function check() {
        clearStatus();
        const option = select.selectedOptions[0];
        if (!option?.value) return;
        const controller = new AbortController();
        activeCheck = controller;
        label.textContent = option.textContent.trim();
        status.textContent = "Checking…";
        try {
            const result = await request(option.dataset.checkUrl, controller);
            if (controller.signal.aborted) return;
            status.textContent = result.busy ? "Device busy" : result.connected ? "Connected" : "Disconnected";
            checked.dateTime = result.checked_at;
            checked.textContent = new Date(result.checked_at).toLocaleString();
            details.textContent = result.message;
            slotMode.textContent = `· ${result.mapping_mode} configuration`;
            retry.hidden = result.connected;
            enroll.disabled = !result.connected && !result.busy;
        } catch {
            if (controller.signal.aborted) return;
            status.textContent = "Unable to check status";
            retry.hidden = false;
        }
    }

    async function loadChoices() {
        activeLoad?.abort();
        clearStatus();
        const controller = new AbortController();
        activeLoad = controller;
        const previous = select.value;
        select.disabled = true;
        select.replaceChildren(new Option("Select a terminal", ""));
        pickerState.textContent = "Loading devices…";
        pickerRetry.hidden = true;
        try {
            const result = await request(section.dataset.optionsUrl, controller);
            if (controller.signal.aborted) return;
            for (const device of result.devices) {
                const option = new Option(device.label, device.id);
                option.dataset.checkUrl = device.check_url;
                select.add(option);
            }
            if ([...select.options].some(option => option.value === previous)) select.value = previous;
            select.disabled = false;
            pickerState.textContent = result.empty;
            unassigned.hidden = !result.unassigned;
            check();
        } catch {
            if (controller.signal.aborted) return;
            pickerState.textContent = "Could not load devices";
            pickerRetry.hidden = false;
        }
    }

    branch.addEventListener("change", loadChoices);
    select.addEventListener("change", check);
    retry.addEventListener("click", check);
    pickerRetry.addEventListener("click", loadChoices);
    check();
})();
