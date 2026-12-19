document.addEventListener("DOMContentLoaded", () => {
    const el = id => document.getElementById(id);
    const root = el("exchange");
    const local = JSON.parse(el("local-data").textContent);
    const selected = new Set();
    const active = ["Checking", "Running"];
    const tree = el("unit-tree");
    let job, state, rows = [], visible = [], branch, department, units, timer, generation = 0;
    const notify = text => window.appNotify("error", text);
    function node(tag, text) {
        const value = document.createElement(tag);
        value.textContent = text ?? "—";
        return value;
    }
    function metric(label, count) {
        el("stats").append(node("span", label + " · " + (count ?? "Unknown")));
    }
    function selection() {
        el("selected").textContent = selected.size + " selected";
        el("action").disabled = !selected.size;
    }
    function render() {
        const needle = el("find").value.trim().toLowerCase();
        visible = rows.filter(r => (!needle || [r.name,r.pin,r.employee,r.device].join(" ").toLowerCase().includes(needle))
            && (state !== "Local" || ((!branch || r.branch === branch) && (!units || units.has(r.department)))));
        const body = document.createDocumentFragment();
        for (const r of visible) {
            const tr = document.createElement("tr");
            const pick = tr.insertCell();
            if (r.selectable) {
                const box = document.createElement("input");
                box.type = "checkbox";
                box.checked = selected.has(r.key);
                box.setAttribute("aria-label", "Select " + r.name);
                box.onchange = () => { box.checked ? selected.add(r.key) : selected.delete(r.key); selection(); };
                pick.append(box);
            }
            const person = node("td", r.name);
            if (r.source || r.device) person.append(node("small",r.source || r.device));
            person.className = "person";
            tr.append(person);
            const yes = flag => flag == null ? "—" : flag ? "Yes" : "No";
            for (const value of [r.pin,r.uid,({0:"User",14:"Supervisor"})[r.privilege] ?? r.privilege,
                                 r.count ?? "Unknown",yes(r.card),yes(r.password),r.employee]) tr.append(node("td",value));
            const badge = node("span", r.status);
            badge.className = "exchange-badge";
            if (["Conflict","Unsupported","Offline","Failed"].includes(r.status)) badge.dataset.kind = "error";
            if (["Ready","Updated","Transferred","Downloaded","Already Synchronized"].includes(r.status)) badge.dataset.kind = "success";
            if (["Partial","Missing Fingerprints"].includes(r.status)) badge.dataset.kind = "warning";
            const status = tr.insertCell();
            status.append(badge);
            if (r.message) status.append(node("small", r.message));
            body.append(tr);
        }
        el("roster").replaceChildren(body);
        el("footnote").textContent = visible.length + " of " + rows.length + " records";
        selection();
    }
    function display(data) {
        job = data.id;
        state = data.state;
        rows = data.rows;
        const c = data.counts || {};
        const busy = active.includes(state);
        const total = rows.length, pending = data.pending || 0;
        const percent = total ? Math.floor(100 * (total - pending)/total) : 0;
        el("phase").textContent = ({Local:"Local Database", Checking:"Checking destinations",
            Running:"Copying to devices", Review:"Review destination compatibility",Finished:"Operation report"})[state] || state;
        el("notice").textContent = data.message || "";
        el("technical").textContent = data.backup ? "Database backup · " + data.backup : "";
        el("meter").hidden = !busy;
        if (busy && total) {
            const progress = percent;
            el("meter").value = progress;
            el("phase").textContent += " · " + progress + "%";
        } else el("meter").removeAttribute("value");
        el("choose").hidden = state !== "Local";
        el("cancel").hidden = el("resume").hidden = !busy;
        el("reload-list").disabled = busy;
        el("retry").hidden = busy || !(data.retry || c.Cancelled);
        el("confirm").hidden = state !== "Review" || !c.Ready;
        el("stats").replaceChildren();
        if (state !== "Local") {
            metric("Total", total);
            metric("Processed",total-pending);
            metric("Remaining",pending);
            for (const [key,count] of Object.entries(c)) if (key !== "Pending") metric(key,count);
            metric("Fingerprints saved",data.saved);
            metric("Missing fingerprints", c.Partial ? (data.missing || "Unknown") : data.missing);
        }
        render();
        if (busy) timer = setTimeout(() => request("status"), 1700);
    }
    async function request(action, params={}) {
        clearTimeout(timer);
        const version = ++generation;
        if (action !== "status") selected.clear();
        if (["check","confirm","retry"].includes(action)) {
            el("action").disabled = el("confirm").disabled = el("retry").disabled = true;
        }
        try {
            const response = await fetch(root.dataset.api, {method:"POST",headers:{"Content-Type":"application/json",
                "X-CSRFToken":root.querySelector("input[name=csrfmiddlewaretoken]").value},
                body:JSON.stringify({action,job,...params})});
            const data = await response.json();
            if (version !== generation) return;
            if (!response.ok) throw Error(data.error || "Request denied.");
            display(data);
            if (["Failed","Offline","Busy","Conflict"].includes(data.state)) notify(data.message || data.state);
            if (data.id && !document.querySelector('[data-job="' + data.id + '"]')) {
                const button = node("button", "View detailed report · " + new Date().toLocaleTimeString());
                button.className = "btn btn-secondary btn-sm";
                button.dataset.job = data.id;
                el("history").prepend(button);
            }
        } catch(error) {
            el("notice").textContent = error.message;
            notify(error.message);
            if (active.includes(state)) timer = setTimeout(() => request("status"), 4000);
            render();
        } finally {
            el("confirm").disabled = el("retry").disabled = false;
        }
    }
    function reset() {
        clearTimeout(timer);
        generation++;
        job = null;
        selected.clear();
        el("find").value = new URLSearchParams(location.search).get("employee") || "";
        display({state:"Local", rows:local});
    }
    tree.onclick = event => {
        const link = event.target.closest("a");
        if (!link) return;
        event.preventDefault();
        const group = link.closest("[data-branch]");
        group.open = true;
        tree.querySelector("[aria-current]")?.removeAttribute("aria-current");
        link.setAttribute("aria-current","true");
        branch = Number(group.dataset.branch);
        department = Number(new URL(link.href).searchParams.get("department"));
        const id = a => Number(new URL(a.href).searchParams.get("department"));
        units = department ? new Set([...link.closest("li").querySelectorAll("a")].map(id)) : null;
        const path = [];
        let current = link.closest("li");
        while (current) {
            path.unshift(current.querySelector("a").textContent);
            current = current.parentElement.closest("li");
        }
        el("unit-path").textContent = [group.querySelector("summary a").textContent,...path].join(" / ");
        selected.clear(); render();
    };
    el("unit-search").oninput = event => {
        const q = event.target.value.toLowerCase().trim();
        for (const item of tree.querySelectorAll("details,li")) {
            const name = item.closest("[data-branch]").querySelector("summary a").textContent;
            item.hidden = !(name + " " + item.textContent).toLowerCase().includes(q);
            if (q && !item.hidden && item.tagName === "DETAILS") item.open = true;
        }
    };
    el("clear-unit").onclick = () => {
        branch = units = department = null;
        tree.querySelector("[aria-current]")?.removeAttribute("aria-current");
        el("unit-path").textContent = "All branches";
        selected.clear(); render();
    };
    el("find").oninput = render;
    el("select").onclick = () => {visible.filter(r => r.selectable).forEach(r => selected.add(r.key)); render();};
    el("clear").onclick = () => {selected.clear(); render();};
    el("action").onclick = () => {
        const devices = [...document.querySelectorAll("#targets input:checked")].map(i => Number(i.value));
        if (!devices.length) return notify("Choose a destination.");
        request("check",{keys:[...selected],devices});
    };
    el("confirm").onclick = async () => {
        if (await window.appAlerts.ask({title:"Copy verified registrations?", label:"Copy to devices",
            message:rows.filter(r => r.status === "Ready").length + " compatible registrations. Keep all local data."}))
            request("confirm",{confirmed:true});
    };
    for (const action of ["cancel","retry","resume"]) el(action).onclick = () => request(action);
    el("history").onclick = event => {
        if (event.target.dataset.downloadUrl) {
            const token = root.querySelector("[name=csrfmiddlewaretoken]").value;
            window.employeeDownload.report(event.target.dataset.downloadUrl, token, event.target.dataset.job)
                .catch(error => notify(error.message));
            return;
        }
        if (event.target.dataset.job) {selected.clear(); request("status",{job:event.target.dataset.job});}
    };
    el("reload-list").onclick = reset;
    reset();
});
