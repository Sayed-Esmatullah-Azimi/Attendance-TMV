(() => {
    const form = document.getElementById("employee-form");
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
            const available = !optionBranch || optionBranch === branchId || currentDepartment;
            if (!available && option.selected) department.value = "";
            option.hidden = option.disabled = !available;
        }

        let availableDevices = 0;
        for (const input of adds) {
            const available = input.dataset.choiceBranch === branchId;
            input.closest("label").parentElement.hidden = input.disabled = !available;
            if (available) availableDevices++;
            else input.checked = false;
        }
        if (empty) {
            empty.hidden = availableDevices > 0;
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

    branch.addEventListener("change", () => {
        if (keep) keep.querySelector("input").checked = false;
        showBranchChoices();
    });
    showBranchChoices();
})();
