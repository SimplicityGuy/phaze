// phaze-jep00 (review R1 F11, R2 F12): THE behaviour of a Changes Review row, registered once as Alpine.data("reviewRow").
//
// Every row used to carry this code inline in its own x-data, about 4 KB of script per row. A row now says only
// x-data='reviewRow({...its values...})'. A registered component re-attaches to every row an htmx swap brings in
// (a row action's answer, a tab, a page): Alpine initialises the new x-data from this one registration.
//
// Loaded from shell.html through static_url, deferred, BEFORE Alpine core, so the registration runs on alpine:init
// before any row is initialised. A failed load shows in the asset-load notice (onerror there, and the check below).
// The guard makes a second run of this file a no-op; htmx's history restore swaps the body and never re-runs it.
//
// The config a row passes (pipeline/partials/_diff_row.html):
// Keys left out take their defaults (no fixed cue, no focus, no Edit), which keeps every row's markup small.
//   name, folder   what Edit is prefilled with, and what Discard puts back
//   confidence     0..1, or null when the proposal has none
//   threshold      the bulk floor the page rendered with; the live slider (the list's `threshold`) wins when present
//   fixedCue       the bulk cue when it does not depend on confidence (set aside, resolved, conflict, broken rule)
//   collision      true / false when the server checked the destination, null when it did not
//   focus          move focus to the row once it is in the page (a row swap whose pressed button is gone)
//   pid, editUrl, root  the row's id, its Edit route, and the scan root its folder is relative to (null: none known)
//
// Edit's inputs and buttons are not in the row: the list holds ONE copy (<template id="review-row-edit">, in
// pipeline/partials/_changes_list.html) and edit() clones it into the row, where it binds to this row's values.
(function () {
    "use strict";

    if (window.phazeReviewRow) return;

    function reviewRow(config) {
        return {
            editing: false,
            proposalError: null,
            fieldErrors: {},
            name: config.name || "",
            folder: config.folder || "",
            tagApprovalStale: false,
            tagApprovalError: false,
            pid: config.pid,
            root: config.root || null,

            init() {
                // htmx keeps a page for Back as HTML, so a row that had Edit open comes back holding the cloned controls,
                // while this new component starts closed. Empty the slot so they never show beside APPROVE. ($refs is
                // not filled yet while init runs: x-ref registers as Alpine walks the children, after this.)
                const slot = this.$root.querySelector("[x-ref=editSlot]");
                if (slot) slot.replaceChildren();
                if (config.focus) this.$nextTick(() => this.$el.focus({ preventScroll: true }));
            },

            // phaze-ggrx5: `detail` is a string for a refusal the route wrote and a list of objects for a request FastAPI
            // rejected before the route ran; only a string is shown. phaze-ijym2: a refused Save names its fields, and
            // those sentences go beside their inputs, which keep what was typed (htmx swaps nothing on a 4xx).
            //
            // Only the row's own actions count: a row button (data-review-action), or the row itself (the list's Z undo
            // sends its request from the row). htmx events bubble, so a failed request from another control in the row
            // (the File record button) reaches this handler too; it is not a refused decision, and the record panel says
            // it failed (record_host.html).
            refused(event) {
                const elt = event.detail && event.detail.elt;
                if (!elt || !elt.closest || !(elt.hasAttribute("data-review-row") || elt.closest("[data-review-action]"))) return;
                let body = null;
                try {
                    body = JSON.parse(event.detail.xhr.responseText);
                } catch {
                    body = null;
                }
                const detail = body && body.detail;
                const fields = body && body.fields && typeof body.fields === "object" ? body.fields : {};
                this.fieldErrors = {
                    filename: typeof fields.filename === "string" ? fields.filename : "",
                    folder: typeof fields.folder === "string" ? fields.folder : "",
                };
                // Still set when a field is named, which keeps the shell's generic failure box away; the row line
                // stays hidden then, so one refusal is shown once, beside its field.
                this.proposalError = typeof detail === "string" && detail ? detail : "Review could not be confirmed. Refresh review evidence before trying again.";
            },

            tagRefused(event) {
                if (event.detail.elt && event.detail.elt.hasAttribute("data-tag-approve")) {
                    this.tagApprovalStale = true;
                    this.tagApprovalError = true;
                }
            },

            // Review R2 F12: an error about a field goes the moment the field changes, not on the next Save.
            fieldChanged(field) {
                if (this.fieldErrors[field]) this.fieldErrors = { ...this.fieldErrors, [field]: "" };
            },

            edit() {
                const source = document.getElementById("review-row-edit");
                const slot = this.$refs.editSlot;
                if (!source || !slot) return;
                const controls = source.content.firstElementChild.cloneNode(true);
                controls.querySelector("[data-review-action=save-edit]").setAttribute("hx-patch", config.editUrl);
                slot.replaceChildren(controls);
                this.editing = true;
                window.Alpine.initTree(controls);
                if (window.htmx) window.htmx.process(controls);
                this.$nextTick(() => this.$refs.edit && this.$refs.edit.focus());
            },

            discardEdit() {
                // Resolved now: called from DISCARD, $root is found from that button, which is gone once the slot empties.
                const row = this.$root;
                this.editing = false;
                this.name = config.name || "";
                this.folder = config.folder || "";
                this.fieldErrors = {};
                if (this.$refs.editSlot) this.$refs.editSlot.replaceChildren();
                this.$nextTick(() => row.focus());
            },

            escape(event) {
                if (!this.editing) return;
                event.preventDefault();
                this.discardEdit();
            },

            bulkFloor() {
                return typeof this.threshold === "number" ? this.threshold : config.threshold;
            },

            // The one visible caution about confidence, in the confidence line. Empty when there is none.
            confidenceNote() {
                if (config.confidence === null) return "no score, so not in bulk approval";
                return config.confidence < this.bulkFloor() / 100 ? "below the " + this.bulkFloor() + "% bulk threshold" : "";
            },

            // What the row's selection checkbox is described by (aria-describedby): read by a screen reader, not shown.
            bulkCue() {
                if (config.fixedCue) return config.fixedCue;
                if (config.confidence === null) return "Excluded: confidence unavailable; individual review required.";
                if (config.confidence < this.bulkFloor() / 100) return "Excluded: confidence is below " + this.bulkFloor() + "%.";
                return config.collision === null
                    ? "Confidence meets " + this.bulkFloor() + "%; preview must confirm destinations and reviewed versions."
                    : "Eligible for selected bulk approval at " + this.bulkFloor() + "%.";
            },
        };
    }

    window.phazeReviewRow = reviewRow;
    if (window.Alpine && typeof window.Alpine.data === "function") window.Alpine.data("reviewRow", reviewRow);
    document.addEventListener("alpine:init", function () {
        window.Alpine.data("reviewRow", reviewRow);
    });
})();
