# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


from typing import TYPE_CHECKING, overload

import frappe
from frappe.utils import cint, flt, today

import erpnext
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import upsert_draft_ledger_entries
from erpnext.stock.utils import get_combine_datetime

if TYPE_CHECKING:
	from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry


@overload
def make_stock_entry(
	*,
	item_code: str,
	qty: float,
	company: str | None = None,
	from_warehouse: str | None = None,
	to_warehouse: str | None = None,
	rate: float | None = None,
	serial_no: str | None = None,
	batch_no: str | None = None,
	posting_date: str | None = None,
	posting_time: str | None = None,
	purpose: str | None = None,
	do_not_save: bool = False,
	do_not_submit: bool = False,
	inspection_required: bool = False,
) -> "StockEntry":
	...


@frappe.whitelist()
def make_stock_entry(**args):
	"""Helper function to make a Stock Entry

	:item_code: Item to be moved
	:qty: Qty to be moved
	:company: Company Name (optional)
	:from_warehouse: Optional
	:to_warehouse: Optional
	:rate: Optional
	:serial_no: Optional
	:batch_no: Optional
	:posting_date: Optional
	:posting_time: Optional
	:purpose: Optional
	:do_not_save: Optional flag
	:do_not_submit: Optional flag
	"""

	def process_serial_numbers(serial_nos_list):
		serial_nos_list = [
			"\n".join(serial_num["serial_no"] for serial_num in serial_nos_list if serial_num.serial_no)
		]

		uniques = list(set(serial_nos_list[0].split("\n")))

		return "\n".join(uniques)

	s = frappe.new_doc("Stock Entry")
	args = frappe._dict(args)

	if args.posting_date or args.posting_time:
		s.set_posting_time = 1

	if args.posting_date:
		s.posting_date = args.posting_date
	if args.posting_time:
		s.posting_time = args.posting_time
	if args.inspection_required:
		s.inspection_required = args.inspection_required

	if not args.posting_date:
		s.posting_date = today()

	# map names
	if args.from_warehouse:
		args.source = args.from_warehouse
	if args.to_warehouse:
		args.target = args.to_warehouse
	if args.item_code:
		args.item = args.item_code
	if args.apply_putaway_rule:
		s.apply_putaway_rule = args.apply_putaway_rule

	if isinstance(args.qty, str):
		if "." in args.qty:
			args.qty = flt(args.qty)
		else:
			args.qty = cint(args.qty)

	# purpose
	if not args.purpose:
		if args.source and args.target:
			s.purpose = "Material Transfer"
		elif args.source:
			s.purpose = "Material Issue"
		else:
			s.purpose = "Material Receipt"
	else:
		s.purpose = args.purpose

	# company
	if not args.company:
		if args.source:
			args.company = frappe.db.get_value("Warehouse", args.source, "company")
		elif args.target:
			args.company = frappe.db.get_value("Warehouse", args.target, "company")

	# set vales from test
	if frappe.in_test:
		if not args.company:
			args.company = "_Test Company"
		if not args.item:
			args.item = "_Test Item"

	s.company = args.company or erpnext.get_default_company()
	s.add_to_transit = args.add_to_transit or 0
	s.purchase_receipt_no = args.purchase_receipt_no
	s.delivery_note_no = args.delivery_note_no
	s.sales_invoice_no = args.sales_invoice_no
	s.is_opening = args.is_opening or "No"
	if not args.cost_center:
		args.cost_center = frappe.get_value("Company", s.company, "cost_center")

	if not args.expense_account and s.is_opening == "No":
		args.expense_account = frappe.get_value("Company", s.company, "stock_adjustment_account")

	# We can find out the serial number using the batch source document
	serial_number = args.serial_no

	# Composition can't be persisted as Stock Location Ledger rows yet - no real voucher_no
	# to key them by until the Stock Entry itself is inserted below.
	pending_serial_batch = None
	if not args.use_serial_batch_fields and (args.serial_no or args.batch_no or args.batches):
		batches = frappe._dict({})
		if args.batch_no:
			batches = frappe._dict({args.batch_no: args.qty})
		elif args.batches:
			batches = args.batches

		pending_serial_batch = {
			"serial_nos": get_serial_nos(args.serial_no) if args.serial_no else [],
			"batches": batches,
		}
		args["serial_no"] = ""
		args["batch_no"] = ""

	else:
		args.serial_no = serial_number

	s.append(
		"items",
		{
			"item_code": args.item,
			"s_warehouse": args.source,
			"t_warehouse": args.target,
			"qty": args.qty,
			"basic_rate": args.rate or args.basic_rate,
			"conversion_factor": args.conversion_factor or 1.0,
			"transfer_qty": flt(args.qty) * (flt(args.conversion_factor) or 1.0),
			"serial_no": args.serial_no,
			"batch_no": args.batch_no,
			"cost_center": args.cost_center,
			"expense_account": args.expense_account,
			"use_serial_batch_fields": args.use_serial_batch_fields,
			"sample_quantity": frappe.get_value("Item", args.item, "sample_quantity") or 0,
		},
	)

	s.set_stock_entry_type()

	if not args.do_not_save:
		s.insert()

		if pending_serial_batch:
			row = s.items[-1]
			is_outward = -1 if args.source else 1
			entries = [{"serial_no": sn, "qty": is_outward} for sn in pending_serial_batch["serial_nos"]] or [
				{"batch_no": batch_no, "qty": flt(qty) * is_outward}
				for batch_no, qty in pending_serial_batch["batches"].items()
			]
			if entries:
				upsert_draft_ledger_entries(
					entries,
					voucher_type="Stock Entry",
					voucher_no=s.name,
					voucher_detail_no=row.name,
					warehouse=args.source or args.target,
					item_code=args.item,
					company=s.company,
					posting_datetime=get_combine_datetime(s.posting_date, s.posting_time)
					if s.posting_date and s.posting_time
					else None,
				)

		if not args.do_not_submit:
			s.submit()

		s.load_from_db()

	return s
