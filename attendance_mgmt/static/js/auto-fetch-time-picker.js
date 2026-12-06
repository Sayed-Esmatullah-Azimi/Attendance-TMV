(function () {
    function initAutoFetchTimePickers() {
        if (typeof flatpickr === "undefined") {
            return;
        }

        document.querySelectorAll(".js-auto-time-picker").forEach(function (input) {
            if (input.dataset.timePickerReady === "true") {
                return;
            }

            flatpickr(input, {
                enableTime: true,
                noCalendar: true,
                dateFormat: "H:i",
                time_24hr: true,
                allowInput: true,
                minuteIncrement: 5,
                disableMobile: true,
                ariaDateFormat: "H:i",
                onReady: function () {
                    input.dataset.timePickerReady = "true";
                },
            });
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initAutoFetchTimePickers);
    } else {
        initAutoFetchTimePickers();
    }
})();
