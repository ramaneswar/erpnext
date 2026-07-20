import frappe


def run():
	rows = frappe.get_all(
		"Item Price",
		filters={"item_code": "_Test Item"},
		fields=["name", "price_list", "price_list_rate", "currency", "uom", "selling", "buying"],
	)
	print("count:", len(rows))
	for r in rows:
		print(r)
