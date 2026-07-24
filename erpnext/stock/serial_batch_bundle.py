from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.model.naming import NamingSeries, parse_naming_series
from frappe.query_builder.functions import Max, Sum
from frappe.utils import add_days, cint, cstr, flt, get_link_to_form, getdate, now, parse_json
from pypika import Order

from erpnext.stock.valuation import round_off_if_near_zero

CONSUMED_SERIAL_NO_STOCK_ENTRY_PURPOSES = (
	"Manufacture",
	"Material Issue",
	"Repack",
	"Material Consumption for Manufacture",
)
INACTIVE_SERIAL_NO_STOCK_ENTRY_PURPOSES = ("Disassemble", "Material Receipt")


def get_serial_no_status(sle):
	warehouse = sle.warehouse if sle.actual_qty > 0 else None
	if warehouse:
		return "Active"

	status = get_status_for_serial_nos(sle)
	if sle.voucher_type == "Stock Entry" and sle.actual_qty < 0:
		purpose = frappe.get_cached_value("Stock Entry", sle.voucher_no, "purpose")
		if purpose in INACTIVE_SERIAL_NO_STOCK_ENTRY_PURPOSES:
			status = "Inactive"

	return status


def get_status_for_serial_nos(sle):
	status = "Inactive"
	if sle.actual_qty < 0:
		status = "Delivered"
		if sle.voucher_type == "Stock Entry":
			purpose = frappe.get_cached_value("Stock Entry", sle.voucher_no, "purpose")
			if purpose in CONSUMED_SERIAL_NO_STOCK_ENTRY_PURPOSES:
				status = "Consumed"

		if sle.is_cancelled == 1 and (
			sle.voucher_type in ["Purchase Invoice", "Purchase Receipt"] or status == "Consumed"
		):
			status = "Inactive"

	return status


class SerialBatchBundle:
	def __init__(self, **kwargs):
		for key, value in kwargs.items():
			setattr(self, key, value)

		self.set_item_details()
		self.process_serial_and_batch_bundle()
		if self.sle.is_cancelled:
			self.delink_serial_and_batch_bundle()

		self.post_process()

	def process_serial_and_batch_bundle(self):
		if self.item_details.has_serial_no:
			self.process_serial_no()
		elif self.item_details.has_batch_no:
			self.process_batch_no()

	def set_item_details(self):
		fields = [
			"has_batch_no",
			"has_serial_no",
			"item_name",
			"item_group",
			"serial_no_series",
			"create_new_batch",
			"batch_number_series",
		]

		self.item_details = frappe.get_cached_value("Item", self.sle.item_code, fields, as_dict=1)

	def process_serial_no(self):
		if (
			not self.sle.is_cancelled
			and self.item_details.has_serial_no == 1
			and not self.has_sll_native_entries()
		):
			self.make_serial_batch_no_bundle()

	def is_material_transfer(self):
		allowed_types = [
			"Material Transfer",
			"Send to Subcontractor",
			"Material Transfer for Manufacture",
		]

		if (
			self.sle.voucher_type == "Stock Entry"
			and not self.sle.is_cancelled
			and frappe.get_cached_value("Stock Entry", self.sle.voucher_no, "purpose") in allowed_types
		):
			return True

	def make_serial_batch_no_bundle_for_material_transfer(self):
		# The source leg's entries are SLL-native - the target leg shares the same
		# voucher_detail_no but a different warehouse and needs its own copy of the same
		# composition, qty sign flipped.
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			duplicate_location_entries_for_transfer,
		)

		duplicate_location_entries_for_transfer(self.sle)

	def make_serial_batch_no_bundle(self):
		self.validate_item()
		if self.sle.actual_qty > 0 and self.is_material_transfer():
			self.make_serial_batch_no_bundle_for_material_transfer()
			return

		entries = SerialBatchCreation(
			{
				"item_code": self.item_code,
				"warehouse": self.warehouse,
				"posting_datetime": self.sle.posting_datetime,
				"voucher_type": self.sle.voucher_type,
				"voucher_no": self.sle.voucher_no,
				"voucher_detail_no": self.sle.voucher_detail_no,
				"qty": self.sle.actual_qty,
				"type_of_transaction": "Inward" if self.sle.actual_qty > 0 else "Outward",
				"company": self.company,
				"is_rejected": self.is_rejected_entry(),
				"is_packed": self.is_packed_entry(),
				"make_bundle_from_sle": 1,
			}
		).make_location_ledger_entries()

		if entries:
			self.apply_ledger_entries(entries)

	def validate_actual_qty(self, sn_doc):
		link = get_link_to_form("Serial and Batch Bundle", sn_doc.name)

		condition = {
			"Inward": self.sle.actual_qty > 0,
			"Outward": self.sle.actual_qty < 0,
		}.get(sn_doc.type_of_transaction)

		if not condition and self.sle.actual_qty:
			correct_type = "Inward"
			if sn_doc.type_of_transaction == "Inward":
				correct_type = "Outward"

			msg = f"The type of transaction of Serial and Batch Bundle {link} is {bold(sn_doc.type_of_transaction)} but as per the Actual Qty {self.sle.actual_qty} for the item {bold(self.sle.item_code)} in the {self.sle.voucher_type} {self.sle.voucher_no} the type of transaction should be {bold(correct_type)}"
			frappe.throw(_(msg), title=_("Incorrect Type of Transaction"))

		precision = sn_doc.precision("total_qty")
		if self.sle.actual_qty and flt(sn_doc.total_qty, precision) != flt(self.sle.actual_qty, precision):
			msg = f"Total qty {flt(sn_doc.total_qty, precision)} of Serial and Batch Bundle {link} is not equal to Actual Qty {flt(self.sle.actual_qty, precision)} in the {self.sle.voucher_type} {self.sle.voucher_no}"
			frappe.throw(_(msg))

	def validate_item(self):
		msg = ""
		if self.sle.actual_qty > 0:
			if not self.item_details.has_batch_no and not self.item_details.has_serial_no:
				msg = f"Item {self.item_code} is not a batch or serial no item"

			if self.item_details.has_serial_no and not self.item_details.serial_no_series:
				msg += f". If you want auto pick serial bundle, then kindly set Serial No Series in Item {self.item_code}"

			if (
				self.item_details.has_batch_no
				and not self.item_details.batch_number_series
				and not frappe.get_single_value("Stock Settings", "naming_series_prefix")
			):
				msg += f". If you want auto pick batch bundle, then kindly set Batch Number Series in Item {self.item_code}"

		elif self.sle.actual_qty < 0:
			if not frappe.get_single_value(
				"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
			):
				msg += ". If you want auto pick serial/batch bundle, then kindly enable 'Auto Create Serial and Batch Bundle' in Stock Settings."

		if msg:
			error_msg = (
				f"Serial and Batch Bundle not set for item {self.item_code} in warehouse {self.warehouse}"
				+ msg
			)
			frappe.throw(_(error_msg))

	def apply_ledger_entries(self, entries):
		"""Sibling of the old set_serial_and_batch_bundle: composition is already persisted to
		Stock Location Ledger by make_location_ledger_entries, so there's no bundle name left to
		write back anywhere - only the auto-created flag and the display fields on the child row
		still need updating."""
		self.sle.auto_created_serial_and_batch_bundle = 1
		self.sle.db_set({"auto_created_serial_and_batch_bundle": 1})

		if self.is_rejected_entry():
			return

		values_to_update = {}

		if self.sle.actual_qty < 0 and self.is_material_transfer():
			basic_rate = flt(self.sle.incoming_rate)
			ste_detail = frappe.db.get_value(
				"Stock Entry Detail",
				self.sle.voucher_detail_no,
				["additional_cost", "landed_cost_voucher_amount", "transfer_qty"],
				as_dict=True,
			)

			additional_cost = 0.0

			if ste_detail:
				additional_cost = (
					flt(ste_detail.additional_cost) + flt(ste_detail.landed_cost_voucher_amount)
				) / flt(ste_detail.transfer_qty)

			values_to_update["basic_rate"] = basic_rate
			values_to_update["valuation_rate"] = basic_rate + additional_cost

		if not frappe.get_single_value(
			"Stock Settings", "do_not_update_serial_batch_on_creation_of_auto_bundle"
		):
			serial_nos = [d["serial_no"] for d in entries if d.get("serial_no")]
			batch_nos = list(dict.fromkeys(d["batch_no"] for d in entries if d.get("batch_no")))
			if serial_nos:
				values_to_update["serial_no"] = ",".join(cstr(sn) for sn in serial_nos)
			elif len(batch_nos) == 1:
				values_to_update["batch_no"] = batch_nos[0]

		if not values_to_update:
			return

		doctype = self.child_doctype
		name = self.sle.voucher_detail_no
		if self.is_packed_entry():
			doctype = "Packed Item"
			name = self.get_packed_item_row()

		if name:
			frappe.db.set_value(doctype, name, values_to_update)

	def get_packed_item_row(self):
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import has_bundled_entries

		candidates = frappe.get_all(
			"Packed Item",
			filters={"parent_detail_docname": self.sle.voucher_detail_no, "item_code": self.sle.item_code},
			pluck="name",
			order_by="idx asc",
		)
		if not candidates:
			return None

		for name in candidates:
			if not has_bundled_entries(self.sle.voucher_type, self.sle.voucher_no, name, self.sle.warehouse):
				return name

		return candidates[0]

	@property
	def child_doctype(self):
		child_doctype = self.sle.voucher_type + " Item"

		if self.sle.voucher_type == "Subcontracting Receipt" and self.sle.dependant_sle_voucher_detail_no:
			child_doctype = "Subcontracting Receipt Supplied Item"

		if self.sle.voucher_type == "Stock Entry":
			child_doctype = "Stock Entry Detail"

		if self.sle.voucher_type == "Asset Capitalization":
			child_doctype = "Asset Capitalization Stock Item"

		if self.sle.voucher_type == "Asset Repair":
			child_doctype = "Asset Repair Consumed Item"

		return child_doctype

	def is_rejected_entry(self):
		return is_rejected(self.sle.voucher_type, self.sle.voucher_detail_no, self.sle.warehouse)

	def is_packed_entry(self):
		if self.sle.voucher_type in ["Delivery Note", "Sales Invoice"]:
			item_code = frappe.db.get_value(
				self.sle.voucher_type + " Item",
				self.sle.voucher_detail_no,
				"item_code",
			)

			if item_code != self.sle.item_code:
				return frappe.db.get_value("Item", item_code, "is_stock_item") == 0

		return False

	def process_batch_no(self):
		if (
			not self.sle.is_cancelled
			and self.item_details.has_batch_no == 1
			and not self.has_sll_native_entries()
			and (
				(self.item_details.create_new_batch and self.sle.actual_qty > 0)
				or (
					frappe.get_single_value(
						"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
					)
					and self.sle.actual_qty < 0
				)
			)
		):
			self.make_serial_batch_no_bundle()

	def has_sll_native_entries(self):
		# A migrated creation path (upsert_draft_ledger_entries) never populates
		# sle.serial_and_batch_bundle, so this is the only way to tell "nothing was created"
		# apart from "an SLL-native bundle already exists and just needs no fallback creation".
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import has_bundled_entries

		return has_bundled_entries(
			self.sle.voucher_type, self.sle.voucher_no, self.sle.voucher_detail_no, self.sle.warehouse
		)

	def get_sll_native_serial_nos(self):
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			get_serial_nos_for_voucher,
		)

		return get_serial_nos_for_voucher(
			self.sle.voucher_type, self.sle.voucher_no, self.sle.voucher_detail_no, self.sle.warehouse
		)

	def delink_serial_and_batch_bundle(self):
		if self.is_pos_or_asset_repair_transaction():
			return

		update_values = {
			"serial_and_batch_bundle": "",
		}

		if is_rejected(self.sle.voucher_type, self.sle.voucher_detail_no, self.sle.warehouse):
			update_values["rejected_serial_and_batch_bundle"] = ""

		frappe.db.set_value(self.child_doctype, self.sle.voucher_detail_no, update_values)
		if self.child_doctype == "Delivery Note":
			frappe.db.set_value(
				"Packed Item", {"parent_detail_docname": self.sle.voucher_detail_no}, update_values
			)

		frappe.db.set_value(
			"Serial and Batch Bundle",
			{"voucher_no": self.sle.voucher_no, "voucher_type": self.sle.voucher_type},
			{"is_cancelled": 1},
		)

		frappe.db.set_value(
			"Serial and Batch Entry",
			{"voucher_no": self.sle.voucher_no, "voucher_type": self.sle.voucher_type},
			{"is_cancelled": 1},
		)

		if self.sle.get("serial_and_batch_bundle"):
			frappe.get_cached_doc(
				"Serial and Batch Bundle", self.sle.get("serial_and_batch_bundle")
			).validate_serial_and_batch_inventory()

	def post_process(self):
		if (
			not self.sle.get("serial_and_batch_bundle")
			and not self.sle.serial_no
			and not self.sle.batch_no
			and not self.has_sll_native_entries()
		):
			return

		if self.sle.get("serial_and_batch_bundle"):
			docstatus = frappe.get_cached_value(
				"Serial and Batch Bundle", self.sle.get("serial_and_batch_bundle"), "docstatus"
			)

			if docstatus == 0:
				self.submit_serial_and_batch_bundle()

			if (
				frappe.db.count(
					"Serial and Batch Entry",
					{"parent": self.sle.get("serial_and_batch_bundle"), "docstatus": 0},
				)
				> 0
			) and not self.sle.is_cancelled:
				frappe.throw(
					_("Serial and Batch Bundle {0} is not submitted").format(
						bold(self.sle.get("serial_and_batch_bundle"))
					)
				)
		elif not self.sle.is_cancelled and self.has_sll_native_entries():
			# Mirrors the bundle-submit revalidation above (duplicate/already-delivered serial
			# checks) - must run before set_warehouse_and_status_in_serial_nos below flips each
			# serial's status, or an "already Delivered" reuse would pass by the time it's checked.
			from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
				validate_ledger_promotion,
			)

			validate_ledger_promotion(self.sle)

		if self.item_details.has_serial_no == 1:
			self.set_warehouse_and_status_in_serial_nos()

		if (
			self.sle.actual_qty > 0
			and self.item_details.has_serial_no == 1
			and self.item_details.has_batch_no == 1
		):
			self.set_batch_no_in_serial_nos()

		if self.sle.is_cancelled and self.sle.get("serial_and_batch_bundle"):
			self.cancel_serial_and_batch_bundle()

	def cancel_serial_and_batch_bundle(self):
		if self.is_pos_or_asset_repair_transaction():
			return

		doc = frappe.get_cached_doc("Serial and Batch Bundle", self.sle.get("serial_and_batch_bundle"))
		if doc.docstatus == 1:
			doc.cancel()

	def is_pos_or_asset_repair_transaction(self):
		voucher_type = frappe.get_cached_value(
			"Serial and Batch Bundle", self.sle.get("serial_and_batch_bundle"), "voucher_type"
		)

		if (
			self.sle.voucher_type == "Sales Invoice"
			and self.sle.get("serial_and_batch_bundle")
			and voucher_type == "POS Invoice"
		):
			return True

		if (
			self.sle.voucher_type == "Stock Entry"
			and self.sle.get("serial_and_batch_bundle")
			and voucher_type == "Asset Repair"
		):
			return True

	def submit_serial_and_batch_bundle(self):
		doc = frappe.get_doc("Serial and Batch Bundle", self.sle.get("serial_and_batch_bundle"))
		if self.sle.voucher_detail_no and doc.voucher_detail_no != self.sle.voucher_detail_no:
			doc.voucher_detail_no = self.sle.voucher_detail_no

		self.validate_actual_qty(doc)

		doc.flags.ignore_voucher_validation = True
		doc.submit()

	def set_warehouse_and_status_in_serial_nos(self):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos as get_parsed_serial_nos

		if self.sle.get("auto_created_serial_and_batch_bundle") and self.sle.actual_qty > 0:
			return

		serial_nos = get_serial_nos(self.sle.get("serial_and_batch_bundle"))
		if not self.sle.get("serial_and_batch_bundle") and self.sle.serial_no:
			serial_nos = get_parsed_serial_nos(self.sle.serial_no)
		if not serial_nos and not self.sle.get("serial_and_batch_bundle"):
			serial_nos = self.get_sll_native_serial_nos()

		if not serial_nos:
			return

		if self.sle.voucher_type == "Stock Reconciliation" and self.sle.actual_qty > 0:
			self.update_serial_no_status_for_stock_reco(serial_nos)
			return

		self.update_serial_no_status_warehouse(self.sle, serial_nos)

	def get_status_for_serial_nos(self, sle):
		return get_status_for_serial_nos(sle)

	def update_serial_no_status_warehouse(self, sle, serial_nos):
		warehouse = sle.warehouse if sle.actual_qty > 0 else None

		if isinstance(serial_nos, str):
			serial_nos = [serial_nos]

		status = get_serial_no_status(sle)

		customer = None
		if sle.voucher_type in ["Sales Invoice", "Delivery Note"] and sle.actual_qty < 0:
			customer = frappe.get_cached_value(sle.voucher_type, sle.voucher_no, "customer")

		sn_table = frappe.qb.DocType("Serial No")

		query = (
			frappe.qb.update(sn_table)
			.set(sn_table.warehouse, warehouse)
			.set(
				sn_table.status,
				"Active"
				if warehouse
				else status
				if (sn_table.reference_name != sle.voucher_no or sle.is_cancelled != 1)
				else "Inactive",
			)
			.set(sn_table.company, sle.company)
			.set(sn_table.customer, customer)
			.where(sn_table.name.isin(serial_nos))
		)

		if status == "Delivered":
			warranty_period = frappe.get_cached_value("Item", sle.item_code, "warranty_period")
			if warranty_period:
				warranty_expiry_date = add_days(getdate(sle.posting_datetime), cint(warranty_period))
				query = query.set(sn_table.warranty_expiry_date, warranty_expiry_date)
				query = query.set(sn_table.warranty_period, warranty_period)
		else:
			query = query.set(sn_table.warranty_expiry_date, None)
			query = query.set(sn_table.warranty_period, 0)

		query.run()

	def update_serial_no_status_for_stock_reco(self, serial_nos):
		for serial_no in serial_nos:
			sle_doctype = frappe.qb.DocType("Stock Ledger Entry")
			sll_table = frappe.qb.DocType("Stock Location Ledger")

			query = (
				frappe.qb.from_(sle_doctype)
				.inner_join(sll_table)
				.on(
					(sle_doctype.voucher_type == sll_table.voucher_type)
					& (sle_doctype.voucher_no == sll_table.voucher_no)
					& (sle_doctype.voucher_detail_no == sll_table.voucher_detail_no)
					& (sle_doctype.warehouse == sll_table.warehouse)
				)
				.select(
					sle_doctype.warehouse,
					sle_doctype.actual_qty,
					sle_doctype.voucher_type,
					sle_doctype.voucher_no,
					sle_doctype.is_cancelled,
					sle_doctype.item_code,
					sle_doctype.posting_datetime,
					sle_doctype.company,
				)
				.where(
					(sll_table.serial_no == serial_no)
					& (sle_doctype.is_cancelled == 0)
					& (sll_table.docstatus == 1)
				)
				.orderby(sle_doctype.posting_datetime, order=Order.desc)
				.orderby(sle_doctype.creation, order=Order.desc)
				.limit(1)
			)

			sle = query.run(as_dict=1)
			if sle:
				self.update_serial_no_status_warehouse(sle[0], serial_no)

	def set_batch_no_in_serial_nos(self):
		if self.sle.get("serial_and_batch_bundle"):
			entries = frappe.get_all(
				"Serial and Batch Entry",
				fields=["serial_no", "batch_no"],
				filters={"parent": self.sle.get("serial_and_batch_bundle")},
			)
		else:
			from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
				get_voucher_entries,
			)

			entries = get_voucher_entries(
				self.sle.voucher_type,
				self.sle.voucher_no,
				self.sle.voucher_detail_no,
				self.sle.warehouse,
				fields=["serial_no", "batch_no"],
			)

		batch_serial_nos = {}
		for ledger in entries:
			batch_serial_nos.setdefault(ledger.batch_no, []).append(ledger.serial_no)

		for batch_no, serial_nos in batch_serial_nos.items():
			sn_table = frappe.qb.DocType("Serial No")
			(
				frappe.qb.update(sn_table)
				.set(sn_table.batch_no, batch_no)
				.where(sn_table.name.isin(serial_nos))
			).run()


def get_serial_nos(serial_and_batch_bundle, serial_nos=None):
	if not serial_and_batch_bundle:
		return []

	filters = {"parent": serial_and_batch_bundle, "serial_no": ("is", "set")}
	if isinstance(serial_and_batch_bundle, list):
		filters = {"parent": ("in", serial_and_batch_bundle)}

	if serial_nos:
		filters["serial_no"] = ("in", serial_nos)

	serial_nos = frappe.get_all("Serial and Batch Entry", filters=filters, order_by="idx", pluck="serial_no")

	return serial_nos


def get_batches_from_bundle(serial_and_batch_bundle, batches=None):
	if not serial_and_batch_bundle:
		return []

	filters = {"parent": serial_and_batch_bundle, "batch_no": ("is", "set")}
	if isinstance(serial_and_batch_bundle, list):
		filters = {"parent": ("in", serial_and_batch_bundle)}

	if batches:
		filters["batch_no"] = ("in", batches)

	entries = frappe.get_all(
		"Serial and Batch Entry", fields=["batch_no", "qty"], filters=filters, order_by="idx", as_list=1
	)
	if not entries:
		return frappe._dict({})

	return frappe._dict(entries)


def get_serial_nos_from_bundle(serial_and_batch_bundle, serial_nos=None):
	return get_serial_nos(serial_and_batch_bundle, serial_nos=serial_nos)


def get_serial_or_batch_nos(bundle):
	# For print format

	bundle_data = frappe.get_cached_value(
		"Serial and Batch Bundle", bundle, ["has_serial_no", "has_batch_no"], as_dict=True
	)

	fields = []
	if bundle_data.has_serial_no:
		fields.append("serial_no")

	if bundle_data.has_batch_no:
		fields.extend(["batch_no", "qty"])

	data = frappe.get_all("Serial and Batch Entry", fields=fields, filters={"parent": bundle})

	if bundle_data.has_serial_no and not bundle_data.has_batch_no:
		return ", ".join([d.serial_no for d in data])

	elif bundle_data.has_batch_no:
		html = "<table class= 'table table-borderless' style='margin-top: 0px;margin-bottom: 0px;'>"
		for d in data:
			if d.serial_no:
				html += f"<tr><td>{d.batch_no}</td><td>{d.serial_no}</td><td>{abs(d.qty)}</td></tr>"
			else:
				html += f"<tr><td>{d.batch_no}</td><td>{abs(d.qty)}</td></tr>"

		html += "</table>"

		return html


class SerialNoValuation:
	def __init__(self, **kwargs):
		for key, value in kwargs.items():
			setattr(self, key, value)

		self.calculate_stock_value_change()
		self.calculate_valuation_rate()

	def calculate_stock_value_change(self):
		if flt(self.sle.actual_qty) > 0:
			self.stock_value_change = flt(self.sle.actual_qty) * flt(self.sle.incoming_rate)

		else:
			self.serial_no_incoming_rate = defaultdict(float)
			self.stock_value_change = 0.0

			serial_nos = self.get_serial_nos()
			if not serial_nos:
				return

			result = self.get_serial_no_wise_incoming_rate(serial_nos)
			for serial_no in serial_nos:
				incoming_rate = result.get(serial_no)
				if incoming_rate is None:
					continue

				self.stock_value_change += incoming_rate
				self.serial_no_incoming_rate[serial_no] += incoming_rate

	def get_serial_no_wise_incoming_rate(self, serial_nos):
		bundle_child = frappe.qb.DocType("Stock Location Ledger")

		def get_latest_based_on_posting_datetime():
			# Get latest inward record based on posting datetime for each serial no

			latest_posting = (
				frappe.qb.from_(bundle_child)
				.select(
					bundle_child.serial_no,
					Max(bundle_child.posting_datetime).as_("max_posting_dt"),
				)
				.where(
					(bundle_child.docstatus == 1)
					& (bundle_child.type_of_transaction == "Inward")
					& (bundle_child.qty > 0)
					& (bundle_child.item_code == self.sle.item_code)
					& (bundle_child.warehouse == self.sle.warehouse)
					& (bundle_child.serial_no.isin(serial_nos))
				)
				.groupby(bundle_child.serial_no)
			)

			# Important to exclude the current voucher to calculate correct the stock value difference
			if self.sle.voucher_no:
				latest_posting = latest_posting.where(bundle_child.voucher_no != self.sle.voucher_no)

			if self.sle.posting_datetime:
				timestamp_condition = bundle_child.posting_datetime <= self.sle.posting_datetime

				latest_posting = latest_posting.where(timestamp_condition)

			latest_posting = latest_posting.as_("latest_posting")

			return latest_posting

		def get_latest_based_on_creation(latest_posting):
			# Get latest inward record based on creation for each serial no
			latest_creation = (
				frappe.qb.from_(bundle_child)
				.join(latest_posting)
				.on(
					(latest_posting.serial_no == bundle_child.serial_no)
					& (latest_posting.max_posting_dt == bundle_child.posting_datetime)
				)
				.select(
					bundle_child.serial_no,
					Max(bundle_child.creation).as_("max_creation"),
				)
				.where(
					(bundle_child.docstatus == 1)
					& (bundle_child.type_of_transaction == "Inward")
					& (bundle_child.qty > 0)
					& (bundle_child.item_code == self.sle.item_code)
					& (bundle_child.warehouse == self.sle.warehouse)
				)
				.groupby(bundle_child.serial_no)
			).as_("latest_creation")

			return latest_creation

		latest_posting = get_latest_based_on_posting_datetime()
		latest_creation = get_latest_based_on_creation(latest_posting)

		query = (
			frappe.qb.from_(bundle_child)
			.join(latest_creation)
			.on(
				(latest_creation.serial_no == bundle_child.serial_no)
				& (latest_creation.max_creation == bundle_child.creation)
			)
			.select(
				bundle_child.serial_no,
				bundle_child.incoming_rate,
			)
		)

		result = query.run(as_list=1)

		return frappe._dict(result) if result else frappe._dict({})

	def get_serial_nos(self):
		if self.sle.get("serial_nos"):
			return self.sle.serial_nos

		return get_serial_nos(self.sle.get("serial_and_batch_bundle"))

	def calculate_valuation_rate(self):
		if not hasattr(self, "wh_data"):
			return

		new_stock_qty = self.wh_data.qty_after_transaction + self.sle.actual_qty

		if new_stock_qty > 0:
			new_stock_value = (
				self.wh_data.qty_after_transaction * self.wh_data.valuation_rate
			) + self.stock_value_change
			if new_stock_value >= 0:
				# calculate new valuation rate only if stock value is positive
				# else it remains the same as that of previous entry
				self.wh_data.valuation_rate = new_stock_value / new_stock_qty

		if not self.wh_data.valuation_rate and self.sle.voucher_detail_no and not self.is_rejected_entry():
			allow_zero_rate = self.sle_self.check_if_allow_zero_valuation_rate(
				self.sle.voucher_type, self.sle.voucher_detail_no
			)
			if not allow_zero_rate:
				self.wh_data.valuation_rate = self.sle_self.get_fallback_rate(self.sle)

		self.wh_data.qty_after_transaction += self.sle.actual_qty
		self.wh_data.stock_value = flt(self.wh_data.qty_after_transaction) * flt(self.wh_data.valuation_rate)

	def is_rejected_entry(self):
		return is_rejected(self.sle.voucher_type, self.sle.voucher_detail_no, self.sle.warehouse)

	def get_incoming_rate(self):
		return abs(flt(self.stock_value_change) / flt(self.sle.actual_qty))

	def get_incoming_rate_of_serial_no(self, serial_no):
		return self.serial_no_incoming_rate.get(serial_no, 0.0)


def is_rejected(voucher_type, voucher_detail_no, warehouse):
	if voucher_type in ["Purchase Receipt", "Purchase Invoice"]:
		return warehouse == frappe.get_cached_value(
			voucher_type + " Item", voucher_detail_no, "rejected_warehouse"
		)

	return False


class BatchNoValuation:
	def __init__(self, **kwargs):
		for key, value in kwargs.items():
			setattr(self, key, value)

		self.total_qty = defaultdict(float)
		self.stock_queue = []
		self.batch_nos = self.get_batch_nos()
		self.prepare_batches()
		self.calculate_avg_rate()
		self.calculate_valuation_rate()

	def calculate_avg_rate(self):
		if flt(self.sle.actual_qty) > 0:
			self.stock_value_change = flt(self.sle.actual_qty) * flt(self.sle.incoming_rate)
		else:
			# Serialize concurrent valuations of this (item, warehouse) on postgres. MariaDB's
			# grouped FOR UPDATE + gap locks do this via the history reads below; postgres has no
			# gap locks, and row-locking the whole history writes a lock marker on every tuple --
			# a txn-scoped advisory lock (released at commit/rollback) serializes without either.
			if frappe.db.db_type == "postgres":
				frappe.db.transaction_advisory_lock(
					("batch-valuation", self.sle.item_code, self.sle.warehouse)
				)

			entries = self.get_batch_stock_before_date()
			self.stock_value_change = 0.0
			self.batch_avg_rate = defaultdict(float)
			self.available_qty = defaultdict(float)
			self.stock_value_differece = defaultdict(float)

			for ledger in entries:
				self.stock_value_differece[ledger.batch_no] += flt(ledger.incoming_rate)
				self.available_qty[ledger.batch_no] += flt(ledger.qty)

			self.calculate_avg_rate_for_non_batchwise_valuation()
			self.set_stock_value_difference()

	def get_batch_stock_before_date(self) -> list[dict]:
		"""Batch-wise valuation prices a batch off the running qty_after_transaction/stock_value
		carried on the most recent prior Stock Location Ledger row for that batch - those running
		balances are kept correct by repost_location_balance/resync_location_balance - instead of
		re-summing the batch's whole history on every valuation call."""
		if not self.batchwise_valuation_batches:
			return []

		child = frappe.qb.DocType("Stock Location Ledger")

		timestamp_condition = ""
		if self.sle.posting_datetime:
			timestamp_condition = child.posting_datetime < self.sle.posting_datetime

			if self.sle.creation:
				timestamp_condition |= (child.posting_datetime == self.sle.posting_datetime) & (
					child.creation < self.sle.creation
				)

		entries = []
		for batch_no in self.batchwise_valuation_batches:
			conditions = (
				(child.item_code == self.sle.item_code)
				& (child.warehouse == self.sle.warehouse)
				& (child.batch_no == batch_no)
				& (child.docstatus == 1)
				& (child.type_of_transaction.isin(["Inward", "Outward"]))
			)

			# Important to exclude the current voucher detail no / voucher no to calculate the correct stock value difference
			if self.sle.voucher_detail_no:
				conditions &= child.voucher_detail_no != self.sle.voucher_detail_no
			elif self.sle.voucher_no:
				conditions &= child.voucher_no != self.sle.voucher_no

			conditions &= child.voucher_type != "Pick List"
			if timestamp_condition:
				conditions &= timestamp_condition

			query = (
				frappe.qb.from_(child)
				.select(child.qty_after_transaction, child.stock_value)
				.where(conditions)
				.orderby(child.posting_datetime, order=Order.desc)
				.orderby(child.creation, order=Order.desc)
				.limit(1)
			)
			if frappe.db.db_type != "postgres":
				query = query.for_update()

			row = query.run(as_dict=True)
			entries.append(
				frappe._dict(
					{
						"batch_no": batch_no,
						"qty": flt(row[0].qty_after_transaction) if row else 0.0,
						"incoming_rate": flt(row[0].stock_value) if row else 0.0,
					}
				)
			)

		return entries

	def prepare_batches(self):
		from erpnext.stock.utils import get_valuation_method

		self.batches = self.batch_nos
		if isinstance(self.batch_nos, dict):
			self.batches = list(self.batch_nos.keys())

		self.batchwise_valuation_batches = []
		self.non_batchwise_valuation_batches = []

		if get_valuation_method(
			self.sle.item_code, self.sle.company
		) == "Moving Average" and frappe.get_single_value("Stock Settings", "do_not_use_batchwise_valuation"):
			self.non_batchwise_valuation_batches = self.batches
			return

		batches = frappe.get_all(
			"Batch", filters={"name": ("in", self.batches), "use_batchwise_valuation": 1}, fields=["name"]
		)

		for batch in batches:
			self.batchwise_valuation_batches.append(batch.name)

		self.non_batchwise_valuation_batches = list(set(self.batches) - set(self.batchwise_valuation_batches))

	def get_batch_nos(self) -> list:
		if self.sle.get("batch_nos"):
			return self.sle.batch_nos

		return get_batch_nos(self.sle.get("serial_and_batch_bundle"))

	def calculate_avg_rate_for_non_batchwise_valuation(self):
		if not self.non_batchwise_valuation_batches:
			return

		self.non_batchwise_balance_value = defaultdict(float)
		self.non_batchwise_balance_qty = defaultdict(float)

		self.set_balance_value_for_non_batchwise_valuation_batches()

		for batch_no, ledger in self.batch_nos.items():
			if batch_no not in self.non_batchwise_valuation_batches:
				continue

			if not self.non_batchwise_balance_qty:
				continue

			if not self.non_batchwise_balance_qty.get(batch_no):
				self.batch_avg_rate[batch_no] = 0.0
				self.stock_value_differece[batch_no] = 0.0
			else:
				self.batch_avg_rate[batch_no] = (
					self.non_batchwise_balance_value[batch_no] / self.non_batchwise_balance_qty[batch_no]
				)
				self.stock_value_differece[batch_no] = self.non_batchwise_balance_value[batch_no]

			stock_value_change = self.batch_avg_rate[batch_no] * ledger.qty
			self.stock_value_change += stock_value_change

			self.non_batchwise_balance_value[batch_no] -= stock_value_change
			self.non_batchwise_balance_qty[batch_no] -= ledger.qty

			if not ledger.get("name"):
				continue

			frappe.db.set_value(
				"Stock Location Ledger",
				ledger.name,
				{
					"stock_value_difference": stock_value_change,
					"incoming_rate": self.batch_avg_rate[batch_no],
				},
			)

	def set_balance_value_for_non_batchwise_valuation_batches(self):
		if hasattr(self, "prev_sle"):
			self.last_sle = self.prev_sle
		else:
			self.last_sle = self.get_last_sle_for_non_batch()

		if self.last_sle and self.last_sle.stock_queue:
			self.stock_queue = self.last_sle.stock_queue
			if isinstance(self.stock_queue, str):
				self.stock_queue = parse_json(self.stock_queue) or []

		self.set_balance_value_from_sl_entries()

	def set_balance_value_from_sl_entries(self) -> None:
		from erpnext.stock.utils import get_combine_datetime

		child = frappe.qb.DocType("Stock Location Ledger")
		batch = frappe.qb.DocType("Batch")

		posting_datetime = self.sle.posting_datetime
		if not posting_datetime and self.sle.posting_date:
			posting_datetime = get_combine_datetime(self.sle.posting_date, self.sle.posting_time)

		timestamp_condition = child.posting_datetime < posting_datetime

		if self.sle.creation:
			timestamp_condition |= (child.posting_datetime == posting_datetime) & (
				child.creation < self.sle.creation
			)

		conditions = (
			(child.item_code == self.sle.item_code)
			& (child.warehouse == self.sle.warehouse)
			& (child.batch_no.isnotnull())
			& (child.docstatus == 1)
			& (child.type_of_transaction.isin(["Inward", "Outward"]))
			& (child.batch_no.isin(self.non_batchwise_valuation_batches))
			& timestamp_condition
		)
		if self.sle.voucher_detail_no:
			conditions &= child.voucher_detail_no != self.sle.voucher_detail_no
		elif self.sle.voucher_no:
			conditions &= child.voucher_no != self.sle.voucher_no

		conditions &= child.voucher_type != "Pick List"

		# MariaDB carries a row lock on the grouped query below; on postgres the caller
		# (calculate_avg_rate) serializes via a txn-scoped advisory lock on (item, warehouse).
		query = (
			frappe.qb.from_(child)
			.inner_join(batch)
			.on(child.batch_no == batch.name)
			.select(
				child.batch_no,
				Sum(child.qty).as_("batch_qty"),
				Sum(child.stock_value_difference).as_("batch_value"),
			)
			.where(conditions)
			.groupby(child.batch_no)
		)

		# Moving Average items with no Use Batch wise Valuation but want to use batch wise valuation
		moving_avg_item_non_batch_value = False
		if valuation_method := self.get_valuation_method(self.sle.item_code):
			if valuation_method == "Moving Average" and not frappe.db.get_single_value(
				"Stock Settings", "do_not_use_batchwise_valuation"
			):
				query = query.where(batch.use_batchwise_valuation == 0)
				moving_avg_item_non_batch_value = True

		if frappe.db.db_type != "postgres":
			query = query.for_update()

		batch_data = query.run(as_dict=True)
		for d in batch_data:
			self.available_qty[d.batch_no] += flt(d.batch_qty)
			if moving_avg_item_non_batch_value:
				self.non_batchwise_balance_qty[d.batch_no] += flt(d.batch_qty)
				self.non_batchwise_balance_value[d.batch_no] += flt(d.batch_value)

		if moving_avg_item_non_batch_value:
			return

		if not self.last_sle:
			return

		for batch_no in self.available_qty:
			self.non_batchwise_balance_value[batch_no] = flt(self.last_sle.stock_value)
			self.non_batchwise_balance_qty[batch_no] = flt(self.last_sle.qty_after_transaction)

	def get_last_sle_for_non_batch(self):
		sle = frappe.qb.DocType("Stock Ledger Entry")

		timestamp_condition = sle.posting_datetime < self.sle.posting_datetime

		if self.sle.creation:
			timestamp_condition |= (sle.posting_datetime == self.sle.posting_datetime) & (
				sle.creation < self.sle.creation
			)

		query = (
			frappe.qb.from_(sle)
			.select(
				sle.stock_value,
				sle.qty_after_transaction,
				sle.stock_queue,
			)
			.where(
				(sle.item_code == self.sle.item_code)
				& (sle.warehouse == self.sle.warehouse)
				& (sle.is_cancelled == 0)
			)
			.where(timestamp_condition)
			.orderby(sle.posting_datetime, order=Order.desc)
			.orderby(sle.creation, order=Order.desc)
			.for_update()
			.limit(1)
		)

		if self.sle.name:
			query = query.where(sle.name != self.sle.name)

		data = query.run(as_dict=True)

		return data[0] if data else frappe._dict()

	def get_valuation_method(self, item_code):
		from erpnext.stock.utils import get_valuation_method

		return get_valuation_method(item_code, self.sle.company)

	def set_stock_value_difference(self):
		for batch_no, ledger in self.batch_nos.items():
			if batch_no in self.non_batchwise_valuation_batches:
				continue

			if not self.available_qty[batch_no]:
				continue

			self.batch_avg_rate[batch_no] = (
				self.stock_value_differece[batch_no] / self.available_qty[batch_no]
			)

			# New Stock Value Difference
			stock_value_change = self.batch_avg_rate[batch_no] * ledger.qty
			self.stock_value_change += stock_value_change

	def calculate_valuation_rate(self):
		if not hasattr(self, "wh_data"):
			return

		self.wh_data.stock_value = round_off_if_near_zero(self.wh_data.stock_value + self.stock_value_change)

		self.wh_data.qty_after_transaction += self.sle.actual_qty
		if self.wh_data.qty_after_transaction:
			self.wh_data.valuation_rate = self.wh_data.stock_value / self.wh_data.qty_after_transaction

	def get_incoming_rate(self):
		if not self.sle.actual_qty:
			self.sle.actual_qty = self.get_actual_qty()

		if not self.sle.actual_qty:
			return 0.0

		return abs(flt(self.stock_value_change) / flt(self.sle.actual_qty))

	def get_actual_qty(self):
		total_qty = 0.0
		for batch_no in self.available_qty:
			total_qty += self.available_qty[batch_no]

		return total_qty


def get_batch_nos(serial_and_batch_bundle):
	if not serial_and_batch_bundle:
		return frappe._dict({})

	entries = frappe.get_all(
		"Serial and Batch Entry",
		fields=["batch_no", {"SUM": "qty", "as": "qty"}],
		filters={"parent": serial_and_batch_bundle, "batch_no": ("is", "set")},
		order_by="idx",
		group_by="batch_no",
	)

	if not entries:
		return frappe._dict({})

	return {d.batch_no: d for d in entries}


def get_empty_batches_based_work_order(work_order, item_code):
	batches = get_batches_from_work_order(work_order, item_code)
	if not batches:
		return batches

	entries = get_batches_from_stock_entries(work_order, item_code)
	if not entries:
		return batches

	ids = [d.serial_and_batch_bundle for d in entries if d.serial_and_batch_bundle]
	if ids:
		set_batch_details_from_package(ids, batches)

	# Will be deprecated in v16
	for d in entries:
		if not d.batch_no:
			continue

		batches[d.batch_no] -= d.qty

	return batches


def get_batches_from_work_order(work_order, item_code):
	return frappe._dict(
		frappe.get_all(
			"Batch",
			fields=["name", "qty_to_produce"],
			filters={"reference_name": work_order, "item": item_code},
			as_list=1,
		)
	)


def get_batches_from_stock_entries(work_order, item_code):
	entries = frappe.get_all(
		"Stock Entry",
		filters={"work_order": work_order, "docstatus": 1, "purpose": "Manufacture"},
		fields=["name"],
	)

	return frappe.get_all(
		"Stock Entry Detail",
		fields=["batch_no", "qty", "serial_and_batch_bundle"],
		filters={
			"parent": ("in", [d.name for d in entries]),
			"is_finished_item": 1,
			"item_code": item_code,
		},
	)


def set_batch_details_from_package(ids, batches):
	entries = frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": ("in", ids), "is_outward": 0},
		fields=["batch_no", "qty"],
	)

	for d in entries:
		batches[d.batch_no] -= d.qty


class SerialBatchCreation:
	def __init__(self, args):
		self.set(args)
		self.set_item_details()
		self.set_other_details()

	def set(self, args):
		self.__dict__ = {}
		for key, value in args.items():
			setattr(self, key, value)
			self.__dict__[key] = value

	def get(self, key):
		return self.__dict__.get(key)

	def set_item_details(self):
		fields = [
			"has_batch_no",
			"has_serial_no",
			"item_name",
			"item_group",
			"serial_no_series",
			"create_new_batch",
			"batch_number_series",
			"description",
		]

		item_details = frappe.get_cached_value("Item", self.item_code, fields, as_dict=1)
		for key, value in item_details.items():
			setattr(self, key, value)

		self.__dict__.update(item_details)

	def set_other_details(self):
		from erpnext.stock.utils import get_combine_datetime

		if not self.get("posting_datetime"):
			if self.get("posting_date") and self.get("posting_time"):
				self.posting_datetime = get_combine_datetime(self.posting_date, self.posting_time)

		if not self.get("posting_datetime"):
			self.posting_datetime = now()
			self.__dict__["posting_datetime"] = self.posting_datetime

		if not self.get("actual_qty"):
			qty = self.get("qty") or self.get("total_qty")

			self.actual_qty = qty
			self.__dict__["actual_qty"] = self.actual_qty

		if not hasattr(self, "use_serial_batch_fields"):
			self.use_serial_batch_fields = 0

	def duplicate_package(self):
		if not self.serial_and_batch_bundle:
			return

		id = self.serial_and_batch_bundle
		package = frappe.get_doc("Serial and Batch Bundle", id)
		new_package = frappe.copy_doc(package, ignore_no_copy=False)

		if self.get("returned_serial_nos"):
			self.remove_returned_serial_nos(new_package)

		new_package.docstatus = 0
		new_package.warehouse = self.warehouse
		new_package.voucher_no = ""
		new_package.posting_datetime = self.posting_datetime if hasattr(self, "posting_datetime") else now()
		new_package.type_of_transaction = self.type_of_transaction
		new_package.returned_against = self.get("returned_against")

		if self.get("do_not_save"):
			return new_package

		new_package.save()

		self.serial_and_batch_bundle = new_package.name

	def remove_returned_serial_nos(self, package):
		remove_list = []
		for d in package.entries:
			if d.serial_no in self.returned_serial_nos:
				remove_list.append(d)

		for d in remove_list:
			package.remove(d)

	def make_serial_and_batch_bundle(
		self, serial_nos=None, batch_nos=None
	):  # passing None instead of [] due to ruff linter error B006
		serial_nos = serial_nos or []
		batch_nos = batch_nos or []

		doc = frappe.new_doc("Serial and Batch Bundle")
		valid_columns = doc.meta.get_valid_columns()
		for key, value in self.__dict__.items():
			if key in valid_columns:
				doc.set(key, value)

		if serial_nos:
			self.serial_nos = serial_nos
		if batch_nos:
			self.batches = batch_nos

		if self.type_of_transaction == "Outward":
			self.set_auto_serial_batch_entries_for_outward()
		elif self.type_of_transaction == "Inward":
			self.set_auto_serial_batch_entries_for_inward()
			self.add_serial_nos_for_batch_item()

		if hasattr(self, "via_landed_cost_voucher") and self.via_landed_cost_voucher:
			doc.flags.via_landed_cost_voucher = self.via_landed_cost_voucher

		self.set_serial_batch_entries(doc)
		if not doc.get("entries"):
			return frappe._dict({})

		if doc.voucher_no and frappe.get_cached_value(doc.voucher_type, doc.voucher_no, "docstatus") == 2:
			doc.voucher_no = ""

		doc.flags.ignore_validate_serial_batch = False
		if self.get("make_bundle_from_sle") and self.type_of_transaction == "Inward":
			doc.flags.ignore_validate_serial_batch = True

		if not hasattr(self, "do_not_submit") or not self.do_not_submit:
			doc.flags.ignore_voucher_validation = True
			if self.get("sle"):
				doc.flags.ignore_validate = True
				doc.save()
				self.sle.db_set("serial_and_batch_bundle", doc.name, update_modified=False)

			if doc.flags.ignore_validate:
				doc.flags.ignore_validate = False

			doc.submit()
		else:
			if self.get("ignore_sabb_validation"):
				doc.flags.ignore_validate = True

			doc.save()

		self.validate_qty(doc)

		return doc

	def make_location_ledger_entries(self, serial_nos=None, batch_nos=None):
		"""SLL-native sibling of make_serial_and_batch_bundle: builds the same in-memory Serial
		and Batch Bundle document - reusing 100% of its existing validation (duplicate serial,
		delivered-in-repack, warehouse-mismatch, insufficient-stock checks) - but never inserts,
		saves, or submits it. Entries are extracted after validation and persisted directly as
		Stock Location Ledger rows instead."""
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			upsert_draft_ledger_entries,
		)

		doc = self.build_ledger_bundle_doc(serial_nos=serial_nos, batch_nos=batch_nos)
		if not doc.get("entries"):
			return []

		doc.flags.ignore_validate_serial_batch = False
		if self.get("make_bundle_from_sle") and self.type_of_transaction == "Inward":
			doc.flags.ignore_validate_serial_batch = True

		doc.run_method("validate")

		entries = [
			{
				"serial_no": row.serial_no,
				"batch_no": row.batch_no,
				"qty": row.qty,
				"incoming_rate": row.incoming_rate,
				"stock_value_difference": row.stock_value_difference,
				"stock_queue": row.stock_queue,
			}
			for row in doc.entries
		]
		upsert_draft_ledger_entries(
			entries,
			voucher_type=self.voucher_type,
			voucher_no=self.voucher_no,
			voucher_detail_no=self.voucher_detail_no,
			warehouse=self.warehouse,
			item_code=self.item_code,
			company=self.get("company"),
			posting_datetime=self.get("posting_datetime"),
			is_outward=self.get("ledger_is_outward"),
		)
		return entries

	def build_ledger_bundle_doc(self, serial_nos=None, batch_nos=None):
		"""Same in-memory doc construction as make_serial_and_batch_bundle, up to (not
		including) save/submit - shared by the draft-creation and promotion-time revalidation
		paths so both see identical entry-resolution/valuation logic."""
		serial_nos = serial_nos or []
		batch_nos = batch_nos or []

		doc = frappe.new_doc("Serial and Batch Bundle")
		valid_columns = doc.meta.get_valid_columns()
		for key, value in self.__dict__.items():
			if key in valid_columns:
				doc.set(key, value)

		if serial_nos:
			self.serial_nos = serial_nos
		if batch_nos:
			self.batches = batch_nos

		if self.type_of_transaction == "Outward":
			self.set_auto_serial_batch_entries_for_outward()
		elif self.type_of_transaction == "Inward":
			self.set_auto_serial_batch_entries_for_inward()
			self.add_serial_nos_for_batch_item()

		self.set_serial_batch_entries(doc)
		return doc

	def add_serial_nos_for_batch_item(self):
		if not (self.has_serial_no and self.has_batch_no):
			return

		if not self.get("serial_nos") and self.get("batches"):
			batches = list(self.get("batches").keys())
			if len(batches) == 1:
				self.batch_no = batches[0]
				self.serial_nos = self.get_auto_created_serial_nos()

	def update_serial_and_batch_entries(
		self, serial_nos=None, batch_nos=None
	):  # passing None instead of [] due to ruff linter error B006
		serial_nos = serial_nos or []
		batch_nos = batch_nos or []

		doc = frappe.get_doc("Serial and Batch Bundle", self.serial_and_batch_bundle)
		doc.type_of_transaction = self.type_of_transaction
		doc.set("entries", [])

		if serial_nos:
			self.serial_nos = serial_nos
		if batch_nos:
			self.batch_nos = batch_nos

		self.set_auto_serial_batch_entries_for_outward()
		self.set_serial_batch_entries(doc)
		if not doc.get("entries"):
			return frappe._dict({})

		doc.save()
		return doc

	def validate_qty(self, doc):
		if doc.type_of_transaction == "Outward" and self.actual_qty and doc.total_qty:
			precision = doc.precision("total_qty")

			total_qty = flt(abs(doc.total_qty), precision)
			required_qty = flt(abs(self.actual_qty), precision)

			if required_qty - total_qty > 0:
				msg = _(
					"For the item {0}, the Available qty {1} is less than the Required Qty {2} in the warehouse {3}. Please add sufficient qty in the warehouse."
				).format(bold(doc.item_code), bold(total_qty), bold(required_qty), bold(doc.warehouse))
				frappe.throw(msg, title=_("Insufficient Stock"))

	def set_auto_serial_batch_entries_for_outward(self):
		from erpnext.stock.doctype.batch.batch import get_available_batches
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos_for_outward

		kwargs = frappe._dict(
			{
				"item_code": self.item_code,
				"warehouse": self.warehouse,
				"qty": abs(self.actual_qty) if self.actual_qty else 0,
				"based_on": frappe.get_single_value("Stock Settings", "pick_serial_and_batch_based_on"),
			}
		)

		if self.get("ignore_serial_nos"):
			kwargs["ignore_serial_nos"] = self.ignore_serial_nos

		if (
			self.has_serial_no
			and self.has_batch_no
			and not self.get("serial_nos")
			and self.get("batches")
			and len(self.get("batches")) == 1
		):
			# If only one batch is available and no serial no is available
			kwargs["batches"] = next(iter(self.get("batches").keys()))
			self.serial_nos = get_serial_nos_for_outward(kwargs)
		elif self.has_serial_no and not self.get("serial_nos"):
			self.serial_nos = get_serial_nos_for_outward(kwargs)
		elif not self.has_serial_no and self.has_batch_no and not self.get("batches"):
			if self.get("posting_datetime"):
				kwargs["posting_datetime"] = self.get("posting_datetime")

			self.batches = get_available_batches(kwargs)

	def set_auto_serial_batch_entries_for_inward(self):
		if (self.get("batches") and self.has_batch_no) or (self.get("serial_nos") and self.has_serial_no):
			if self.use_serial_batch_fields and self.get("serial_nos"):
				self.make_serial_no_if_not_exists()

			return

		self.batch_no = None
		if self.has_batch_no:
			self.batch_no = self.create_batch()

		if self.has_serial_no:
			self.serial_nos = self.get_auto_created_serial_nos()
		else:
			self.batches = frappe._dict({self.batch_no: abs(self.actual_qty)})

	def make_serial_no_if_not_exists(self):
		non_exists_serial_nos = []
		for row in self.serial_nos:
			if not frappe.db.exists("Serial No", row):
				non_exists_serial_nos.append(row)

		if non_exists_serial_nos:
			self.make_serial_nos(non_exists_serial_nos)

	def make_serial_nos(self, serial_nos):
		serial_nos_details = []
		batch_no = None
		if self.batches:
			batch_no = next(iter(self.batches.keys()))

		for serial_no in serial_nos:
			serial_nos_details.append(
				(
					serial_no,
					serial_no,
					now(),
					now(),
					frappe.session.user,
					frappe.session.user,
					self.warehouse,
					self.company,
					self.item_code,
					self.item_name,
					self.description,
					"Active",
					batch_no,
				)
			)

		if serial_nos_details:
			fields = [
				"name",
				"serial_no",
				"creation",
				"modified",
				"owner",
				"modified_by",
				"warehouse",
				"company",
				"item_code",
				"item_name",
				"description",
				"status",
				"batch_no",
			]

			frappe.db.bulk_insert("Serial No", fields=fields, values=set(serial_nos_details))

	def set_serial_batch_entries(self, doc):
		incoming_rate = self.get("incoming_rate")

		standard_rate = self.get_standard_cost_rate()
		if standard_rate is not None:
			# Standard Cost values every serial/batch at the same rate, so the bundle entries
			# must carry the standard rate (not the document/billed rate) to stay consistent
			# with the standard-valued Stock Ledger Entry.
			incoming_rate = standard_rate
			self.serial_nos_valuation = None
			self.batches_valuation = None

		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		if self.get("serial_nos"):
			serial_no_wise_batch = frappe._dict({})
			if self.has_batch_no:
				serial_no_wise_batch = get_serial_nos_batch(self.serial_nos)

			qty = -1 if self.type_of_transaction == "Outward" else 1
			for serial_no in self.serial_nos:
				if self.get("serial_nos_valuation"):
					incoming_rate = self.get("serial_nos_valuation").get(serial_no)

				doc.append(
					"entries",
					{
						"serial_no": serial_no,
						"qty": qty,
						"batch_no": serial_no_wise_batch.get(serial_no) or self.get("batch_no"),
						"incoming_rate": incoming_rate,
					},
				)

		elif self.get("batches"):
			for batch_no, batch_qty in self.batches.items():
				if self.get("batches_valuation"):
					incoming_rate = self.get("batches_valuation").get(batch_no)

				doc.append(
					"entries",
					{
						"batch_no": batch_no,
						"qty": flt(batch_qty, precision)
						* (-1 if self.type_of_transaction == "Outward" else 1),
						"incoming_rate": incoming_rate,
					},
				)

	def get_standard_cost_rate(self):
		"""Return the standard valuation rate for the item if its valuation method is
		Standard Cost, else None — used to value bundle entries at standard."""
		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import get_item_standard_rate
		from erpnext.stock.utils import get_valuation_method

		company = self.get("company")
		if not company and self.get("warehouse"):
			company = frappe.get_cached_value("Warehouse", self.warehouse, "company")

		if not company or get_valuation_method(self.item_code, company) != "Standard Cost":
			return None

		posting_date = self.get("posting_date")
		if not posting_date and self.get("posting_datetime"):
			posting_date = getdate(self.posting_datetime)

		return get_item_standard_rate(self.item_code, company, posting_date)

	def create_batch(self):
		from erpnext.stock.doctype.batch.batch import make_batch
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import get_voucher_entries

		if self.get("is_rejected"):
			# The non-rejected leg of the same voucher_detail_no (a different warehouse) already
			# picked/created a batch - reuse it instead of minting a second batch for one receipt.
			for entry in get_voucher_entries(
				self.voucher_type, self.voucher_no, self.voucher_detail_no, fields=["batch_no", "warehouse"]
			):
				if entry.batch_no and entry.warehouse != self.warehouse:
					return entry.batch_no

		return make_batch(
			frappe._dict(
				{
					"item": self.get("item_code"),
					"reference_doctype": self.get("voucher_type"),
					"reference_name": self.get("voucher_no"),
				}
			)
		)

	def get_auto_created_serial_nos(self):
		sr_nos = []
		serial_nos_details = []

		if not self.serial_no_series:
			msg = f"Please set Serial No Series in the item {self.item_code} or create Serial and Batch Bundle manually."
			frappe.throw(_(msg))

		voucher_no = ""
		if self.get("voucher_no"):
			voucher_no = self.get("voucher_no")

		voucher_type = ""
		if self.get("voucher_type"):
			voucher_type = self.get("voucher_type")

		obj = NamingSeries(self.serial_no_series)
		current_value = obj.get_current_value()

		def get_series(partial_series, digits):
			return f"{current_value:0{digits}d}"

		posting_date = frappe.db.get_value(
			voucher_type,
			voucher_no,
			"posting_date",
		)

		for _i in range(abs(cint(self.actual_qty))):
			current_value += 1
			serial_no = parse_naming_series(self.serial_no_series, number_generator=get_series)

			sr_nos.append(serial_no)
			serial_nos_details.append(
				(
					serial_no,
					serial_no,
					now(),
					now(),
					frappe.session.user,
					frappe.session.user,
					self.warehouse,
					self.company,
					self.item_code,
					self.item_name,
					self.description,
					"Active",
					voucher_type,
					voucher_no,
					posting_date,
					self.batch_no,
				)
			)

		if serial_nos_details:
			fields = [
				"name",
				"serial_no",
				"creation",
				"modified",
				"owner",
				"modified_by",
				"warehouse",
				"company",
				"item_code",
				"item_name",
				"description",
				"status",
				"reference_doctype",
				"reference_name",
				"posting_date",
				"batch_no",
			]

			try:
				frappe.db.bulk_insert("Serial No", fields=fields, values=set(serial_nos_details))
			except Exception as e:
				if e and len(e.args) > 1 and "Duplicate" in e.args[1]:
					frappe.throw(
						_(
							"A naming series conflict occurred while creating serial numbers. Please change the naming series for the item {0}."
						).format(bold(self.item_code)),
						title=_("Duplicate Serial Number Error"),
					)
				else:
					raise e

		obj.update_counter(current_value)

		return sr_nos


def get_serial_or_batch_items(items):
	serial_or_batch_items = frappe.get_all(
		"Item",
		filters={"name": ("in", [d.item_code for d in items])},
		or_filters={"has_serial_no": 1, "has_batch_no": 1},
	)

	if not serial_or_batch_items:
		return
	else:
		serial_or_batch_items = [d.name for d in serial_or_batch_items]

	return serial_or_batch_items


def get_serial_nos_batch(serial_nos):
	return frappe._dict(
		frappe.get_all(
			"Serial No",
			fields=["name", "batch_no"],
			filters={"name": ("in", serial_nos)},
			as_list=1,
		)
	)


def update_batch_qty(voucher_type, voucher_no, docstatus):
	# Negative-stock enforcement lives on Stock Location Ledger submit/cancel
	# (validate_no_negative_balance) - this only keeps the Batch.batch_qty display/report
	# cache in sync, it does not re-validate.
	batches = get_batchwise_qty(voucher_type, voucher_no)
	if not batches:
		return

	precision = frappe.get_precision("Batch", "batch_qty")
	for batch, qty in sorted(batches.items()):
		current_qty = get_batch_current_qty(batch)
		current_qty += flt(qty, precision) * (-1 if docstatus == 2 else 1)

		frappe.db.set_value("Batch", batch, "batch_qty", current_qty)


def get_batch_current_qty(batch):
	doctype = frappe.qb.DocType("Batch")
	query = frappe.qb.from_(doctype).select(doctype.batch_qty).where(doctype.name == batch).for_update()
	batch_qty = query.run()

	return flt(batch_qty[0][0]) if batch_qty else 0.0


def get_batchwise_qty(voucher_type, voucher_no):
	# docstatus > 0 (not is_cancelled == 0): a cancellation must reverse the exact qty a
	# submitted row carried, so already-cancelled rows still need to be counted here.
	table = frappe.qb.DocType("Stock Location Ledger")
	rows = (
		frappe.qb.from_(table)
		.select(table.batch_no, Sum(table.qty).as_("qty"))
		.where(
			(table.voucher_type == voucher_type)
			& (table.voucher_no == voucher_no)
			& (table.docstatus > 0)
			& (table.batch_no.isnotnull())
		)
		.groupby(table.batch_no)
	).run(as_dict=True)

	if not rows:
		return

	return frappe._dict({row.batch_no: row.qty for row in rows})


def get_serial_batch_list_from_item(item):
	serial_list, batch_list = [], []
	if item.serial_and_batch_bundle:
		table = frappe.qb.DocType("Serial and Batch Entry")
		query = (
			frappe.qb.from_(table)
			.select(table.serial_no, table.batch_no)
			.where(table.parent == item.serial_and_batch_bundle)
		)
		result = query.run(as_dict=True)

		for row in result:
			if row.serial_no and row.serial_no not in serial_list:
				serial_list.append(row.serial_no)
			if row.batch_no and row.batch_no not in batch_list:
				batch_list.append(row.batch_no)
	else:
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		serial_list = get_serial_nos(item.serial_no) if item.serial_no else []
		batch_list = [item.batch_no] if item.batch_no else []

	return serial_list, batch_list


def combine_datetime(date, time=None):
	from erpnext.stock.utils import get_combine_datetime

	return get_combine_datetime(date, time)


def allow_negative_stock_for_batch(batch_no):
	"""Return whether negative stock is allowed for the given batch.

	The batch-level setting takes priority: if `allow_negative_stock_for_batch`
	is enabled on the Batch, negative stock is allowed regardless of Stock Settings.
	Otherwise, fall back to the `allow_negative_stock_for_batch` Stock Setting.
	"""
	if batch_no and frappe.db.get_value("Batch", batch_no, "allow_negative_stock_for_batch"):
		return True

	return bool(frappe.db.get_single_value("Stock Settings", "allow_negative_stock_for_batch"))


def get_type_of_transaction(parent_doc, child_row):
	type_of_transaction = child_row.get("type_of_transaction")
	if parent_doc.get("doctype") == "Stock Entry":
		type_of_transaction = "Outward" if child_row.s_warehouse else "Inward"

	if not type_of_transaction:
		type_of_transaction = "Outward"
		if parent_doc.get("doctype") in ["Purchase Receipt", "Purchase Invoice"]:
			type_of_transaction = "Inward"

	if parent_doc.get("doctype") == "Subcontracting Receipt":
		type_of_transaction = "Outward"
		if child_row.get("doctype") == "Subcontracting Receipt Item":
			type_of_transaction = "Inward"
	elif parent_doc.get("doctype") == "Stock Reconciliation":
		type_of_transaction = "Inward"

	if parent_doc.get("is_return") and parent_doc.get("doctype") != "Stock Entry":
		type_of_transaction = "Inward"
		if (
			parent_doc.get("doctype") in ["Purchase Receipt", "Purchase Invoice"]
			or child_row.get("doctype") == "Subcontracting Receipt Item"
		):
			type_of_transaction = "Outward"

	return type_of_transaction


def get_serial_no_reservation(item_code: str, serial_no: str, warehouse: str) -> frappe._dict | None:
	"""Returns the Stock Reservation Entry that has reserved the given serial number, if any."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Stock Reservation Serial Batch")
	result = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(sre.name, sre.voucher_type, sre.voucher_no)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code == item_code)
			& (sre.warehouse == warehouse)
			& (sre.status.notin(["Delivered", "Cancelled", "Closed"]))
			& (sre.reservation_based_on == "Serial and Batch")
			& (sb_entry.serial_no == serial_no)
			& (sb_entry.qty != sb_entry.delivered_qty)
		)
		.limit(1)
		.run(as_dict=True)
	)

	return result[0] if result else None
