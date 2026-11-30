# Copyright (c) 2022, Frappe and contributors
# For license information, please see license.txt


from datetime import datetime

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.model.document import Document
from frappe.utils import add_days, add_to_date, get_datetime, now_datetime, today


class AmazonSPAPISettings(Document):
	def before_validate(self):
		if not self.amazon_fields_map:
			self.set_default_fields_map()

	def validate(self):
		self.validate_amazon_fields_map()
		self.validate_after_date()

		if self.is_active == 1:
			self.validate_credentials()
			setup_custom_fields()
		else:
			self.enable_sync = 0

		if not self.max_retry_limit:
			self.max_retry_limit = 1
		elif self.max_retry_limit and self.max_retry_limit > 5:
			frappe.throw(frappe._("Value for <b>Max Retry Limit</b> must be less than or equal to 5."))

	def save(self):
		super().save()

		if not self.is_old_data_migrated:
			migrate_old_data()
			self.db_set("is_old_data_migrated", 1)

	def validate_amazon_fields_map(self):
		count = 0
		for field_map in self.amazon_fields_map:
			item_meta = frappe.get_meta("Item")
			field_meta = item_meta.get_field(field_map.item_field)

			if field_map.item_field and not field_meta:
				frappe.throw(
					_("Row #{0}: Item Field {1} does not exist.").format(
						field_map.idx, frappe.bold(field_map.item_field)
					)
				)

			if field_map.use_to_find_item_code:
				# `Item Field` is required if `Use To Find Item Code` is checked.
				if not field_map.item_field:
					frappe.throw(_("Row #{0}: Item Field is required.").format(field_map.idx))

				# `Item Field` should be unique if `Use To Find Item Code` is checked.
				elif not field_meta.unique:
					frappe.throw(
						_("Row #{0}: Item Field {1} must be unique.").format(
							field_map.idx, frappe.bold(field_map.item_field)
						)
					)

				count += 1

		if count == 0:
			frappe.throw(_("At least one field must be selected to find the item code."))
		elif count > 1:
			frappe.throw(_("Only one field can be selected to find the item code."))

	def validate_after_date(self):
		if datetime.strptime(add_days(today(), -30), "%Y-%m-%d") > datetime.strptime(
			self.after_date, "%Y-%m-%d"
		):
			frappe.throw(_("The date must be within the last 30 days."))

	def validate_credentials(self):
		from ecommerce_integrations.amazon.doctype.amazon_sp_api_settings.amazon_repository import (
			validate_amazon_sp_api_credentials,
		)

		validate_amazon_sp_api_credentials(
			iam_arn=self.get("iam_arn"),
			client_id=self.get("client_id"),
			client_secret=self.get_password("client_secret"),
			refresh_token=self.get("refresh_token"),
			aws_access_key=self.get("aws_access_key"),
			aws_secret_key=self.get_password("aws_secret_key"),
			country=self.get("country"),
		)

	@frappe.whitelist()
	def set_default_fields_map(self):
		for field_map in [
			{"amazon_field": "ASIN", "item_field": "item_code", "use_to_find_item_code": 1},
			{
				"amazon_field": "SellerSKU",
				"item_field": None,
				"use_to_find_item_code": 0,
			},
			{
				"amazon_field": "Title",
				"item_field": None,
				"use_to_find_item_code": 0,
			},
		]:
			self.append("amazon_fields_map", field_map)

	@frappe.whitelist()
	def get_order_details(self):
		from ecommerce_integrations.amazon.doctype.amazon_sp_api_settings.amazon_repository import (
			get_orders,
		)

		if self.is_active == 1:
			job_name = f"Get Amazon Orders - {self.name}"

			if frappe.db.get_all("RQ Job", {"job_name": job_name, "status": ["in", ["queued", "started"]]}):
				return frappe.msgprint(_("The order details are currently being fetched in the background."))

			frappe.enqueue(
				job_name=job_name,
				method=get_orders,
				amz_setting_name=self.name,
				created_after=self.after_date,
				timeout=4000,
				now=frappe.flags.in_test,
			)

			frappe.msgprint(_("Order details will be fetched in the background."))
		else:
			frappe.msgprint(_("Please enable the Amazon SP API Settings {0}.").format(frappe.bold(self.name)))

	def is_enabled(self) -> bool:
		return bool(self.is_active)

	def get_merged_warehouses(self) -> list[str]:
		"""ERPNext warehouses whose stock is summed into one Amazon quantity per item."""
		return list({row.erpnext_warehouse for row in self.amazon_warehouse_mapping if row.erpnext_warehouse})

	def get_item_price(self, item_code):
		if not self.price_list:
			return None
		return frappe.db.get_value(
			"Item Price",
			{"item_code": item_code, "price_list": self.price_list, "selling": 1},
			"price_list_rate",
		)

# Called via a hook in every hour.
def schedule_get_order_details():
	"""Only fetch orders created/updated since the last successful run, instead
	of replaying the entire history since `after_date` every single hour. The
	old behaviour meant this job's workload only ever grew as more orders
	accumulated, until it started exceeding the scheduler's timeout and
	stopped completing any run at all — new orders then never got a chance
	to sync.

	`last_order_sync` is NEVER advanced past an order that isn't fully
	resolved yet (still Pending, or seen but missing a finalized price) —
	`CreatedAfter` filters purely by creation time, so once the cursor moves
	past an order's creation time, a later run can never match it again even
	after Amazon finalizes it. `get_orders()` reports the earliest such
	not-yet-resolved order's purchase date; the cursor is capped there
	(with a 15-minute safety margin) instead of advancing to "now", so that
	order stays inside every subsequent run's window until it's actually
	synced or permanently skippable (e.g. cancelled with no items).

	Exception: an order stuck unresolved for longer than PENDING_ORDER_GRACE_HOURS
	is almost certainly stuck for good on Amazon's side (normal orders clear
	"Pending" within hours), not something a later run will ever resolve —
	without this, one such order would silently stall the entire sync forever.
	Past that grace period the cursor advances anyway and the order is logged
	for manual follow-up instead.
	"""
	from ecommerce_integrations.amazon.doctype.amazon_sp_api_settings.amazon_repository import (
		get_orders,
	)

	PENDING_ORDER_GRACE_HOURS = 48

	amz_settings = frappe.get_all(
		"Amazon SP API Settings",
		filters={"is_active": 1, "enable_sync": 1},
		fields=["name", "after_date", "last_order_sync"],
	)

	for amz_setting in amz_settings:
		run_started_at = now_datetime()
		created_after = get_datetime(amz_setting.last_order_sync or amz_setting.after_date).isoformat()

		_, earliest_unresolved = get_orders(amz_setting_name=amz_setting.name, created_after=created_after)

		cursor_ceiling = run_started_at
		if earliest_unresolved:
			# Amazon's PurchaseDate strings (e.g. "...Z") parse as timezone-aware,
			# but now_datetime() is naive — strip tzinfo so they're comparable.
			unresolved_since = get_datetime(earliest_unresolved).replace(tzinfo=None)
			if add_to_date(unresolved_since, hours=PENDING_ORDER_GRACE_HOURS) < run_started_at:
				frappe.log_error(
					title=f"Amazon order stuck unresolved for {amz_setting.name} — sync cursor advancing past it",
					message=(
						f"An order purchased {earliest_unresolved} is still unresolved after "
						f"{PENDING_ORDER_GRACE_HOURS}h (longer than any normal order should stay "
						f"Pending). The sync cursor is advancing past it rather than stalling "
						f"indefinitely — check this order manually on Amazon Seller Central; it "
						f"will no longer be retried automatically."
					),
				)
			else:
				cursor_ceiling = unresolved_since

		frappe.db.set_value(
			"Amazon SP API Settings",
			amz_setting.name,
			"last_order_sync",
			add_to_date(cursor_ceiling, minutes=-15),
			update_modified=False,
		)



def setup_custom_fields():
	custom_fields = {
		"Sales Order": [
			dict(
				fieldname="amazon_order_id",
				label="Amazon Order ID",
				fieldtype="Data",
				insert_after="title",
				read_only=1,
				print_hide=1,
			)
		],
		"Ecommerce Item": [
			dict(
				fieldname="amazon_product_type",
				label="Amazon Product Type",
				fieldtype="Data",
				insert_after="sku",
				depends_on="eval:doc.integration == 'Amazon'",
				description=(
					"Amazon product type/category code (from Amazon's Product Type "
					"taxonomy, e.g. HEADPHONES). Required by Amazon's API for stock/"
					"price sync (patch_listing_item) even on an existing listing — "
					"set this once per mapped item."
				),
			),
			dict(
				fieldname="is_fba",
				label="Fulfilled by Amazon (FBA)",
				fieldtype="Check",
				default="0",
				insert_after="amazon_product_type",
				depends_on="eval:doc.integration == 'Amazon'",
				description=(
					"Auto-detected from Amazon on every sync (manual 'Sync Now' or the "
					"scheduled job). When checked, stock is NOT pushed for this SKU — "
					"Amazon manages FBA inventory directly; price still syncs normally. "
					"You can tick/untick this manually, but the next sync re-checks "
					"Amazon and may overwrite it."
				),
			),
		],
	}

	create_custom_fields(custom_fields)


def migrate_old_data():
	column_exists = frappe.db.has_column("Item", "amazon_item_code")

	if column_exists:
		item = frappe.qb.DocType("Item")
		items = (frappe.qb.from_(item).select("*").where(item.amazon_item_code.notnull())).run(as_dict=True)

		for item in items:
			if not frappe.db.exists("Ecommerce Item", {"erpnext_item_code": item.name}):
				ecomm_item = frappe.new_doc("Ecommerce Item")
				ecomm_item.integration = "Amazon"
				ecomm_item.erpnext_item_code = item.name
				ecomm_item.integration_item_code = item.amazon_item_code
				ecomm_item.has_variants = 0
				ecomm_item.sku = item.amazon_item_code
				ecomm_item.flags.ignore_mandatory = True
				ecomm_item.save(ignore_permissions=True)
