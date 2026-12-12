for (const form of document.querySelectorAll("[data-finger-slot-editor]")) {
    const fields = [...form.querySelectorAll(".slot-field select")];
    const count = form.querySelector("[data-slot-count]");
    function updateCount() {
        const configured = fields.filter(field => field.value !== "").length;
        count.textContent = `${configured} of ${fields.length} fingers configured`;
    }
    form.addEventListener("change", updateCount);
    updateCount();
}

const globalMode = document.getElementById("id_use_global_finger_slots");
const preview = document.querySelector("[data-device-slot-preview]");
if (globalMode && preview) {
    function showSelectedMode() {
        preview.querySelector("[data-global-slot-preview]").hidden = !globalMode.checked;
        preview.querySelector("[data-custom-slot-preview]").hidden = globalMode.checked;
    }
    globalMode.addEventListener("change", showSelectedMode);
    showSelectedMode();
}
