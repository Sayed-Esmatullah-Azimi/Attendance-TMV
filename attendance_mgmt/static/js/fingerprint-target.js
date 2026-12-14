(() => {
    const section = document.getElementById("fingerprint-target");
    const form = section.closest("form");
    const branch = form.elements.branch;
    const select = form.elements.fingerprint_device;
    const enroll = form.querySelector('[value="save_enroll"]');
    const status = section.querySelector("[data-terminal-status]");
    const retry = section.querySelector("[data-terminal-retry]");
    let devices = JSON.parse(document.getElementById("scan-options").textContent);
    let loading;
    let checking;

    async function request(url, controller) {
        const body = new FormData();
        body.set("csrfmiddlewaretoken", form.elements.csrfmiddlewaretoken.value);
        body.set("branch", branch.value);
        body.set("employee", section.dataset.employee);
        const response = await fetch(url, {method: "POST", body, signal: controller.signal});
        if (!response.ok || response.redirected) throw Error();
        return response.json();
    }

    async function check() {
        checking?.abort();
        enroll.disabled = retry.hidden = true;
        const device = devices.find(item => item.id === select.value);
        status.textContent = "";
        if (!device) return;
        const controller = checking = new AbortController();
        status.textContent = "Checking connection…";
        try {
            const result = await request(device.check_url, controller);
            if (controller.signal.aborted) return;
            status.textContent = result.connected ? "Connected" : result.busy ? "Device busy" :
                "Device offline. You can still save the employee.";
            retry.hidden = result.connected;
            enroll.disabled = !result.connected && !result.busy;
        } catch {
            if (controller.signal.aborted) return;
            status.textContent = "Could not check the device.";
            retry.hidden = false;
        }
    }

    function choose() {
        const selected = new Set([...form.querySelectorAll("[data-assigned]")].map(row => row.dataset.assigned));
        for (const input of form.querySelectorAll('[name="remove_devices"]:checked')) selected.delete(input.value);
        for (const input of form.querySelectorAll('[name="add_devices"]:checked:enabled')) selected.add(input.value);
        const available = devices.filter(device => selected.has(device.id));
        const previous = select.value;
        select.replaceChildren(...available.map(device => new Option(device.label, device.id)));
        if (available.some(device => device.id === previous)) select.value = previous;
        section.querySelector("[data-scanner]").hidden = available.length < 2;
        check();
    }

    async function load() {
        loading?.abort();
        checking?.abort();
        devices = [];
        choose();
        const controller = loading = new AbortController();
        try {
            const result = await request(section.dataset.optionsUrl, controller);
            if (controller.signal.aborted) return;
            devices = result.devices;
            choose();
        } catch {
            if (controller.signal.aborted) return;
            status.textContent = "Unable to load devices.";
            retry.hidden = false;
        }
    }
    branch.addEventListener("change", load);
    select.addEventListener("change", check);
    form.addEventListener("change", event => {
        if (["add_devices", "remove_devices"].includes(event.target.name)) choose();
    });
    retry.addEventListener("click", () => devices.length ? check() : load());
    choose();
})();
