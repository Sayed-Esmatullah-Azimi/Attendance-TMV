(() => {
    const element = id => document.getElementById(id);
    const root = element("transfer");
    const selected = new Set();
    const connections = {};
    const columns = {
        name: "Name", pin: "User ID", department: "Department", role: "Role",
        fingers: "Fingerprints", result: "Status"
    };
    let rows = [], filtered = [], page = 1, sort = "name", direction = 1;
    let job, running = false, cancelling = false, confirming = false;
    const alerts = window.appAlerts;

    function problem(message = "") {
        element("problem").textContent = message;
        element("problem").hidden = !message;
        if (message) element("problem").scrollIntoView({block: "nearest"});
    }

    async function request(action, payload = {}) {
        const response = await fetch(root.dataset.api, {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-CSRFToken": root.querySelector("[name=csrfmiddlewaretoken]").value},
            body: JSON.stringify({action, id: job?.id, ...payload})
        });
        if (response.status === 403) throw Error("Access denied. Check permissions.");
        if (!response.headers.get("content-type")?.includes("application/json")) throw Error("Reconnect or sign in again.");
        const data = await response.json();
        if (!response.ok) throw Error(data.error);
        return data;
    }

    function cells(row, values) {
        for (const value of values) {
            row.insertCell().textContent = typeof value === "boolean" ? (value ? "Yes" : "No") : value === 0 ? 0 : value || "—";
        }
    }

    function updateSelection() {
        element("selected").textContent = selected.size + " selected";
        element("preview").disabled = !selected.size || !connections.Destination || !connections.Source ||
            !root.querySelector("[name=operation]:checked:enabled");
    }

    function draw(reset = false) {
        if (reset) page = 1;
        const query = element("search").value.trim().toLowerCase();
        filtered = rows.filter(row =>
            [row.name, row.employee, row.pin].some(value => String(value ?? "").toLowerCase().includes(query)) &&
            ["branch", "department"].every(key => !element(key).value || element(key).value === row[key])
        ).sort((left, right) => direction * String(left[sort] ?? "").localeCompare(String(right[sort] ?? ""), undefined, {numeric:true}));
        const pages = Math.max(1, Math.ceil(filtered.length / 20));
        element("page").textContent = page + " / " + pages + " · " + filtered.length + " records";
        element("previous").disabled = page === 1;
        element("next").disabled = page >= pages;
        const body = element("people");
        body.replaceChildren();
        for (const person of filtered.slice((page - 1) * 20, page * 20)) {
            const row = body.insertRow();
            const box = document.createElement("input");
            box.type = "checkbox";
            box.setAttribute("aria-label", "Select " + person.name);
            box.checked = selected.has(person.key);
            box.disabled = !person.key;
            box.onchange = () => {
                if (box.checked) selected.add(person.key);
                else selected.delete(person.key);
                updateSelection();
            };
            row.insertCell().append(box);
            cells(row, Object.keys(columns).map(key => person[key]));
            const details = document.createElement("details");
            const summary = document.createElement("summary");
            summary.textContent = "More";
            details.append(summary);
            for (const [label, value] of [["Employee ID", person.employee], ["Branch", person.branch],
                ["Verification", person.mode], ["Card", person.card], ["Password", person.password], ["Enrollment", person.enrollment]]) {
                const line = document.createElement("div");
                line.textContent = label + " · " + (typeof value === "boolean" ? (value ? "Yes" : "No") : value ?? "—");
                details.append(line);
            }
            row.cells[1].append(details);
        }
        updateSelection();
    }

    function roster(data) {
        rows = data.rows;
        for (const key of ["branch", "department"]) {
            const options = [...new Set(rows.map(row => row[key]).filter(Boolean))].sort();
            element(key).replaceChildren(new Option("All", ""), ...options.map(value => new Option(value, value)));
        }
        if (root.dataset.employee) {
            const matches = rows.filter(row => row.key && String(row.employee) === root.dataset.employee);
            if (matches.length === 1) selected.add(matches[0].key);
            else problem("No unique registration for this employee. Review the source and select manually.");
        }
        element("roster").hidden = false;
        draw(true);
    }

    function bindTerminal(panel) {
        const input = panel.querySelector("input");
        const button = panel.querySelector("button");
        const status = panel.querySelector("span");
        const reading = panel.querySelector(".read-status");
        const warnings = panel.querySelector("details");
        const source = input.id === "Source";
        const options = Array.from(element("terminals").options);
        const match = () => options.find(option => option.value === input.value);
        function clear() {
            delete connections[input.id];
            status.textContent = "Choose a device";
            status.className = "";
            reading.textContent = "";
            warnings.hidden = true;
            warnings.querySelector("ul").replaceChildren();
            button.hidden = true;
            if (source) {
                selected.clear();
                element("roster").hidden = true;
            }
            updateSelection();
        }
        async function connect() {
            if (button.disabled) return;
            clear();
            problem();
            const option = match();
            if (!option) return problem("Choose a device from the suggestions.");
            const other = () => connections[source ? "Destination" : "Source"];
            if (other()?.ip === option.dataset.ip) return problem("Choose two different terminals.");
            button.disabled = input.disabled = true;
            status.textContent = "Connecting…";
            reading.textContent = "Reading employees and fingerprints…";
            try {
                const data = await request("connect", {device:option.dataset.id, source});
                status.className = data.connected ? "online" : "";
                status.textContent = !data.connected ? "Disconnected" :
                    data.warnings.length ? "Connected with data warnings" : "Connected";
                reading.textContent = data.readError || (data.users + " users · Fingerprints read" + (source ? "" :
                    " · Free users: " + (data.userSpace ?? "unknown") + " · Free fingerprints: " + (data.fingerSpace ?? "unknown")));
                if (data.warnings.length) {
                    warnings.hidden = false;
                    warnings.querySelector("summary").textContent = "Fingerprint warnings (" + data.warnings.length + ")";
                    for (const message of data.warnings) {
                        const entry = document.createElement("li");
                        entry.textContent = message;
                        warnings.querySelector("ul").append(entry);
                    }
                }
                if (!data.connected || data.readError) {
                    if (source && data.rows.length) roster(data);
                    button.textContent = "Retry";
                    return;
                }
                if (other()?.identity === data.identity) throw Error("These devices share the same serial number.");
                connections[input.id] = {...option.dataset, identity:data.identity};
                if (source) roster(data);
                button.hidden = true;
            } catch (error) {
                if (!status.classList.contains("online")) status.textContent = "Connection unconfirmed";
                reading.textContent = error.message;
                button.textContent = "Retry";
                problem(error.message);
            } finally {
                button.disabled = input.disabled = false;
                button.hidden = Boolean(connections[input.id]);
                updateSelection();
            }
        }
        input.oninput = () => {
            clear();
            if (match()) connect();
        };
        button.onclick = connect;
        const initial = options.find(option => option.hasAttribute("data-selected"));
        if (source && initial) {
            input.value = initial.value;
            connect();
        }
    }

    function render(data) {
        job = data;
        if (element("setup")) element("setup").hidden = true;
        element("review").hidden = false;
        const preview = job.status === "Preview";
        const active = job.status === "Running";
        const move = job.operation === "move";
        const counts = job.counts;
        const percent = Math.floor(counts.done * 100 / counts.total);
        element("heading").textContent = (move ? "Move" : "Copy") + " · " + job.source + " → " + job.destination + " · " + job.status;
        element("notice").hidden = !move || !(preview || active || counts.failed);
        element("counts").textContent = (preview ?
            "Selected " + counts.total + " · Ready " + counts.ready :
            "Processed " + counts.done + " / " + counts.total + " (" + percent + "%) · Successful " + counts.successful +
            " · Failed " + counts.failed + " · Skipped " + counts.skipped) +
            " · Fingerprints " + counts.fingerprints + " · Already synchronized " + counts.synchronized +
            " · Conflicts " + counts.conflicts + " · Unsupported " + counts.unsupported;
        element("progress").hidden = preview;
        element("progress").value = counts.done / counts.total;
        element("permalink").href = job.url;
        const confirm = element("confirm");
        confirm.hidden = !job.owner || running || (!preview && !active && !(job.retry && counts.failed));
        confirm.textContent = preview ? (move ? "Confirm Move" : "Confirm Copy") : active ? "Resume" : "Retry Failed";
        confirm.disabled = preview && !(counts.ready + counts.synchronized);
        element("cancel").hidden = !job.owner || !(preview || active);
        element("cancel").disabled = cancelling;
        element("cancel").textContent = cancelling ? "Cancelling…" : active ? "Cancel after current employee" : "Cancel";
        const body = element("results");
        body.replaceChildren();
        for (const item of job.items) {
            const row = body.insertRow();
            row.toggleAttribute("data-issue", Boolean(item.message));
            cells(row, [item.employee, item.pin, item.name, item.status, item.message]);
        }
    }

    async function process() {
        if (running || confirming) return;
        const action = job.status === "Preview" ? "confirm" : job.status === "Running" ? "status" : "retry";
        confirming = true;
        try {
            if (!await alerts.confirmTransfer(job)) return;
        } finally {
            confirming = false;
        }
        running = true;
        problem();
        render(job);
        try {
            render(await request(action, {operation:job.operation}));
            while (job.status === "Running" && !cancelling) {
                let waiting = true;
                let polling = false;
                const timer = setInterval(async () => {
                    if (polling) return;
                    polling = true;
                    try {
                        const data = await request("status");
                        if (waiting) render(data);
                    } catch {} finally { polling = false; }
                }, 1200);
                try {
                    render(await request("next", {item:job.current}));
                } finally {
                    waiting = false;
                    clearInterval(timer);
                }
            }
            if (cancelling && job.status === "Running") render(await request("cancel"));
            if (job.counts.failed) {
                const reason = job.items.find(item => ["Failed", "Source removal pending"].includes(item.status))?.message;
                alerts.error(job.counts.failed + " failed. " + (reason || "Review the employee results before retrying."));
            } else if (job.status === "Completed") {
                alerts.success(job.operation === "move" ? "Employee transfer completed." : "Employee copy completed.");
            } else if (job.status === "Completed with issues") {
                alerts.warning("Some registrations were skipped. Review the employee results.");
            }
        } catch (error) {
            problem(error.message + " Open transfer details to check the last saved state.");
            alerts.error(element("problem").textContent);
        } finally {
            running = cancelling = false;
            render(job);
        }
    }

    element("confirm").onclick = process;
    element("cancel").onclick = async () => {
        if (confirming || cancelling) return;
        if (running) {
            cancelling = true;
            render(job);
            return;
        }
        try {
            const preview = job.status === "Preview";
            render(await request("cancel"));
            if (preview && element("setup")) {
                element("review").hidden = true;
                element("setup").hidden = false;
            }
        } catch (error) { problem(error.message); }
    };
    if (root.dataset.job) {
        request("status", {id:root.dataset.job}).then(render).catch(error => problem(error.message));
        return;
    }
    for (const [key, label] of Object.entries(columns)) {
        const heading = document.createElement("th");
        const button = document.createElement("button");
        button.textContent = label;
        button.onclick = () => {
            direction = sort === key ? -direction : 1;
            sort = key;
            root.querySelectorAll("[aria-sort]").forEach(node => node.removeAttribute("aria-sort"));
            heading.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
            draw(true);
        };
        heading.append(button);
        element("columns").append(heading);
    }
    let searchTimer;
    element("search").oninput = () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => draw(true), 120);
    };
    for (const key of ["branch", "department"]) element(key).oninput = () => draw(true);
    root.querySelectorAll("[name=operation]").forEach(input => input.onchange = updateSelection);
    element("previous").onclick = () => { page--; draw(); };
    element("next").onclick = () => { page++; draw(); };
    element("all").onclick = () => { filtered.forEach(row => row.key && selected.add(row.key)); draw(); };
    element("none").onclick = () => { selected.clear(); draw(); };
    if (!root.querySelector("[name=operation]:checked:enabled")) {
        const allowed = root.querySelector("[name=operation]:enabled");
        if (allowed) allowed.checked = true;
        updateSelection();
    }
    element("preview").onclick = async () => {
        problem();
        element("preview").disabled = true;
        const closeLoading = alerts.loading("Checking transfer details…");
        try {
            const {Source, Destination} = connections;
            render(await request("preview", {operation:root.querySelector("[name=operation]:checked").value,
                source:Source.id, destination:Destination.id, keys:[...selected], identities:[Source.identity, Destination.identity]}));
            if (job.owner && !element("confirm").disabled && !job.counts.conflicts && !job.counts.unsupported
                    && job.counts.ready + job.counts.synchronized === job.counts.total) {
                closeLoading();
                await process();
            }
        } catch (error) {
            problem(error.message);
            alerts.error(error.message);
        } finally {
            closeLoading();
            updateSelection();
        }
    };
    root.querySelectorAll(".terminal").forEach(bindTerminal);
})();
