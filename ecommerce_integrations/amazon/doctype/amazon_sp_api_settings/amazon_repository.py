# Copyright (c) 2022, Frappe and contributors
# For license information, please see license.txt


import time
import urllib

import dateutil
import frappe
from frappe import _
from frappe.utils import flt

from ecommerce_integrations.amazon.doctype.amazon_sp_api_settings.amazon_sp_api import (
	SPAPI,
	CatalogItems,
	Finances,
	ListingsItems,
	Orders,
	SPAPIError,
)
from ecommerce_integrations.amazon.doctype.amazon_sp_api_settings.amazon_sp_api_settings import (
	AmazonSPAPISettings,
)


class OrderPriceNotFinalized(Exception):
	"""Raised when an order's price hasn't been finalized by Amazon yet. The
	order must be retried on a later sync, not permanently skipped — callers
	use this to keep the rolling sync cursor from advancing past it.
	"""


def _truncate_to_column_length(meta, fieldname: str, value: str) -> str:
	"""Amazon's Title/other text fields routinely exceed ERPNext's default
	varchar column length (e.g. 140 for Data fields) — truncate rather than
	let Item.insert() throw CharacterLengthExceededError and abort the whole
	order sync over one long product title.
	"""
	df = meta.get_field(fieldname)
	if not df:
		return value

	column_type = frappe.db.type_map.get(df.fieldtype, (None, None))[0]
	if column_type != "varchar":
		return value

	max_length = frappe.utils.cint(df.get("length")) or frappe.utils.cint(
		frappe.db.type_map.get(df.fieldtype, (None, 140))[1]
	)
	if max_length and len(value) > max_length:
		return value[:max_length]
	return value


class AmazonRepository:
	def __init__(self, amz_setting: str | AmazonSPAPISettings) -> None:
		if isinstance(amz_setting, str):
			amz_setting = frappe.get_doc("Amazon SP API Settings", amz_setting)

		self.amz_setting = amz_setting
		self.instance_params = dict(
			iam_arn=self.amz_setting.iam_arn,
			client_id=self.amz_setting.client_id,
			client_secret=self.amz_setting.get_password("client_secret"),
			refresh_token=self.amz_setting.refresh_token,
			aws_access_key=self.amz_setting.aws_access_key,
			aws_secret_key=self.amz_setting.get_password("aws_secret_key"),
			country_code=self.amz_setting.country,
			seller_id=self.amz_setting.seller_id,
		)

	def return_as_list(self, input) -> list:
		if isinstance(input, list):
			return input
		else:
			return [input]

	def call_sp_api_method(self, sp_api_method, **kwargs) -> dict:
		errors = {}
		max_retries = self.amz_setting.max_retry_limit

		for _x in range(max_retries):
			try:
				result = sp_api_method(**kwargs)
				payload = result.get("payload")
				if payload is None:
					# make_request() never inspects the response itself, so an
					# error response (most commonly throttling/quota-exceeded,
					# which has no "payload" key) doesn't raise SPAPIError here —
					# it would otherwise pass straight through as `None` to the
					# caller. Treat it the same as a raised SPAPIError so it
					# gets retried with backoff instead of silently propagating.
					api_errors = result.get("errors") or [{}]
					error = api_errors[0].get("code", "-")
					if error not in errors:
						errors[error] = api_errors[0].get("message", "-")

					time.sleep(1)
					continue
				return payload
			except SPAPIError as e:
				if e.error not in errors:
					errors[e.error] = e.error_description

				time.sleep(1)
				continue

		for error in errors:
			msg = f"<b>Error:</b> {error}<br/><b>Error Description:</b> {errors.get(error)}"
			frappe.msgprint(msg, alert=True, indicator="red")
			frappe.log_error(
				message=f"{error}: {errors.get(error)}",
				title=f'Method "{sp_api_method.__name__}" failed',
			)

		self.amz_setting.enable_sync = 0
		self.amz_setting.save()

		frappe.throw(
			_("Scheduled sync has been temporarily disabled because maximum retries have been exceeded!")
		)

	def get_finances_instance(self) -> Finances:
		return Finances(**self.instance_params)

	def get_account(self, name) -> str:
		account_name = frappe.db.get_value("Account", {"account_name": f"Amazon {name}"})

		if not account_name:
			new_account = frappe.new_doc("Account")
			new_account.account_name = f"Amazon {name}"
			new_account.company = self.amz_setting.company
			new_account.parent_account = self.amz_setting.market_place_account_group
			new_account.insert(ignore_permissions=True)
			account_name = new_account.name

		return account_name

	def get_charges_and_fees(self, order_id) -> dict:
		finances = self.get_finances_instance()
		financial_events_payload = self.call_sp_api_method(
			sp_api_method=finances.list_financial_events_by_order_id, order_id=order_id
		)

		charges_and_fees = {"charges": [], "fees": []}

		while True:
			shipment_event_list = financial_events_payload.get("FinancialEvents", {}).get(
				"ShipmentEventList", []
			)
			next_token = financial_events_payload.get("NextToken")

			for shipment_event in shipment_event_list:
				if shipment_event:
					for shipment_item in shipment_event.get("ShipmentItemList", []):
						charges = shipment_item.get("ItemChargeList", [])
						fees = shipment_item.get("ItemFeeList", [])
						seller_sku = shipment_item.get("SellerSKU")

						for charge in charges:
							charge_type = charge.get("ChargeType")
							amount = charge.get("ChargeAmount", {}).get("CurrencyAmount", 0)

							if charge_type != "Principal" and float(amount) != 0:
								charge_account = self.get_account(charge_type)
								charges_and_fees.get("charges").append(
									{
										"charge_type": "Actual",
										"account_head": charge_account,
										"tax_amount": amount,
										"description": charge_type + " for " + seller_sku,
									}
								)

						for fee in fees:
							fee_type = fee.get("FeeType")
							amount = fee.get("FeeAmount", {}).get("CurrencyAmount", 0)

							if float(amount) != 0:
								fee_account = self.get_account(fee_type)
								charges_and_fees.get("fees").append(
									{
										"charge_type": "Actual",
										"account_head": fee_account,
										"tax_amount": amount,
										"description": fee_type + " for " + seller_sku,
									}
								)

			if not next_token:
				break

			financial_events_payload = self.call_sp_api_method(
				sp_api_method=finances.list_financial_events_by_order_id,
				order_id=order_id,
				next_token=next_token,
			)

		return charges_and_fees

	def get_orders_instance(self) -> Orders:
		return Orders(**self.instance_params)

	def create_item(self, order_item) -> str:
		def get_summary(amazon_item) -> dict:
			summaries = amazon_item.get("summaries") or []
			return summaries[0] if summaries else {}

		def create_item_group(amazon_item) -> str:
			summary = get_summary(amazon_item)
			item_group_name = (summary.get("browseClassification") or {}).get("displayName")

			if not item_group_name:
				raise KeyError("browseClassification.displayName")

			item_group = frappe.db.get_value("Item Group", filters={"item_group_name": item_group_name})

			if not item_group:
				new_item_group = frappe.new_doc("Item Group")
				new_item_group.item_group_name = item_group_name
				new_item_group.parent_item_group = self.amz_setting.parent_item_group
				new_item_group.insert()
				return new_item_group.item_group_name
			return item_group

		def create_brand(amazon_item) -> str:
			brand_name = get_summary(amazon_item).get("brand")

			if not brand_name:
				return

			existing_brand = frappe.db.get_value("Brand", filters={"brand": brand_name})

			if not existing_brand:
				brand = frappe.new_doc("Brand")
				brand.brand = brand_name
				brand.insert()
				return brand.brand
			return existing_brand

		def create_manufacturer(amazon_item) -> str:
			manufacturer_name = get_summary(amazon_item).get("manufacturer")

			if not manufacturer_name:
				return

			existing_manufacturer = frappe.db.get_value(
				"Manufacturer", filters={"short_name": manufacturer_name}
			)

			if not existing_manufacturer:
				manufacturer = frappe.new_doc("Manufacturer")
				manufacturer.short_name = manufacturer_name
				manufacturer.insert()
				return manufacturer.short_name
			return existing_manufacturer

		def create_item_price(amazon_item, item_code) -> None:
			list_price = (amazon_item.get("attributes") or {}).get("list_price") or []
			rate = list_price[0].get("value_with_tax") if list_price else 0

			item_price = frappe.new_doc("Item Price")
			item_price.price_list = self.amz_setting.price_list
			item_price.price_list_rate = rate or 0
			item_price.item_code = item_code
			item_price.insert()

		def create_ecommerce_item(order_item, item_code) -> None:
			ecommerce_item = frappe.new_doc("Ecommerce Item")
			ecommerce_item.integration = frappe.get_meta("Amazon SP API Settings").module
			ecommerce_item.erpnext_item_code = item_code
			ecommerce_item.integration_item_code = order_item["ASIN"]
			ecommerce_item.sku = order_item["SellerSKU"]
			ecommerce_item.insert(ignore_permissions=True)

		catalog_items = self.get_catalog_items_instance()
		amazon_item = catalog_items.get_catalog_item(order_item["ASIN"])

		item = frappe.new_doc("Item")
		item_meta = frappe.get_meta("Item")

		for field_map in self.amz_setting.amazon_fields_map:
			if field_map.use_to_find_item_code:
				item.item_code = order_item[field_map.amazon_field]

			if field_map.item_field:
				value = order_item[field_map.amazon_field]
				if isinstance(value, str):
					value = _truncate_to_column_length(item_meta, field_map.item_field, value)
				setattr(item, field_map.item_field, value)

		item.item_group = create_item_group(amazon_item)
		item.brand = create_brand(amazon_item)
		item.manufacturer = create_manufacturer(amazon_item)
		item.insert(ignore_permissions=True)

		create_item_price(amazon_item, item.item_code)
		create_ecommerce_item(order_item, item.item_code)

		return item.item_code

	def get_item_code(self, order_item) -> str:
		asin = order_item.get("ASIN")
		if asin:
			mapped_item_code = frappe.db.get_value(
				"Ecommerce Item",
				{"integration": "Amazon", "integration_item_code": asin},
				"erpnext_item_code",
			)
			if mapped_item_code:
				return mapped_item_code

		for field_map in self.amz_setting.amazon_fields_map:
			if field_map.use_to_find_item_code:
				item_code = frappe.db.get_value(
					"Item",
					filters={field_map.item_field: order_item[field_map.amazon_field]},
					fieldname="item_code",
				)

				if item_code:
					return item_code
				elif not self.amz_setting.create_item_if_not_exists:
					field_label = frappe.get_meta("Item").get_label(field_map.item_field)
					frappe.throw(
						_("Item not found with {0} ({1}) = {2}.").format(
							frappe.bold(field_label),
							field_map.item_field,
							frappe.bold(order_item[field_map.amazon_field]),
						)
					)

				break
		else:
			frappe.throw(_("At least one field must be selected to find the item code."))

		item_code = self.create_item(order_item)
		return item_code

	def get_order_items(self, order_id) -> list:
		orders = self.get_orders_instance()
		order_items_payload = self.call_sp_api_method(sp_api_method=orders.get_order_items, order_id=order_id)

		final_order_items = []
		warehouse = self.amz_setting.warehouse

		while True:
			order_items_list = order_items_payload.get("OrderItems")
			next_token = order_items_payload.get("NextToken")

			for order_item in order_items_list:
				if order_item.get("QuantityOrdered") > 0:
					qty = order_item.get("QuantityOrdered")
					# ItemPrice is the pre-discount price of the whole line (unit price x
					# quantity); PromotionDiscount is also a line total. Subtract it to get
					# what the buyer actually paid (handles special/promo-priced orders).
					item_price = flt(order_item.get("ItemPrice", {}).get("Amount", 0))
					promo_discount = flt(order_item.get("PromotionDiscount", {}).get("Amount", 0))
					final_order_items.append(
						{
							"item_code": self.get_item_code(order_item),
							"item_name": order_item.get("SellerSKU"),
							"description": order_item.get("Title"),
							"rate": (item_price - promo_discount) / qty,
							"qty": qty,
							"stock_uom": "Nos",
							"warehouse": warehouse,
							"conversion_factor": 1.0,
							# Amazon omits ItemPrice entirely while the order is still
							# "Pending" (payment/tax not finalized). Flag this so
							# create_sales_order can defer instead of guessing.
							"has_amazon_price": "ItemPrice" in order_item,
						}
					)

			if not next_token:
				break

			order_items_payload = self.call_sp_api_method(
				sp_api_method=orders.get_order_items,
				order_id=order_id,
				next_token=next_token,
			)

		return final_order_items

	def create_sales_order(self, order) -> str | None:
		def create_customer(order) -> str:
			order_customer_name = ""
			buyer_info = order.get("BuyerInfo")

			if buyer_info and buyer_info.get("BuyerEmail"):
				order_customer_name = buyer_info.get("BuyerEmail")
			else:
				order_customer_name = f"Buyer - {order.get('AmazonOrderId')}"

			existing_customer_name = frappe.db.get_value(
				"Customer", filters={"name": order_customer_name}, fieldname="name"
			)

			if existing_customer_name:
				filters = [
					["Dynamic Link", "link_doctype", "=", "Customer"],
					["Dynamic Link", "link_name", "=", existing_customer_name],
					["Dynamic Link", "parenttype", "=", "Contact"],
				]

				existing_contacts = frappe.get_list("Contact", filters)

				if not existing_contacts:
					new_contact = frappe.new_doc("Contact")
					new_contact.first_name = order_customer_name
					new_contact.append(
						"links",
						{"link_doctype": "Customer", "link_name": existing_customer_name},
					)
					new_contact.insert()

				return existing_customer_name
			else:
				new_customer = frappe.new_doc("Customer")
				new_customer.customer_name = order_customer_name
				new_customer.customer_group = self.amz_setting.customer_group
				new_customer.territory = self.amz_setting.territory
				new_customer.customer_type = self.amz_setting.customer_type
				new_customer.save()

				new_contact = frappe.new_doc("Contact")
				new_contact.first_name = order_customer_name
				new_contact.append("links", {"link_doctype": "Customer", "link_name": new_customer.name})

				new_contact.insert()

				return new_customer.name

		def create_address(order, customer_name) -> str | None:
			shipping_address = order.get("ShippingAddress")

			if not shipping_address:
				return
			else:
				make_address = frappe.new_doc("Address")
				make_address.address_line1 = shipping_address.get("AddressLine1", "Not Provided")
				make_address.city = shipping_address.get("City", "Not Provided")
				make_address.state = get_state_name_from_pincode(
					shipping_address.get("CountryCode", ""),
					shipping_address.get("PostalCode", ""),
					shipping_address.get("StateOrRegion", "").title(),
				)
				make_address.pincode = shipping_address.get("PostalCode")

				filters = [
					["Dynamic Link", "link_doctype", "=", "Customer"],
					["Dynamic Link", "link_name", "=", customer_name],
					["Dynamic Link", "parenttype", "=", "Address"],
				]
				existing_address = frappe.get_list("Address", filters)

				for address in existing_address:
					address_doc = frappe.get_doc("Address", address["name"])
					if (
						address_doc.address_line1 == make_address.address_line1
						and address_doc.pincode == make_address.pincode
					):
						return address

				make_address.append("links", {"link_doctype": "Customer", "link_name": customer_name})
				make_address.address_type = "Shipping"
				make_address.insert()

		order_id = order.get("AmazonOrderId")
		# Exclude cancelled Sales Orders — e.g. one created prematurely for an
		# order that was still Pending and later cancelled (manually or via
		# cleanup) so a correct one can be synced once the order is genuinely
		# ready. Only an active (draft/submitted) record counts as "already synced".
		so = frappe.db.get_value(
			"Sales Order",
			filters={"amazon_order_id": order_id, "docstatus": ["!=", 2]},
			fieldname="name",
		)

		if so:
			return so
		else:
			if order.get("OrderStatus") in ("Pending", "PendingAvailability"):
				# Amazon sometimes populates ItemPrice on a line item even while the
				# order itself is still "Pending" (payment not yet authorized) — so
				# has_amazon_price below isn't a reliable signal on its own. The
				# order's own OrderStatus is authoritative; check it first so a
				# since-cancelled-or-failed payment can't get booked as a sale.
				raise OrderPriceNotFinalized(order_id)

			items = self.get_order_items(order_id)

			if not items:
				return

			if any(not item.get("has_amazon_price") for item in items):
				# At least one line item's price hasn't been finalized by Amazon yet.
				# Skip for now rather than guessing with our own Item Price list —
				# raise so the caller keeps this order's purchase time inside the
				# sync cursor's window until a later run can retry it.
				raise OrderPriceNotFinalized(order_id)

			# with a common customer, buyer addresses would pile up on it and become its default address
			customer_name = self.amz_setting.get("customer")
			if not customer_name:
				customer_name = create_customer(order)
				create_address(order, customer_name)

			delivery_date = dateutil.parser.parse(order.get("LatestShipDate")).strftime("%Y-%m-%d")
			transaction_date = dateutil.parser.parse(order.get("PurchaseDate")).strftime("%Y-%m-%d")

			so = frappe.new_doc("Sales Order")
			so.amazon_order_id = order_id
			so.marketplace_id = order.get("MarketplaceId")
			so.customer = customer_name
			so.delivery_date = delivery_date
			so.transaction_date = transaction_date
			so.company = self.amz_setting.company
			so.selling_price_list = self.amz_setting.price_list
			so.ignore_pricing_rule = 1

			for item in items:
				item.pop("has_amazon_price")
				# Lock in Amazon's actual charged price (net of any promo/special-offer
				# discount) as-is — ignore_pricing_rule above stops pricing rules from
				# touching it, and setting price_list_rate here stops ERPNext
				# re-deriving it on save.
				item["price_list_rate"] = item["rate"]
				so.append("items", item)

			taxes_and_charges = self.amz_setting.taxes_charges

			if taxes_and_charges:
				charges_and_fees = self.get_charges_and_fees(order_id)

				for charge in charges_and_fees.get("charges"):
					so.append("taxes", charge)

				for fee in charges_and_fees.get("fees"):
					so.append("taxes", fee)

			so.insert(ignore_permissions=True)
			so.submit()

			return so.name

	def get_orders(self, created_after) -> tuple[list, str | None]:
		"""Returns (list of created Sales Order names, earliest_pending_purchase_date).

		`earliest_pending_purchase_date` is the purchase date of the oldest order in
		this window whose price Amazon hasn't finalized yet (see OrderPriceNotFinalized
		below). Callers MUST NOT advance their sync cursor past this value:
		`CreatedAfter` filters purely by creation time, so once the cursor moves past
		an order's creation time, that order can never be matched again by a later
		fetch — even after Amazon finalizes it. Returning None means every order in
		this window is fully resolved (synced or permanently skippable) and it's safe
		to advance the cursor all the way to "now".
		"""
		orders = self.get_orders_instance()
		# NOTE: `order_statuses`/`fulfillment_channels` below are sent through
		# `list_to_dict`, which encodes a list as `OrderStatuses[0]=...`,
		# `OrderStatuses[1]=...` — a format Amazon's Orders API does not
		# recognize, so it silently ignores these filters and returns orders
		# of EVERY status, including "Pending"/"PendingAvailability" (payment
		# not yet authorized). They're kept here for intent/documentation and
		# in case Amazon's API behaviour changes, but don't rely on them to
		# exclude anything — Pending orders are filtered out below instead,
		# per-item, via the real `has_amazon_price` check (which raises
		# OrderPriceNotFinalized and is tracked via `earliest_pending`).
		order_statuses = [
			"Unshipped",
			"PartiallyShipped",
			"Shipped",
			"InvoiceUnconfirmed",
			"Canceled",
			"Unfulfillable",
		]
		fulfillment_channels = ["FBA", "SellerFulfilled"]

		orders_payload = self.call_sp_api_method(
			sp_api_method=orders.get_orders,
			created_after=created_after,
			order_statuses=order_statuses,
			fulfillment_channels=fulfillment_channels,
			max_results=50,
		)

		sales_orders = []
		earliest_pending = None

		def note_pending(purchase_date):
			nonlocal earliest_pending
			if purchase_date and (earliest_pending is None or purchase_date < earliest_pending):
				earliest_pending = purchase_date

		while True:
			orders_list = orders_payload.get("Orders")
			next_token = orders_payload.get("NextToken")

			if not orders_list or len(orders_list) == 0:
				break

			for order in orders_list:
				order_id = order.get("AmazonOrderId")
				try:
					sales_order = self.create_sales_order(order)
					frappe.db.commit()
				except OrderPriceNotFinalized:
					frappe.db.rollback()
					note_pending(order.get("PurchaseDate"))
					continue
				except Exception:
					frappe.db.rollback()
					frappe.log_error(
						title=f"Amazon order sync failed: {order_id}",
						message=frappe.get_traceback(),
					)
					continue
				finally:
					# create_sales_order() makes one or more SP-API calls
					# (get_order_items, get_charges_and_fees) per order with no
					# pacing between orders — a back-to-back burst across a
					# large order list was triggering Amazon's throttling.
					time.sleep(0.3)

				if sales_order:
					sales_orders.append(sales_order)

			if not next_token:
				break

			orders_payload = self.call_sp_api_method(
				sp_api_method=orders.get_orders,
				created_after=created_after,
				next_token=next_token,
			)

		return sales_orders, earliest_pending

	def get_catalog_items_instance(self) -> CatalogItems:
		return CatalogItems(**self.instance_params)

	def get_listings_items_instance(self) -> ListingsItems:
		return ListingsItems(**self.instance_params)


def validate_amazon_sp_api_credentials(**args) -> None:
	api = SPAPI(
		iam_arn=args.get("iam_arn"),
		client_id=args.get("client_id"),
		client_secret=args.get("client_secret"),
		refresh_token=args.get("refresh_token"),
		aws_access_key=args.get("aws_access_key"),
		aws_secret_key=args.get("aws_secret_key"),
		country_code=args.get("country"),
	)

	try:
		# validate client_id, client_secret and refresh_token.
		api.get_access_token()

		# validate aws_access_key, aws_secret_key, region and iam_arn.
		api.get_auth()

	except SPAPIError as e:
		msg = f"<b>Error:</b> {e.error}<br/><b>Error Description:</b> {e.error_description}"
		frappe.throw(msg)


def get_orders(amz_setting_name, created_after) -> tuple[list, str | None]:
	ar = AmazonRepository(amz_setting_name)
	return ar.get_orders(created_after)


def get_state_name_from_pincode(country_code=None, postal_code=None, state=None):
	if not all((country_code, postal_code)):
		return state

	def get_first_three_digits(value):
		if isinstance(value, str):
			if len(value.strip()) == 6 and value.strip().isdigit():
				return int(value[:3])
		elif isinstance(value, int):
			if len(str(value)) == 6:
				return int(str(value)[:3])

	if "india_compliance" in frappe.get_installed_apps() and country_code.lower() == "in":
		from india_compliance.gst_india.constants import STATE_PINCODE_MAPPING

		first_three_digits = get_first_three_digits(postal_code)

		if first_three_digits:
			state_name = ""
			for _state, _range in STATE_PINCODE_MAPPING.items():
				if isinstance(_range[0], tuple):
					for c_range in _range:
						lower_range, upper_range = c_range
						if lower_range <= first_three_digits <= upper_range:
							state_name = _state
							if state and state[0].lower() == _state[0].lower():
								return _state
				else:
					lower_range, upper_range = _range
					if lower_range <= first_three_digits <= upper_range:
						state_name = _state
						if state and state[0].lower() == _state[0].lower():
							return _state
			if state_name:
				return state_name

	return state
