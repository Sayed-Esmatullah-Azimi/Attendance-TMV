const employeeFingers = document.querySelector("[data-employee-fingers]");
if (employeeFingers) {
    const records = JSON.parse(document.getElementById("employee-finger-records").textContent);
    const filter = employeeFingers.querySelector("[data-finger-device]");
    const count = employeeFingers.querySelector("[data-finger-count]");
    const popup = employeeFingers.querySelector("[data-finger-popup]");
    const fingers = [...employeeFingers.querySelectorAll("[data-finger]")];
    const labels = {
        verified: "Verified",
        pending: "Pending verification",
        invalid: "Invalid",
        none: "No fingerprint registered"
    };
    let activeFinger;
    let pinned = false;
    let hideTimer;

    function deviceRecords(finger) {
        return (records[finger.dataset.finger] || []).filter(
            record => !filter.value || String(record.deviceId) === filter.value
        );
    }

    function summary(rows) {
        const states = new Set(rows.map(row => row.state));
        const state = ["verified", "pending", "invalid"].find(value => states.has(value)) || "none";
        const label = states.size > 1 ? `${labels[state]} · Mixed device statuses` : labels[state];
        return {state, label};
    }

    function close() {
        clearTimeout(hideTimer);
        activeFinger?.setAttribute("aria-expanded", "false");
        activeFinger?.removeAttribute("aria-describedby");
        activeFinger = null;
        pinned = false;
        popup.hidden = true;
    }

    function place(finger) {
        const container = employeeFingers.getBoundingClientRect();
        const target = finger.getBoundingClientRect();
        const center = target.left - container.left + target.width / 2;
        popup.style.left = `${Math.max(8, Math.min(center - popup.offsetWidth / 2,
            container.width - popup.offsetWidth - 8))}px`;
        popup.style.top = `${target.bottom - container.top + 6}px`;
    }

    function show(finger, pin = false) {
        close();
        const rows = deviceRecords(finger);
        const title = document.createElement("strong");
        title.textContent = finger.dataset.label;
        const status = document.createElement("p");
        status.textContent = summary(rows).label;
        popup.replaceChildren(title, status);
        if (rows.length) {
            const list = document.createElement("ul");
            for (const row of rows) {
                const item = document.createElement("li");
                const device = document.createElement("strong");
                device.textContent = row.device;
                item.append(device, document.createElement("br"), `Slot ${row.slot} · ${labels[row.state]}`,
                    document.createElement("br"), `Last verification: ${row.verified || "None recorded"}`,
                    document.createElement("br"), `Transfer: ${row.transfer}`);
                list.append(item);
            }
            popup.append(list);
        }
        popup.hidden = false;
        activeFinger = finger;
        pinned = pin;
        finger.setAttribute("aria-expanded", "true");
        finger.setAttribute("aria-describedby", popup.id);
        place(finger);
    }

    function refresh() {
        close();
        let total = 0;
        for (const finger of fingers) {
            const {state, label} = summary(deviceRecords(finger));
            finger.dataset.state = state;
            finger.setAttribute("aria-label", `${finger.dataset.label}, ${label}`);
            if (state === "verified" || state === "pending") total++;
        }
        count.textContent = `${total}/10`;
    }

    function scheduleClose() {
        if (!pinned) hideTimer = setTimeout(close, 180);
    }

    for (const finger of fingers) {
        const toggle = () => {
            if (activeFinger === finger && pinned) close();
            else show(finger, true);
        };
        finger.addEventListener("pointerenter", event => {
            if (event.pointerType === "mouse" && !pinned) show(finger);
        });
        finger.addEventListener("pointerleave", scheduleClose);
        finger.addEventListener("focus", () => { if (!pinned) show(finger); });
        finger.addEventListener("blur", () => { if (activeFinger === finger) close(); });
        finger.addEventListener("click", toggle);
        finger.addEventListener("keydown", event => {
            if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                toggle();
            }
        });
    }
    popup.addEventListener("pointerenter", () => clearTimeout(hideTimer));
    popup.addEventListener("pointerleave", scheduleClose);
    document.addEventListener("pointerdown", event => {
        if (!event.target.closest("[data-finger-popup], [data-finger]")) close();
    });
    document.addEventListener("keydown", event => { if (event.key === "Escape") close(); });
    window.addEventListener("resize", () => { if (activeFinger) place(activeFinger); });
    filter.addEventListener("change", refresh);
    refresh();
}
