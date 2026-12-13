(() => {
    const alerts = window.appAlerts;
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
