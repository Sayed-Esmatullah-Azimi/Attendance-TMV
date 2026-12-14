(() => {
    const form = document.getElementById("employee-form");
    const creating = document.currentScript.dataset.creating === "yes";
    const branch = form.elements.namedItem("branch");
    const department = form.elements.namedItem("department");
    const adds = [...form.querySelectorAll('input[name="add_devices"]')];
    const existing = [...form.querySelectorAll("[data-device-branch]")];
    const keep = form.querySelector("[data-keep-outside]");
    const empty = form.querySelector("[data-no-available-devices]");

    function showBranchChoices() {
        const branchId = branch.value;
        const sameBranch = branchId === form.dataset.originalBranch;
        for (const option of department.options) {
            const optionBranch = option.dataset.choiceBranch;
            const currentDepartment = sameBranch && option.value === form.dataset.originalDepartment;
            const available = !branchId || !optionBranch || optionBranch === branchId || currentDepartment;
            if (!available && option.selected) department.value = "";
            option.hidden = option.disabled = !available;
        }

        let availableDevices = 0;
        for (const input of adds) {
            const available = input.dataset.choiceBranch === branchId;
            input.hidden = false;
            input.closest("label").parentElement.hidden = input.disabled = !available;
            if (available) availableDevices++;
            else input.checked = false;
        }
        if (creating) {
            for (const input of adds) {
                if (!input.disabled) input.checked = input.hidden = true;
            }
        }
        if (empty) {
            empty.hidden = availableDevices > 0;
            const setup = form.querySelector("[data-device-setup]");
            if (setup) setup.hidden = empty.hidden || !branchId || existing.length > 0;
            empty.textContent = branchId ? "No available devices at this branch." : "Select a branch to see devices.";
        }

        let mismatches = false;
        for (const row of existing) {
            const outside = row.dataset.deviceBranch !== branchId;
            row.querySelector("[data-branch-mismatch]").hidden = !outside;
            mismatches ||= outside;
        }
        if (keep) keep.hidden = sameBranch || !mismatches;
    }

    for (const input of adds) {
        input.addEventListener("click", event => {
            if (input.hidden) event.preventDefault();
        });
    }
    department.addEventListener("change", () => {
        const home = department.selectedOptions[0]?.dataset.choiceBranch;
        if (home && !branch.value && !branch.disabled && !form.dataset.originalBranch && !form.dataset.originalDepartment) {
            branch.value = home;
            branch.dispatchEvent(new Event("change", {bubbles: true}));
        }
    });
    branch.addEventListener("change", () => {
        if (!branch.value && department.selectedOptions[0]?.dataset.choiceBranch && !department.disabled) department.value = "";
        if (keep) keep.querySelector("input").checked = false;
        showBranchChoices();
    });
    showBranchChoices();
})();
