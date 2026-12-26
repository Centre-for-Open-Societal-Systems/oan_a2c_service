import frappe
from frappe.permissions import update_permission_property

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE


def execute():
	"""Grant `reject` on a site that has its own A2C Lead permission rows.

	The DocType's rows grant it, but Frappe ignores them once Custom DocPerm rows exist.
	Whoever works leads may reject them; the Bank Admin only views them.
	"""
	rows = frappe.get_all(
		"Custom DocPerm",
		filters={"parent": "A2C Lead", "permlevel": 0, "read": 1, "work": 1, "if_owner": 0},
		pluck="role",
	)
	for role in rows:
		if role != BANK_ADMIN_ROLE:
			update_permission_property("A2C Lead", role, 0, "reject", 1)
