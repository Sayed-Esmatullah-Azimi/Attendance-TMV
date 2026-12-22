(() => {
    const dialog = document.querySelector("[data-employee-excel]");
    if (!dialog) return;
    const form = dialog.querySelector("form");
    const file = form.elements.workbook;
    const status = dialog.querySelector("[data-excel-status]");
    const issues = dialog.querySelector("[data-excel-issues]");
    const previewTable = dialog.querySelector("[data-excel-preview]");
    const submitImport = form.querySelector('[value="import"]');
    const preview = form.querySelector('[value="preview"]');
    let busy = false, token = "";
    function reset() {
        token = "";
        status.textContent = "";
        issues.replaceChildren();
        issues.hidden = true;
        previewTable.hidden = true;
        submitImport.disabled = true;
    }
    function display(data) {
        issues.replaceChildren(...data.issues.map(issue => {
            const item = document.createElement("li");
            item.textContent = `Row ${issue.row} · ${issue.message}`;
            return item;
        }));
        issues.hidden = !data.issues.length;
    }
    document.querySelector("[data-employee-excel-open]").addEventListener("click", () => dialog.showModal());
    dialog.querySelector("[data-excel-cancel]").addEventListener("click", () => dialog.close());
    dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
    file.addEventListener("change", reset);
    form.addEventListener("submit", async event => {
        event.preventDefault();
        if (busy) return;
        const action = event.submitter.value;
        const body = new FormData(form);
        body.set("action", action);
        body.set("token", token);
        busy = true;
        status.textContent = action === "preview" ? "Checking workbook…" : "Importing employees…";
        preview.disabled = submitImport.disabled = file.disabled = true;
        dialog.querySelector("[data-excel-cancel]").disabled = true;
        try {
            const response = await fetch(form.action, {method: "POST", body});
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || "The import could not be completed.");
            display(data);
            if (action === "preview") {
                token = data.ready ? data.token : "";
                status.textContent = `${data.ready} ready · ${data.duplicates} duplicates · ${data.failed} failed`;
                previewTable.querySelector("tbody").replaceChildren(...data.sample.map(employee => {
                    const row = document.createElement("tr");
                    row.insertCell().textContent = employee.pin;
                    row.insertCell().textContent = employee.name;
                    return row;
                }));
                previewTable.hidden = !data.sample.length;
                return;
            }
            const tree = document.querySelector(".department-tree");
            const scroll = [window.scrollX, window.scrollY, tree.scrollTop];
            const selected = tree.querySelector("[data-selected-employees]");
            if (selected) {
                const html = new DOMParser().parseFromString(`<ul>${data.employees}</ul>`, "text/html");
                selected.replaceChildren(...html.querySelector("ul").children);
                selected.closest("details").open = true;
                tree.querySelector("[data-selected-employee-count]").textContent = `(${data.count})`;
            }
            const summary = document.createElement("div");
            for (const line of [`Department: ${data.department}`, `Total Employees: ${data.total}`,
                `Successfully Imported: ${data.imported}`, `Duplicates Skipped: ${data.duplicates}`,
                `Failed Records: ${data.failed}`]) {
                const item = document.createElement("p");
                item.textContent = line;
                summary.append(item);
            }
            if (data.issues.length) summary.append(issues.cloneNode(true));
            dialog.close();
            window.scrollTo(scroll[0], scroll[1]);
            tree.scrollTop = scroll[2];
            form.reset();
            reset();
            await window.appAlerts.show({titleText: data.imported ? "Import Completed Successfully" : "No Employees Imported",
                icon: data.imported ? "success" : "warning", html: summary});
        } catch (error) {
            status.textContent = error.message;
            token = "";
        } finally {
            busy = false;
            preview.disabled = file.disabled = dialog.querySelector("[data-excel-cancel]").disabled = false;
            submitImport.disabled = !token;
        }
    });
})();
