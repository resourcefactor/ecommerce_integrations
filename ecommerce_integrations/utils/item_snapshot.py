import frappe
from frappe.query_builder import DocType
from frappe.utils import get_datetime

# Integrations whose Ecommerce Item has a "Sync Now" endpoint (same map as
# ecommerce_item.js). Keyed by the lower-cased Module Def name in `integration`.
SYNC_NOW_METHODS = {
	"amazon": "ecommerce_integrations.amazon.product.sync_item_to_amazon",
	"shopify": "ecommerce_integrations.shopify.product.sync_item_to_shopify",
	"takealot": "ecommerce_integrations.takealot.offer_sync.sync_item_to_takealot",
}
NEVER_SYNCED = get_datetime("1970-01-01 00:00:00")


@frappe.whitelist()
def get_item_snapshot(item_code: str) -> str:
	"""Rendered HTML for the read-only "Item Snapshot" field on Item:
	ecommerce sync status, warehouse-wise stock, and selling price per price
	list, so a user can see all three without leaving the form.
	"""
	frappe.has_permission("Item", "read", doc=item_code, throw=True)

	warehouses = _get_warehouse_stock(item_code)

	context = {
		"item_code": item_code,
		"warehouses": warehouses,
		"total_qty": sum(row["available_qty"] for row in warehouses),
		"price_lists": _get_selling_prices(item_code),
		"ecommerce_items": _get_ecommerce_sync_rows(item_code),
	}
	return frappe.render_template("ecommerce_integrations/templates/item_snapshot.html", context)


def _get_warehouse_stock(item_code: str) -> list[dict]:
	Bin = DocType("Bin")
	Warehouse = DocType("Warehouse")

	rows = (
		frappe.qb.from_(Bin)
		.join(Warehouse)
		.on(Warehouse.name == Bin.warehouse)
		.select(
			Bin.warehouse,
			(Bin.actual_qty - Bin.reserved_qty).as_("available_qty"),
		)
		.where((Bin.item_code == item_code) & (Warehouse.disabled == 0) & (Bin.actual_qty != 0))
		.orderby(Bin.warehouse)
		.run(as_dict=True)
	)

	for row in rows:
		row["available_qty"] = round(row["available_qty"] or 0, 2)

	return rows


def _get_selling_prices(item_code: str) -> list[dict]:
	price_lists = frappe.get_all(
		"Price List",
		filters={"enabled": 1, "selling": 1},
		pluck="name",
		order_by="name",
	)
	if not price_lists:
		return []

	existing_rates = frappe.get_all(
		"Item Price",
		filters={"item_code": item_code, "selling": 1, "price_list": ["in", price_lists]},
		fields=["name", "price_list", "price_list_rate", "currency"],
	)
	rate_by_price_list = {row.price_list: row for row in existing_rates}

	rows = []
	for price_list in price_lists:
		existing = rate_by_price_list.get(price_list)
		rows.append(
			{
				"price_list": price_list,
				"item_price_name": existing.name if existing else None,
				"rate": existing.price_list_rate if existing else None,
				"currency": existing.currency if existing else None,
			}
		)

	return rows


def _get_ecommerce_sync_rows(item_code: str) -> list[dict]:
	rows = frappe.get_all(
		"Ecommerce Item",
		filters={"erpnext_item_code": item_code},
		fields=[
			"name",
			"integration",
			"sku",
			"sync_status",
			"sync_error",
			"item_synced_on",
			"inventory_synced_on",
		],
		order_by="integration",
	)

	for row in rows:
		# Ecommerce Item stamps inventory_synced_on = 1970-01-01 on insert as "never synced"
		synced_on = max(
			(
				get_datetime(value)
				for value in (row.pop("item_synced_on"), row.pop("inventory_synced_on"))
				if value and get_datetime(value) > NEVER_SYNCED
			),
			default=None,
		)
		row["synced_on"] = synced_on.strftime("%d %b %Y, %H:%M") if synced_on else None
		row["sync_method"] = SYNC_NOW_METHODS.get((row.integration or "").lower())

	return rows
