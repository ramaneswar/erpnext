# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

"""Shared test-only helpers for constructing serial/batch composition in fixtures, used across
many doctypes' test suites. Historically lived in the Serial and Batch Bundle doctype's own test
file and created real bundle documents; kept alive here (independent of any doctype) now that
nothing in the app creates one - see stock-location-ledger-redesign."""

import frappe
from frappe.utils import flt, nowtime

from erpnext.stock.serial_batch_bundle import SerialBatchCreation, combine_datetime


def get_batch_from_bundle(bundle):
	return None


def get_serial_nos_from_bundle(bundle):
	return []


def make_serial_batch_bundle(kwargs):
	"""Test-only helper. Historically created a real, saved (and usually submitted) Serial and
	Batch Bundle document via SerialBatchCreation.make_serial_and_batch_bundle() - now that
	nothing creates real bundle documents, do_not_save=True callers still get the raw
	SerialBatchCreation object back (unchanged), while the default path runs the same
	resolve+validate chain (so duplicate/future-entry/etc validation errors still raise the
	same way) and returns a lightweight stand-in with no bundle name - a document is never
	inserted, so there's nothing to link to."""
	if isinstance(kwargs, dict):
		kwargs = frappe._dict(kwargs)

	type_of_transaction = "Inward" if kwargs.qty > 0 else "Outward"
	if kwargs.get("type_of_transaction"):
		type_of_transaction = kwargs.get("type_of_transaction")

	posting_datetime = None
	if kwargs.get("posting_date"):
		posting_datetime = combine_datetime(kwargs.posting_date, kwargs.posting_time or nowtime())

	sb = SerialBatchCreation(
		{
			"item_code": kwargs.item_code,
			"warehouse": kwargs.warehouse,
			"voucher_type": kwargs.voucher_type,
			"voucher_no": kwargs.voucher_no,
			"voucher_detail_no": kwargs.get("voucher_detail_no"),
			"posting_datetime": posting_datetime,
			"qty": kwargs.qty,
			"avg_rate": kwargs.rate,
			"batches": kwargs.batches,
			"serial_nos": kwargs.serial_nos,
			"type_of_transaction": type_of_transaction,
			"company": kwargs.company or "_Test Company",
		}
	)

	if kwargs.get("do_not_save"):
		return sb

	entries = sb.resolve_entries()
	sb.validate_entries(entries)

	return frappe._dict(
		{
			"name": None,
			"entries": entries,
			"item_code": kwargs.item_code,
			"warehouse": kwargs.warehouse,
			"company": kwargs.company or "_Test Company",
			"type_of_transaction": type_of_transaction,
			"total_qty": sum(abs(flt(e.qty)) for e in entries),
		}
	)
