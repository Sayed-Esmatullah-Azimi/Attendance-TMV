(() => {
    const directory = document.querySelector("[data-restart-directory]");
    if (!directory || directory.dataset.restartInitialized) return;
    directory.dataset.restartInitialized = "true";
    const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
    const csrf = document.querySelector("[name=csrfmiddlewaretoken]").value;
    let active = false;

    function refreshRow(row, state, text, message = "") {
        if (state !== "progress") window.setConnectionStatus(row, state, message);
        const status = row.querySelector("[data-connect-status]");
        if (state === "progress" && !status.querySelector(".status-spinner")) {
            const spinner = document.createElement("span");
            spinner.className = "status-spinner";
            const label = document.createElement("span");
            label.dataset.connectStatusText = "";
            status.className = "device-status";
            status.replaceChildren(spinner, label);
        }
        status.querySelector("[data-connect-status-text]").textContent = text;
        status.title = message;
        document.getElementById("connected-devices-count").textContent =
            document.querySelectorAll("[data-connect-status].success").length;
    }

    async function request(url, options) {
        const response = await fetch(url, {cache: "no-store", redirect: "error",
            signal: AbortSignal.timeout(12000), ...options});
        const data = await response.json();
        if (!response.ok) {
            const error = new Error(data.error || "Device request could not be completed.");
            error.rejected = response.status < 500;
            throw error;
        }
        return data;
    }

    function rowLock(row) {
        row.dataset.restarting = "1";
        row.setAttribute("aria-busy", "true");
        const controls = [...row.querySelectorAll(".action-group button")].map(item => [item, item.disabled]);
        const links = [...row.querySelectorAll(".action-group a")].map(item => [item, item.getAttribute("tabindex")]);
        controls.forEach(([item]) => item.disabled = true);
        links.forEach(([item]) => {
            item.setAttribute("aria-disabled", "true");
            item.tabIndex = -1;
        });
        return () => {
            delete row.dataset.restarting;
            row.removeAttribute("aria-busy");
            controls.forEach(([item, disabled]) => {
                item.disabled = item.matches("[data-again-connect]") ? allConnectRunning : disabled;
            });
            links.forEach(([item, tabIndex]) => {
                item.removeAttribute("aria-disabled");
                if (tabIndex === null) item.removeAttribute("tabindex");
                else item.setAttribute("tabindex", tabIndex);
            });
        };
    }

    async function retry(row, retryUrl) {
        if (row.dataset.restarting) return;
        const unlock = rowLock(row);
        try {
            refreshRow(row, "progress", "Reconnecting");
            const data = await request(retryUrl, {method: "POST", headers: {"X-CSRFToken": csrf}});
            refreshRow(row, "connected", "Connected", data.message);
            row.querySelector("[data-restart-retry]").hidden = true;
            row.querySelector("[data-restart-warning]").hidden = true;
            window.appNotify("success", data.message);
        } catch (error) {
            refreshRow(row, "failed", "Connection not verified", error.message);
            window.appNotify("error", error.message);
        } finally {
            unlock();
        }
    }

    async function restart(button, row) {
        if (active || row.dataset.restarting) return;
        active = true;
        let unlock = () => {};
        let popup, dialog, statusUrl;
        const retryButton = row.querySelector("[data-restart-retry]");
        const warning = row.querySelector("[data-restart-warning]");
        try {
            const info = document.createElement("div");
            for (const line of [
                "Are you sure you want to restart this device?",
                `Device Name: ${row.dataset.deviceName}`,
                `IP Address: ${button.dataset.address}`,
                "The device will temporarily become unavailable during the restart."
            ]) {
                const paragraph = document.createElement("p");
                paragraph.textContent = line;
                info.append(paragraph);
            }
            if (!await window.appAlerts.ask({title: "Restart Device?", message: info, label: "Yes, Restart"})) return;
            unlock = rowLock(row);
            retryButton.hidden = true;
            warning.hidden = true;
            const startTime = performance.now();
            const content = document.createElement("div");
            const device = document.createElement("p");
            device.textContent = `Device: ${row.dataset.deviceName}`;
            const line = document.createElement("p");
            line.setAttribute("role", "status");
            const spinner = document.createElement("span");
            spinner.className = "status-spinner";
            spinner.setAttribute("aria-hidden", "true");
            const phase = document.createElement("span");
            phase.textContent = "Status: Sending restart command";
            line.append(spinner, " ", phase);
            const elapsed = document.createElement("p");
            elapsed.textContent = "Elapsed time: 0 seconds";
            content.append(device, line, elapsed);
            dialog = Swal.fire({
                titleText: "Restarting Device…", html: content, animation: false,
                showConfirmButton: false, showCancelButton: true, cancelButtonText: "Minimize",
                showCloseButton: true, heightAuto: false, customClass: {popup: "flow-dialog"}
            });
            popup = Swal.getPopup();
            refreshRow(row, "progress", "Sending restart command");

            const bytes = crypto.getRandomValues(new Uint8Array(16));
            const requestId = [...bytes].map(value => value.toString(16).padStart(2, "0")).join("");
            let data;
            try {
                data = await request(button.dataset.restart, {
                    method: "POST", headers: {"X-CSRFToken": csrf},
                    body: new URLSearchParams({address: button.dataset.address, request_id: requestId})
                });
            } catch (error) {
                if (!error.rejected) throw new Error("The request result is unknown. Check the terminal before trying again.");
                throw error;
            }
            statusUrl = new URL(`${data.id}/`, new URL(button.dataset.restart, location.href));
            let previous = "", failures = 0;
            while (!data.finished) {
                const phaseName = data.state === "Connecting" ? "Sending restart command" : data.state;
                elapsed.textContent = `Elapsed time: ${Math.floor((performance.now() - startTime) / 1000)} seconds`;
                if (phaseName !== previous) {
                    phase.textContent = "Status: " + phaseName;
                    if (Swal.getPopup() === popup) Swal.update({html: content});
                    refreshRow(row, "progress", phaseName, data.message);
                    previous = phaseName;
                }
                await pause(1000);
                try {
                    data = await request(statusUrl);
                    failures = 0;
                } catch {
                    // Poll the audit record again. The restart POST is never resent.
                    if (++failures >= 3) throw new Error("Monitoring was interrupted. Check the terminal before trying again.");
                }
            }
            const retryUrl = data.retryable ? new URL("retry/", statusUrl).href : "";
            refreshRow(row, data.connected ? "connected" : "failed", data.state, data.message);
            if (retryUrl) {
                retryButton.dataset.restartRetry = retryUrl;
                retryButton.hidden = false;
            }
            unlock();
            unlock = () => {};
            if (Swal.getPopup() === popup) {
                const success = data.state === "Connected";
                Swal.update({titleText: success ? "Connected successfully" : data.state, html: "",
                    text: data.message, icon: success ? "success" : data.state === "Failed" ? "error" : "warning",
                    showConfirmButton: true, confirmButtonText: retryUrl ? "Retry Connection" : "Close",
                    showCancelButton: Boolean(retryUrl), cancelButtonText: "Close"});
                if ((await dialog).isConfirmed && retryUrl) await retry(row, retryUrl);
            } else if (data.state !== "Connected") {
                warning.textContent = data.message;
                warning.hidden = false;
            } else if (!Swal.getPopup()) {
                window.appNotify("success", data.message);
            }
        } catch (error) {
            const state = error.rejected ? "Failed" : "Restart unconfirmed";
            refreshRow(row, "failed", state, error.message);
            if (popup && Swal.getPopup() === popup) {
                Swal.update({titleText: state, html: "", text: error.message, icon: "warning",
                    showConfirmButton: true, confirmButtonText: "Close", showCancelButton: false});
            } else {
                warning.textContent = error.message;
                warning.hidden = false;
            }
        } finally {
            unlock();
            active = false;
        }
    }

    directory.addEventListener("click", event => {
        const button = event.target.closest("[data-restart], [data-restart-retry]");
        if (!button || button.disabled) return;
        const row = button.closest("[data-device-row]");
        if (button.hasAttribute("data-restart")) restart(button, row);
        else if (button.dataset.restartRetry) retry(row, button.dataset.restartRetry);
    });
})();
