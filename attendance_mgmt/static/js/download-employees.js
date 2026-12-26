(() => {
    const standalone = document.querySelector("dialog.employee-download");
    let opening = false;

    function openPicker(dialog) {
        const find = selector => dialog.querySelector(selector);
        const form = find("form"), tree = find(".department-tree");
        const submit = find("[type=submit]"), close = find("[data-cancel]");
        const browse = find("[data-browse]"), status = find("[data-connection]");
        const review = find("[data-review]");
        const panels = [...dialog.querySelectorAll("[data-panel]")];
        const token = find("[name=csrfmiddlewaretoken]").value;
        let rows = [], ticket, branch, department, running = false, stopping = false, loading = false;
        const mode = () => find("[name=scope]:checked").value;
        const chosen = () => rows.filter(row => (row.group === "existing" || row.group === "new") &&
            (mode() === "all" || (mode() === "new" ? row.group === "new" : row.box?.checked)));

        function update() {
            const selection = chosen();
            find("[data-count]").textContent = selection.length + " selected";
            submit.disabled = running || !ticket || !department || !selection.length;
        }

        function manual() {
            find("[value=selected]").checked = true;
            update();
        }

        function filter(panel) {
            const term = panel.querySelector("input").value.toLocaleLowerCase().trim();
            let visible = 0;
            for (const row of panel.people) {
                row.tr.hidden = !row.text.includes(term);
                if (!row.tr.hidden) visible++;
            }
            const message = panel.querySelector("[data-empty]");
            message.hidden = !!visible;
            message.textContent = term ? "No matches" : "No users";
        }

        for (const panel of panels) {
            panel.people = [];
            const search = panel.querySelector("input");
            let filterTimer;
            search.oninput = () => {
                clearTimeout(filterTimer);
                filterTimer = setTimeout(() => filter(panel), 120);
            };
            search.onkeydown = event => { if (event.key === "Enter") event.preventDefault(); };
            for (const action of ["select","clear","invert"]) {
                panel.querySelector("[data-" + action + "]").onclick = () => {
                    if (action === "select" && mode() !== "selected") {
                        for (const row of rows) if (row.box) row.box.checked = false;
                    }
                    for (const row of panel.people) if (!row.tr.hidden)
                        row.box.checked = action === "invert" ? !row.box.checked : action === "select";
                    manual();
                };
            }
        }
        function applyMode() {
            if (mode() !== "selected") {
                for (const row of rows) if (row.box) row.box.checked = mode() === "all" || row.group === "new";
            } else {
                for (const row of rows) if (row.box) row.box.checked = false;
            }
            update();
        }
        for (const radio of dialog.querySelectorAll("[name=scope]")) radio.onchange = applyMode;

        function render(data) {
            rows = data.employees.map(([pin,name], index) => ({index, pin, name, ...data.info[index]}));
            for (const panel of panels) {
                const body = document.createDocumentFragment();
                panel.people = rows.filter(row => row.group === panel.dataset.panel);
                panel.querySelector("[data-total]").textContent = panel.people.length;
                for (const row of panel.people) {
                    const tr = row.tr = document.createElement("tr");
                    const box = row.box = document.createElement("input");
                    box.type = "checkbox";
                    box.setAttribute("aria-label", "Select " + row.pin + " " + row.name);
                    row.text = (row.pin + " " + row.name).toLocaleLowerCase();
                    box.onchange = manual;
                    tr.onclick = event => { if (event.target !== box) box.click(); };
                    tr.insertCell().append(box);
                    tr.insertCell().textContent = row.pin;
                    tr.insertCell().textContent = row.name;
                    const fingers = tr.insertCell();
                    fingers.textContent = data.empty_fingers ? 0 : row.fingers ?? "—";
                    fingers.title = data.empty_fingers ? "No fingerprints on device" :
                        row.fingers ? "Last saved on this device" : "Unknown until download";
                    body.append(tr);
                }
                panel.querySelector("tbody").replaceChildren(body);
                filter(panel);
            }
            const blocked = rows.filter(row => row.group === "review");
            review.hidden = !blocked.length;
            review.querySelector("summary").textContent = blocked.length + " not eligible for this destination";
            review.querySelector("ul").replaceChildren(...blocked.map(row => {
                const li = document.createElement("li");
                li.textContent = [row.pin, row.name, row.reason].join(" · ");
                return li;
            }));
            applyMode();
        }

        async function release() {
            if (!ticket || running) return;
            const current = ticket;
            ticket = null;
            await fetch(form.action, {method:"POST", mode:"same-origin",
                body:new URLSearchParams({csrfmiddlewaretoken:token, action:"release", ticket:current})}).catch(() => {});
        }
        window.addEventListener("pagehide", release, {once:true});
        function dismiss() {
            window.removeEventListener("pagehide", release);
            release();
            dialog.close();
            dialog.remove();
        }
        function exit() { if (standalone) location.replace("/"); }
        tree.onclick = event => {
            const link = event.target.closest("a");
            if (!link) return;
            event.preventDefault();
            if (running) return;
            const group = link.closest("[data-branch]");
            const id = Number(new URL(link.href).searchParams.get("department"));
            if (!id) {
                group.open = !group.open;
                return;
            }
            branch = Number(group.dataset.branch);
            department = id;
            tree.querySelector("[aria-current]")?.removeAttribute("aria-current");
            link.setAttribute("aria-current", "true");
            find("[data-path]").textContent = group.querySelector("summary a").textContent + " / " + link.textContent;
            update();
            load();
        };

        async function post(action, job, destination) {
            const body = new URLSearchParams({csrfmiddlewaretoken:token, action:action === "start" ? "selected" : action});
            if (job) body.set("job",job);
            if (action === "employees") {
                body.set("branch", destination.branch);
                body.set("department", destination.department);
            }
            if (action === "start") {
                body.set("ticket", ticket);
                body.set("scope", mode());
                body.set("selected", JSON.stringify(chosen().map(row => row.index)));
                body.set("branch", branch);
                body.set("department", department);
                body.set("include_fingers", find("[data-fingers]").checked ? "1" : "0");
            }
            const response = await fetch(form.action,{method:"POST", body, mode:"same-origin"});
            const data = await response.json().catch(() => ({}));
            if (!response.ok || !(action === "employees" ? data.ticket : data.job))
                throw Error(data.error || "Could not load device data. Check your session.");
            return data;
        }
        let idle;
        async function load() {
            if (!department || running || loading) return;
            loading = true;
            const requested = department;
            const destination = {branch, department};
            clearTimeout(idle);
            browse.disabled = submit.disabled = true;
            status.textContent = "Connecting…";
            status.dataset.online = "";
            await release();
            render({employees:[]});
            try {
                const data = await post("employees", null, destination);
                ticket = data.ticket;
                if (!dialog.open) return release();
                if (department !== requested || branch !== destination.branch) {
                    await release();
                    return;
                }
                render(data);
                status.dataset.online = "yes";
                status.textContent = "Connected · " + rows.length + " users";
                idle = setTimeout(() => {
                    status.dataset.online = "";
                    status.textContent = "Ready · reconnects on download";
                },45000);
            } catch (error) {
                status.textContent = error.message;
            } finally {
                browse.disabled = false;
                loading = false;
                if (department !== requested || branch !== destination.branch) load();
            }
        }
        browse.onclick = load;
        browse.disabled = true;
        status.textContent = "Select a destination department.";
        function stop() {
            clearTimeout(idle);
            if (running) {
                stopping = close.disabled = true;
                return;
            }
            dismiss();
            exit();
        }
        close.onclick = stop;
        dialog.oncancel = event => { event.preventDefault(); stop(); };
        form.onsubmit = async event => {
            event.preventDefault();
            if (running || submit.disabled) return;
            running = submit.disabled = browse.disabled = true;
            clearTimeout(idle);
            find(".download-grid").inert = find(".download-options").inert = true;
            close.textContent = "Cancel";
            try {
                const data = await window.employeeDownload.run(post,find("progress"),find("[role=status]"),()=>stopping);
                dismiss();
                await window.employeeDownload.report(form.action,token,data);
            } catch (error) {
                running = false;
                dismiss();
                await window.appNotify("error",error.message);
            }
            exit();
        };
        dialog.showModal();
    }

    if (standalone) openPicker(standalone);
    document.querySelectorAll("[data-download-employees]").forEach(link => {
        link.addEventListener("click", async event => {
            event.preventDefault();
            if (opening || document.querySelector("dialog.employee-download")) return;
            opening = true;
            link.setAttribute("aria-busy","true");
            try {
                const response = await fetch(link.href + "?picker=1", {mode:"same-origin"});
                const page = new DOMParser().parseFromString(await response.text(),"text/html");
                const dialog = page.querySelector("dialog.employee-download");
                if (!response.ok || !dialog || new URL(dialog.querySelector("form").getAttribute("action"),
                        location.href).href !== link.href) {
                    throw Error("Unable to confirm the selected device. Refresh and retry.");
                }
                document.querySelector(".app-shell").append(dialog);
                openPicker(dialog);
            } catch (error) {
                window.appNotify("error",error.message);
            } finally {
                opening = false;
                link.removeAttribute("aria-busy");
            }
        });
    });
})();
