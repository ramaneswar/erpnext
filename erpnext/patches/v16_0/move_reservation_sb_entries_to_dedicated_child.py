import frappe

FIELDS = [
	"name",
	"creation",
	"modified",
	"modified_by",
	"owner",
	"docstatus",
	"idx",
	"parent",
	"parentfield",
	"parenttype",
	"serial_no",
	"batch_no",
	"qty",
	"warehouse",
	"delivered_qty",
]


def execute():
	if not frappe.db.table_exists("Serial and Batch Entry"):
		return

	entry = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(entry)
		.select(*[entry[field] for field in FIELDS])
		.where(entry.parenttype == "Stock Reservation Entry")
		.run(as_dict=True)
	)
	if not rows:
		return

	values = [tuple(row.get(field) for field in FIELDS) for row in rows]
	frappe.db.bulk_insert("Stock Reservation Serial Batch", FIELDS, values, ignore_duplicates=True)

	frappe.db.delete("Serial and Batch Entry", {"parenttype": "Stock Reservation Entry"})
