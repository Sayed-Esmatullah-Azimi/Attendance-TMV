(() => {
    const alerts = window.appAlerts;
    const preview = document.getElementById("branch-preview");
    if (preview) alerts.guardForm(preview, () => alerts.ask({
        title: "Apply the reviewed branches?", label: "Assign devices",
        message: `Back up the database and assign ${[...preview.elements].filter(input => input.name.startsWith("branch_") && input.value).length} devices? Employee branches will stay unchanged.`
    }));
    const deviceForm = document.querySelector("body.model-device #changelist-form, #device_form");
    if (deviceForm) alerts.guardForm(deviceForm, () => {
        const changed = [...deviceForm.querySelectorAll('select[name$="branch"]')].some(
            select => [...select.options].some(option => option.defaultSelected && option.value && !option.selected)
        );
        return changed && alerts.ask({title: "Change device branch?", label: "Save changes",
            message: "Existing employees and attendance stay linked. Check access for the new branch."});
    });
    document.querySelectorAll("body.delete-confirmation #content form").forEach(form => {
        if (!form.querySelector("input[name=post][value=yes]")) return;
        alerts.guardForm(form, () => alerts.confirmDelete(
            document.querySelector("#content > p")?.textContent.trim() || "Delete the selected records?",
            "This action cannot be undone."
        ));
    });

    const form = document.getElementById("changelist-form");
    if (!form || !form.querySelector("tr input.action-select")) return;
    let edited = false;
    form.addEventListener("change", event => {
        if (event.target.closest("#result_list tbody") && !event.target.matches(".action-select")) edited = true;
    });
    function actionOptions(button) {
        if (button?.matches("button[name=index]") && edited) {
            return {title: "Discard unsaved edits?", label: "Run action", destructive: true,
                message: "Running this action will discard unsaved changes to individual fields."};
        }
        if (button?.matches("input[name=_save]") && form.querySelector("[name=action]")?.value) {
            return {title: "Save instead of running the action?", label: "Save",
                message: edited ? "Save your field changes first. Select the action again after saving."
                    : "No individual fields have changed. Use Go to run the selected action."};
        }
        return null;
    }
    form.addEventListener("click", event => {
        const button = event.target.closest("button, input[type=submit]");
        if (actionOptions(button)) event.stopPropagation();
    }, true);
    alerts.guardForm(form, button => {
        const options = actionOptions(button);
        return options && alerts.ask(options);
    });
})();
