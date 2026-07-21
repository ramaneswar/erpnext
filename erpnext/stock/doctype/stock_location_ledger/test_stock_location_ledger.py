# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
	cancel_stock_location_ledgers,
	repost_location_balance,
	submit_stock_location_ledgers,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestStockLocationLedger(ERPNextTestSuite):
	def make_draft_ledger(self, voucher_no, qty=1, batch_no=None, posting_datetime=None, submit=False):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Location Ledger",
				"item_code": self.item,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
				"qty": qty,
				"batch_no": batch_no,
				"is_outward": 1 if qty < 0 else 0,
				"voucher_type": "Stock Entry",
				"voucher_no": voucher_no,
				"voucher_detail_no": frappe.generate_hash(length=10),
				"posting_datetime": posting_datetime or frappe.utils.now(),
			}
		)
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		if submit:
			frappe.db.set_value("Stock Location Ledger", doc.name, "docstatus", 1)
		return doc

	def setUp(self):
		self.item = make_item(properties={"is_stock_item": 1}).name

	def test_qb_submit_and_cancel_transitions(self):
		voucher_no = frappe.generate_hash(length=10)
		rows = [self.make_draft_ledger(voucher_no) for _ in range(3)]

		for row in rows:
			self.assertEqual(frappe.db.get_value("Stock Location Ledger", row.name, "docstatus"), 0)

		submit_stock_location_ledgers("Stock Entry", voucher_no)
		for row in rows:
			self.assertEqual(frappe.db.get_value("Stock Location Ledger", row.name, "docstatus"), 1)

		cancel_stock_location_ledgers("Stock Entry", voucher_no)
		for row in rows:
			values = frappe.db.get_value(
				"Stock Location Ledger", row.name, ["docstatus", "is_cancelled"], as_dict=True
			)
			self.assertEqual(values.docstatus, 2)
			self.assertEqual(values.is_cancelled, 1)

	def test_transition_scoped_to_voucher(self):
		voucher_a = frappe.generate_hash(length=10)
		voucher_b = frappe.generate_hash(length=10)
		row_a = self.make_draft_ledger(voucher_a)
		row_b = self.make_draft_ledger(voucher_b)

		submit_stock_location_ledgers("Stock Entry", voucher_a)

		self.assertEqual(frappe.db.get_value("Stock Location Ledger", row_a.name, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Stock Location Ledger", row_b.name, "docstatus"), 0)

	def qty_after(self, name):
		return frappe.db.get_value("Stock Location Ledger", name, "qty_after_transaction")

	def test_running_balance_maintained_in_posting_order(self):
		batch = frappe.generate_hash(length=10)
		r1 = self.make_draft_ledger(frappe.generate_hash(length=10), qty=10, batch_no=batch, submit=True)
		r2 = self.make_draft_ledger(frappe.generate_hash(length=10), qty=-4, batch_no=batch, submit=True)
		r3 = self.make_draft_ledger(frappe.generate_hash(length=10), qty=6, batch_no=batch, submit=True)

		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)

		self.assertEqual(self.qty_after(r1.name), 10)
		self.assertEqual(self.qty_after(r2.name), 6)
		self.assertEqual(self.qty_after(r3.name), 12)

	def test_draft_rows_excluded_from_balance_until_submitted(self):
		batch = frappe.generate_hash(length=10)
		submitted = self.make_draft_ledger(
			frappe.generate_hash(length=10), qty=10, batch_no=batch, submit=True
		)
		draft = self.make_draft_ledger(frappe.generate_hash(length=10), qty=-4, batch_no=batch)

		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)

		self.assertEqual(self.qty_after(submitted.name), 10)
		self.assertEqual(self.qty_after(draft.name), 0)

		frappe.db.set_value("Stock Location Ledger", draft.name, "docstatus", 1)
		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)
		self.assertEqual(self.qty_after(draft.name), 6)

	def test_draft_ledgers_reconciled_with_valuation_on_posting(self):
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			make_stock_location_ledgers_from_sle,
		)

		batch = frappe.generate_hash(length=10)
		voucher_no = frappe.generate_hash(length=10)
		detail_no = frappe.generate_hash(length=10)

		draft = self.make_draft_ledger(voucher_no, qty=8, batch_no=batch)
		frappe.db.set_value("Stock Location Ledger", draft.name, "voucher_detail_no", detail_no)
		self.assertEqual(frappe.db.get_value("Stock Location Ledger", draft.name, "incoming_rate"), 0)

		sle = frappe._dict(
			{
				"item_code": self.item,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
				"batch_no": batch,
				"actual_qty": 8,
				"incoming_rate": 100,
				"voucher_type": "Stock Entry",
				"voucher_no": voucher_no,
				"voucher_detail_no": detail_no,
				"posting_datetime": frappe.utils.now(),
				"is_cancelled": 0,
			}
		)
		make_stock_location_ledgers_from_sle(sle)

		row = frappe.db.get_value(
			"Stock Location Ledger",
			{"voucher_no": voucher_no, "batch_no": batch},
			["name", "docstatus", "incoming_rate", "qty_after_transaction"],
			as_dict=True,
		)
		self.assertEqual(row.name, draft.name)
		self.assertEqual(row.docstatus, 1)
		self.assertEqual(row.incoming_rate, 100)
		self.assertEqual(row.qty_after_transaction, 8)

	def test_draft_bundle_emits_balance_excluded_ledgers(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			make_serial_batch_bundle,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			make_draft_ledgers_from_bundle,
		)

		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SLL-DFT-.####",
				"valuation_rate": 100,
			}
		).name
		voucher = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		bundle = make_serial_batch_bundle(
			{
				"item_code": item,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"voucher_no": voucher.name,
				"qty": 5,
				"rate": 100,
				"type_of_transaction": "Inward",
				"do_not_submit": True,
			}
		)
		bundle_doc = frappe.get_doc("Serial and Batch Bundle", bundle.name)
		bundle_doc.voucher_detail_no = frappe.generate_hash(length=10)
		make_draft_ledgers_from_bundle(bundle_doc)

		rows = frappe.get_all(
			"Stock Location Ledger",
			filters={"voucher_no": voucher.name, "voucher_detail_no": bundle_doc.voucher_detail_no},
			fields=["batch_no", "qty", "docstatus"],
		)
		self.assertTrue(rows)
		self.assertEqual(sum(r.qty for r in rows), 5)
		self.assertEqual(rows[0].docstatus, 0)

		repost_location_balance(
			{"item_code": item, "warehouse": "_Test Warehouse - _TC", "batch_no": rows[0].batch_no}
		)
		qty_after = frappe.db.get_value(
			"Stock Location Ledger",
			{"voucher_detail_no": bundle_doc.voucher_detail_no, "batch_no": rows[0].batch_no},
			"qty_after_transaction",
		)
		self.assertEqual(qty_after, 0)

	def test_backdated_entry_recomputes_following_balances(self):
		batch = frappe.generate_hash(length=10)
		later = self.make_draft_ledger(
			frappe.generate_hash(length=10),
			qty=10,
			batch_no=batch,
			posting_datetime="2026-07-10 10:00:00",
			submit=True,
		)
		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)
		self.assertEqual(self.qty_after(later.name), 10)

		# insert an entry dated BEFORE the existing one
		earlier = self.make_draft_ledger(
			frappe.generate_hash(length=10),
			qty=3,
			batch_no=batch,
			posting_datetime="2026-07-05 10:00:00",
			submit=True,
		)
		repost_location_balance(
			{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
		)

		self.assertEqual(self.qty_after(earlier.name), 3)
		self.assertEqual(self.qty_after(later.name), 13)

	def test_balance_isolated_per_batch(self):
		batch_a = frappe.generate_hash(length=10)
		batch_b = frappe.generate_hash(length=10)
		a = self.make_draft_ledger(frappe.generate_hash(length=10), qty=7, batch_no=batch_a, submit=True)
		b = self.make_draft_ledger(frappe.generate_hash(length=10), qty=5, batch_no=batch_b, submit=True)

		for batch in (batch_a, batch_b):
			repost_location_balance(
				{"item_code": self.item, "warehouse": "_Test Warehouse - _TC", "batch_no": batch}
			)

		self.assertEqual(self.qty_after(a.name), 7)
		self.assertEqual(self.qty_after(b.name), 5)

	def test_ledger_created_from_stock_ledger_entry(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		batch_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SLL-BCH-.####",
				"valuation_rate": 100,
			}
		).name

		se = make_stock_entry(item_code=batch_item, target="_Test Warehouse - _TC", qty=8, basic_rate=100)

		rows = frappe.get_all(
			"Stock Location Ledger",
			filters={"voucher_no": se.name, "is_cancelled": 0},
			fields=["batch_no", "qty", "qty_after_transaction", "docstatus", "warehouse"],
		)
		self.assertTrue(rows)
		self.assertEqual(sum(r.qty for r in rows), 8)
		self.assertEqual(rows[0].docstatus, 1)
		self.assertEqual(rows[0].qty_after_transaction, 8)

		se.cancel()
		cancelled = frappe.db.count(
			"Stock Location Ledger", {"voucher_no": se.name, "is_cancelled": 1, "docstatus": 2}
		)
		self.assertTrue(cancelled)

	def test_voucher_reader_matches_bundle_reader_for_batches(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			get_batches_for_voucher,
		)
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		batch_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SLL-RD-.####",
				"valuation_rate": 100,
			}
		).name
		se = make_stock_entry(item_code=batch_item, target="_Test Warehouse - _TC", qty=6, basic_rate=100)
		bundle = se.items[0].serial_and_batch_bundle

		from_bundle = get_batches_from_bundle(bundle)
		from_ledger = get_batches_for_voucher(se.doctype, se.name, se.items[0].name, "_Test Warehouse - _TC")

		self.assertEqual(dict(from_bundle), dict(from_ledger))
		self.assertEqual(sum(from_ledger.values()), 6)

	def test_voucher_reader_matches_bundle_reader_for_serials(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.stock_location_ledger.stock_location_ledger import (
			get_serial_nos_for_voucher,
		)
		from erpnext.stock.serial_batch_bundle import get_serial_nos

		serial_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SLL-SN-.####",
				"valuation_rate": 100,
			}
		).name
		se = make_stock_entry(item_code=serial_item, target="_Test Warehouse - _TC", qty=3, basic_rate=100)
		bundle = se.items[0].serial_and_batch_bundle

		from_bundle = sorted(get_serial_nos(bundle))
		from_ledger = sorted(
			get_serial_nos_for_voucher(se.doctype, se.name, se.items[0].name, "_Test Warehouse - _TC")
		)

		self.assertEqual(from_bundle, from_ledger)
		self.assertEqual(len(from_ledger), 3)
