(() => {
    const root = document.getElementById("department-transfer");
    const el = id => document.getElementById(id);
    const out = root.dataset.operation === "out";
    const device = el("copy-device"), copy = el("copy-employees"), members = el("members");
    const tree = root.querySelector(".department-tree"), bar = root.querySelector("progress");
    const phase = el("phase"), review = el("exceptions");
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    const selected = new Map();
    let ticket, ticketUrl, scope, eligibleTotal = 0, busy = false, generation = 0;

    function update() {
        copy.disabled = busy || !device.value || !scope || !selected.size || (!out && !ticket);
    }

    async function request(action, payload = {}) {
        const headers = {"X-CSRFToken":csrf};
        if (out) headers["Content-Type"] = "application/json";
        const response = await fetch(out ? root.dataset.api : device.selectedOptions[0].dataset.url, {
            method:"POST", mode:"same-origin", headers,
            body:out ? JSON.stringify({action, ...payload}) : new URLSearchParams({action, ...payload})
        });
        if (response.redirected) throw Error("Please sign in again.");
        const data = await response.json();
        if (!response.ok) throw Error(data.error || "Unable to check the operation.");
        return data;
    }

    async function releaseUrl(url, value) {
        if (!url || !value) return;
        await fetch(url, {method:"POST", mode:"same-origin", headers:{"X-CSRFToken":csrf},
            body:new URLSearchParams({action:"release", ticket:value})}).catch(() => {});
    }
    async function releaseTicket() {
        const value = ticket, url = ticketUrl;
        ticket = ticketUrl = null;
        await releaseUrl(url, value);
    }
    window.addEventListener("pagehide", () => { if (!busy) releaseTicket(); });

    device.onchange = async () => {
        if (out) { update(); return; }
        ++generation;
        await releaseTicket();
        selected.clear();
        eligibleTotal = 0;
        update();
        const status = el("connection");
        status.dataset.state = "";
        status.textContent = device.value ? "Select a destination department" : "No device selected";
        el("total").textContent = "?";
        if (device.value && scope) loadMembers();
    };

    async function loadMembers(person) {
        const version = ++generation;
        selected.clear();
        update();
        const search = el("member-search"), list = el("member-list"), summary = el("selection");
        members.inert = true;
        search.value = "";
        summary.textContent = "Loading employees…";
        list.replaceChildren();
        try {
            let rows;
            if (out) {
                ({rows} = await request("members", scope));
            } else {
                await releaseTicket();
                const url = device.selectedOptions[0]?.dataset.url;
                const data = await request("employees", scope);
                if (version !== generation) {
                    await releaseUrl(url, data.ticket);
                    return;
                }
                ticket = data.ticket;
                ticketUrl = url;
                rows = data.employees.map(([pin, name], key) => ({key, pin, name,
                    group:data.info[key].group, reason:data.info[key].reason,
                    selectable:["existing", "new"].includes(data.info[key].group),
                    fingerDisplay:data.empty_fingers ? "0" : data.info[key].fingers ?? "—"}));
                eligibleTotal = rows.filter(row => row.selectable).length;
                el("total").textContent = rows.length;
                el("connection").textContent = "Connected · " + eligibleTotal + " eligible";
                el("connection").dataset.state = "connected";
                const warnings = el("device-review"), list = warnings.querySelector("ul");
                list.replaceChildren();
                for (const row of rows.filter(item => !item.selectable)) {
                    const item = document.createElement("li");
                    item.textContent = [row.pin, row.name, row.reason].filter(Boolean).join(" · ");
                    list.append(item);
                }
                warnings.hidden = !list.children.length;
                warnings.querySelector("summary").textContent = list.children.length + " users needing review";
                warnings.open = false;
            }
            if (version !== generation) return;
            const items = [];
            function describe() {
                summary.textContent = rows.length ? selected.size + " selected" : "No employees";
                update();
            }
            for (const row of rows) {
                const tr = list.insertRow();
                const box = document.createElement("input");
                box.type = "checkbox";
                box.setAttribute("aria-label", "Select " + row.name);
                box.disabled = !row.selectable;
                function choose(value) {
                    box.checked = value && row.selectable;
                    if (box.checked) selected.set(row.key, row);
                    else selected.delete(row.key);
                }
                choose(out ? row.employee === person : row.selectable);
                box.onchange = () => { choose(box.checked); describe(); };
                tr.insertCell().append(box);
                row.pinCell = tr.insertCell();
                row.pinCell.textContent = row.pin || "—";
                tr.insertCell().textContent = row.name;
                const cell = tr.insertCell(), stats = row.fingerprints;
                cell.textContent = !out ? row.fingerDisplay : stats && stats["Total Stored"] ?
                    [stats["Total Stored"] + " stored", stats["Ready for Transfer"] + " ready",
                     ...["Pending Verification", "Invalid", "Incompatible"].filter(key => stats[key])
                        .map(key => stats[key] + " " + key.toLowerCase())].join(" · ") : "0";
                if (stats) cell.title = Object.entries(stats).map(([label, n]) => label + " " + n).join("\n");
                items.push({tr, choose, row});
            }
            search.oninput = () => {
                const query = search.value.trim().toLowerCase();
                for (const {row, tr} of items)
                    tr.hidden = ![row.employee, row.pin, row.name].join(" ").toLowerCase().includes(query);
            };
            el("select-members").onclick = () => {
                for (const item of items) if (!item.tr.hidden) item.choose(true);
                describe();
            };
            el("clear-members").onclick = () => {
                for (const item of items) item.choose(false);
                describe();
            };
            describe();
        } catch (error) {
            if (version === generation) {
                summary.textContent = error.message;
                if (!out) { el("connection").textContent = error.message; el("connection").dataset.state = "error"; }
            }
        } finally {
            if (version === generation) members.inert = false;
        }
    }

    function select(link, person) {
        const group = link.closest("[data-branch]");
        const department = Number(new URL(link.href).searchParams.get("department"));
        if (!department) {
            group.open = !group.open;
            return;
        }
        scope = {branch:Number(group.dataset.branch), department};
        tree.querySelector("[aria-current]")?.removeAttribute("aria-current");
        link.setAttribute("aria-current", "true");
        const path = [];
        for (let li = link.closest("li"); li; li = li.parentElement.closest("li")) {
            path.unshift(li.querySelector("a").textContent);
            li.closest("details").open = true;
        }
        group.open = true;
        el("department-path").textContent = [group.querySelector("a").textContent, ...path].join(" / ");
        if (out || device.value) loadMembers(person);
        update();
    }
    tree.onclick = event => {
        const link = event.target.closest("a");
        if (!link) return;
        event.preventDefault();
        if (!busy) select(link);
    };

    async function restore() {
        async function process(action, payload) {
            let job = await request(action, payload);
            while (["Checking", "Running"].includes(job.state)) {
                phase.textContent = job.state === "Checking" ? "Checking device…" : "Copying employees…";
                bar.max = 2 * job.rows.length;
                bar.value = (job.state === "Checking" ? job.rows.length : bar.max) - job.pending;
                if (job.revalidation) {
                    const {device, done, total} = job.revalidation;
                    phase.textContent = "Verifying fingerprints on device #" + device +
                        (total ? " · " + done + "/" + total + " user reads" : " · Connecting…");
                    if (total) { bar.max = total; bar.value = done; }
                    else bar.removeAttribute("value");
                }
                await new Promise(resolve => setTimeout(resolve, 1500));
                job = await request("status", {job:job.id});
            }
            return job;
        }
        const pins = {};
        for (const row of selected.values()) {
            if (row.pin) continue;
            const pin = window.prompt("Enter a terminal PIN for " + row.name + " (employee " + row.employee + ")");
            if (pin === null) return;
            if (!pin.trim()) throw Error("Enter a valid terminal PIN.");
            pins[row.key] = pin.trim();
        }
        let result = await process("check", {...scope, pins, keys:[...selected.keys()], devices:[Number(device.value)]});
        if (result.state === "Review" && result.counts.Ready)
            result = await process("confirm", {job:result.id, confirmed:true});
        bar.value = bar.max;
        phase.textContent = "";
        for (const row of result.rows) {
            const member = selected.get(row.key);
            if (member && ["Transferred","Already Exists"].includes(row.status))
                member.pinCell.textContent = member.pin = row.pin;
        }
        const c = result.counts;
        const failed = result.rows.filter(row => !["Transferred","Already Exists"].includes(row.status));
        const warnings = result.rows.filter(row => row.warning);
        const lines = ["Copied · " + (c.Transferred || 0), "Already on device · " + (c["Already Exists"] || 0),
            "Skipped or failed · " + failed.length, "Verified fingerprints · " + result.saved];
        const pending = result.rows.reduce((n, row) => n + (row.pending_slots || 0), 0);
        if (pending) lines.push("Fingerprints pending verification · " + pending);
        if (warnings.length) lines.push("Credential warnings · " + warnings.length);
        await summary(result, lines, [...failed, ...warnings]);
    }

    async function summary(data, lines, exceptions) {
        const list = review.querySelector("ul");
        list.replaceChildren();
        for (const item of exceptions) {
            const li = document.createElement("li");
            li.textContent = [item.name, item.pin, item.reason || item.message || item.status].join(" · ");
            if (item.edit) {
                const edit = document.createElement("a");
                edit.href = item.edit;
                edit.textContent = "Review assignment";
                li.append(" ", edit);
            }
            list.append(li);
        }
        review.hidden = !exceptions.length;
        review.open = false;
        const failed = !["Finished", "Review"].includes(data.state);
        if (data.message) lines.push(data.message);
        const answer = await window.appAlerts.show({title:failed ? "Copy stopped" : "Copy complete",
            icon:failed ? "error" : exceptions.length ? "warning" : "success",
            text:lines.join("\n"), showCancelButton:!!exceptions.length, cancelButtonText:"Review exceptions",
            didOpen:popup => { popup.querySelector(".swal2-html-container").style.whiteSpace = "pre-line"; }});
        if (answer.dismiss === "cancel") {
            review.open = true;
            review.scrollIntoView({block:"nearest"});
        }
    }

    copy.onclick = async () => {
        if (busy || copy.disabled) return;
        busy = tree.inert = device.disabled = true;
        if (members) members.inert = true;
        review.hidden = true;
        bar.hidden = phase.hidden = false;
        bar.removeAttribute("value");
        update();
        try {
            if (out) return await restore();
            const data = await window.employeeDownload.run((action, job) =>
                request(action === "start" ? "selected" : action, job ? {job, review:1} :
                    {...scope, ticket, scope:selected.size === eligibleTotal ? "all" : "selected",
                     selected:JSON.stringify([...selected.keys()]), review:1}), bar, phase);
            ticket = ticketUrl = null;
            el("total").textContent = data.total;
            await window.employeeDownload.report(device.selectedOptions[0].dataset.url, csrf, data, true);
        } catch (error) {
            window.appNotify("error", error.message);
        } finally {
            busy = tree.inert = device.disabled = false;
            if (members) members.inert = false;
            bar.hidden = phase.hidden = true;
            if (!out && !ticket && device.value) await device.onchange();
            update();
        }
    };
    if (device.value) device.onchange();
    if (out && Number(root.dataset.employee)) {
        const link = [...tree.querySelectorAll("li a")].find(a =>
            a.closest("[data-branch]").dataset.branch === root.dataset.branch &&
            new URL(a.href).searchParams.get("department") === root.dataset.department);
        if (link) select(link, Number(root.dataset.employee));
    }
})();
