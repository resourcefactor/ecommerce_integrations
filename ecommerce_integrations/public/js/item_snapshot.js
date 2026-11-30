// Item > Details > E Commerce: renders the read-only "Item Snapshot" HTML field
// (ecommerce sync status, warehouse stock, selling price per price list).

frappe.ui.form.on("Item", {
	refresh(frm) {
		render_item_snapshot(frm);
	},
});

function render_item_snapshot(frm) {
	const field = frm.get_field("custom_item_snapshot");
	if (!field) return;
	if (frm.doc.__islocal) {
		field.html("");
		return;
	}

	frappe.call({
		method: "ecommerce_integrations.utils.item_snapshot.get_item_snapshot",
		args: { item_code: frm.doc.name },
		callback: (r) => {
			if (r.exc) return;
			field.html(r.message || "");
			bind_snapshot_actions(frm, field.$wrapper);
		},
	});
}

function bind_snapshot_actions(frm, $wrapper) {
	$wrapper.off("click.ei_sync_now").on("click.ei_sync_now", ".is-sync-now-btn", function () {
		const $btn = $(this);
		const method = $btn.data("method");
		if (!method) return;

		frappe.call({
			method: method,
			args: { ecommerce_item: $btn.data("ecommerce-item") },
			freeze: true,
			freeze_message: __("Syncing to {0}…", [$btn.data("integration")]),
			callback: (r) => {
				if (r.exc) return;
				const res = r.message || {};
				const indicator = res.sync_status === "Error" ? "red" : "green";

				let message = __("Sync status: {0}", [res.sync_status || __("Unknown")]);
				message += `<br>${__("Stock/price/images")}: ${res.stock_result || __("skipped")}`;
				if (res.sync_error) {
					message += `<br><br><span style="color:#c0392b">${frappe.utils.escape_html(
						res.sync_error
					)}</span>`;
				}

				frappe.msgprint({
					title: __("Sync Now — Result"),
					indicator: indicator,
					message: message,
				});

				render_item_snapshot(frm);
			},
		});
	});
}
