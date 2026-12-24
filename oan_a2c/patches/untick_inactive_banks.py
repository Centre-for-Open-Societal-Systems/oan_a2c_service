import frappe


def execute():
	"""A2C Participating Bank.a2c_enabled starts ticked; only Active banks keep it."""
	frappe.db.set_value(
		"A2C Participating Bank", {"status": ("!=", "Active")}, "a2c_enabled", 0, update_modified=False
	)
