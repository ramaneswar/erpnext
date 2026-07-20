# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class StockLocationLedger(Document):
	pass


def submit_stock_location_ledgers(voucher_type, voucher_no):
	_set_docstatus(voucher_type, voucher_no, from_docstatus=0, to_docstatus=1)


def cancel_stock_location_ledgers(voucher_type, voucher_no):
	_set_docstatus(voucher_type, voucher_no, from_docstatus=1, to_docstatus=2, is_cancelled=1)


def _set_docstatus(voucher_type, voucher_no, from_docstatus, to_docstatus, is_cancelled=0):
	table = frappe.qb.DocType("Stock Location Ledger")
	query = (
		frappe.qb.update(table)
		.set(table.docstatus, to_docstatus)
		.set(table.modified, frappe.utils.now())
		.set(table.modified_by, frappe.session.user)
		.where(
			(table.voucher_type == voucher_type)
			& (table.voucher_no == voucher_no)
			& (table.docstatus == from_docstatus)
		)
	)

	if is_cancelled:
		query = query.set(table.is_cancelled, 1)

	query.run()
