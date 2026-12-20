(() => {
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
    const duration = seconds => seconds < 60 ? seconds + "s" : Math.floor(seconds / 60) + "m " + seconds % 60 + "s";

    async function run(post, bar, label, stopping = () => false) {
        bar.hidden = label.hidden = false;
        bar.removeAttribute("value");
        label.textContent = "Starting download…";
        let data = await post("start");
        let cancelled = false, saving, delay = 600;
        while (data.busy) {
            const {stage, processed, total, fingerprints, elapsed} = data;
            const lines = [cancelled ? "Cancelling…" : stage || "Reading employees"];
            if (data.stage_total) {
                const checked = Math.floor(100 * data.stage_done / data.stage_total);
                lines.push(data.stage_done + " / " + data.stage_total + " checked (" + checked + "% of stage)");
            }
            if (total) {
                const percent = Math.floor(100 * processed / total);
                bar.max = data.stage_total || total;
                bar.value = data.stage_total ? data.stage_done : processed;
                bar.setAttribute("aria-label", data.stage_total ? stage : "Employees processed");
                if (!data.stage_total) lines.push(processed + " / " + total + " employees · " + percent + "% completed");
            }
            if (data.stage_elapsed >= 8 && ["Retrieving fingerprints", "Verifying fingerprints"].includes(stage))
                lines.push("Waiting for the terminal's fingerprint responses");
            lines.push(fingerprints + " fingerprints saved", duration(elapsed || 0) + " elapsed");
            if (stage === "Saving employees") {
                saving ??= {elapsed, processed};
                const delta = processed - saving.processed;
                const seconds = elapsed - saving.elapsed;
                if (seconds >= 3 && delta >= 16 && total > processed)
                    lines.push("About " + duration(Math.ceil((total - processed) * seconds / delta)) + " remaining");
            }
            label.textContent = lines.join(" · ");
            if (!stopping() || cancelled) await wait(delay);
            delay = Math.min(1500, delay + 200);
            const cancel = stopping() && !cancelled;
            data = await post(cancel ? "cancel" : "status", data.job);
            cancelled ||= cancel;
        }
        return data;
    }
    function node(tag, text) {
        const item = document.createElement(tag);
        item.textContent = text;
        return item;
    }

    async function report(url, csrf, data, copy = false) {
        async function post(action, job) {
            const response = await fetch(url, {method:"POST", mode:"same-origin",
                headers:{"X-CSRFToken":csrf}, body:new URLSearchParams({action, job, review:1})});
            const result = await response.json();
            if (!response.ok || !result.job) throw Error(result.error || "Could not read this download.");
            return result;
        }

        if (typeof data === "string") data = await post("status", data);
        while (true) {
            if (data.busy) return window.appNotify("warning", "Download is still running.");
            const content = node("div", "");
            content.style.textAlign = "start";
            if (data.target) content.append(node("strong", data.target));
            const lines = data.essential ? [
                ["Selected Employees", data.total],
                ["Employees Downloaded", (data.created || 0) + (data.updated || 0) + (data.unchanged || 0)],
                ["New Employees Saved", data.created],
                ["Existing Employees Updated", data.updated],
                ...(data.unchanged ? [["Already Saved", data.unchanged]] : []),
                ["Fingerprints Saved", data.fingerprints],
                ["RFID Cards Saved", data.cards_saved || 0],
                ["Secure Password Backups", data.password_backups || 0],
                ["Credentials Unavailable", data.credentials_unavailable || 0],
                ...(data.skipped ? [["Skipped Employees", data.skipped]] : []),
                ["Failed Employees", data.failed],
                ...(data.finger_errors ? [["Fingerprint issues", data.finger_errors]] : []),
                ...(data.kept ? [["Saved in selected department", data.downloaded], ["Existing assignments retained", data.kept]] : [])
            ] : [
                ["Total employees found", data.total], ["Successfully downloaded", data.downloaded],
                ["New employees saved", data.created], ["Existing employees updated", data.updated ?? data.existing],
                ["Fingerprints saved or verified", data.fingerprints],
                ["Skipped employees", data.omitted], ["Failed records", data.failed]
            ];
            if (data.verified_slots) lines.push(["Verified fingerprint reads", data.verified_slots]);
            if (data.pending_slots) lines.push(["Fingerprints pending verification", data.pending_slots]);
            if (data.partial) lines.push(["Saved with incomplete credentials", data.partial]);
            if (data.limited) lines.push(["Saved with limited fingerprint verification", data.limited]);
            if (!data.essential && data.kept) lines.push(["Existing assignments retained", data.kept]);
            for (const [name, count] of lines) content.append(node("div", name + " · " + count));
            if (data.message) content.append(node("p", data.message));
            const reasons = Object.entries(data.reasons || {});
            if (reasons.length) {
                content.append(node("h4", "Reasons · one employee may have several"));
                for (const [reason, count] of reasons) content.append(node("div", count + " × " + reason));
            }
            const hasDetails = data.essential ? !!(data.failed || data.skipped || data.finger_errors || data.pending_slots || data.kept || data.credentials_unavailable) : reasons.length > 0;
            const savedWithWarnings = data.essential && data.finger_errors && !data.failed && data.total > 0;
            const failed = !savedWithWarnings && !["Finished", "Cancelled"].includes(data.state)
                || (data.essential && data.failed > 0 && !data.downloaded && data.state !== "Cancelled");
            const title = copy ? "Copy" : "Download";
            const answer = await window.appAlerts.show({
                title:title + (failed ? " failed" : data.state === "Cancelled" ? " cancelled" : data.essential && hasDetails ? " finished with warnings" : data.essential ? " Completed" : " complete"),
                icon:failed ? "error" : hasDetails || data.pending_slots || data.state === "Cancelled" ? "warning" : "success",
                html:content, showCancelButton:hasDetails, cancelButtonText:"View Details", focusCancel:false
            });
            if (answer.dismiss !== "cancel") return;
            if (!data.exceptions?.length) data = await post("status", data.job);
            const list = node("div", "");
            list.style.cssText = "max-height:55vh;overflow:auto;text-align:start;overflow-wrap:anywhere";
            for (const row of data.exceptions) {
                const item = node("p", "");
                if (data.essential) {
                    item.append(node("strong", [row.pin, row.name].filter(Boolean).join(" · ")),
                                node("div", row.reason));
                    list.append(item);
                    continue;
                }
                const label = row.saved ? "Saved · " + row.fingers + " fingerprints" : "Not saved";
                item.append(node("strong", row.name + " · PIN " + row.pin + " · UID " + row.uid),
                    node("div", label + (row.employee ? " · Employee " + row.employee : "")),
                    node("div", row.reason));
                item.append(node("small", "Card · " + row.card + " / Password · " + row.password));
                if (row.missing) item.append(node("div", "Unverified or missing slots · " + row.missing));
                if (row.retryable) item.append(node("strong", "Eligible for retry"));
                if (row.edit) {
                    const link = node("a", "Review assignment");
                    link.href = row.edit;
                    item.append(link);
                }
                list.append(item);
            }
            const detail = await window.appAlerts.show({title:"Download details", html:list, width:"44rem",
                confirmButtonText:data.retryable ? "Retry failed or incomplete (" + data.retryable + ")" : "Close",
                showCancelButton:true, cancelButtonText:"Back"});
            if (detail.dismiss === "cancel") continue;
            if (!detail.isConfirmed || !data.retryable) return;
            const progress = node("div", ""), bar = document.createElement("progress"), label = node("div", "");
            progress.append(bar, label);
            let opened;
            const visible = new Promise(resolve => { opened = resolve; });
            const dialog = window.appAlerts.show({title:"Retrying selected records", html:progress,
                showConfirmButton:false, showCloseButton:false, allowOutsideClick:false, allowEscapeKey:false,
                didOpen:opened});
            const popup = await visible;
            try {
                const previous = data.job;
                data = await run((action, job) => action === "start" ? post("retry", previous) : post(action, job), bar, label);
            } finally {
                if (Swal.getPopup() === popup) Swal.close();
                await dialog;
            }
        }
    }
    window.employeeDownload = {run, report};
})();
