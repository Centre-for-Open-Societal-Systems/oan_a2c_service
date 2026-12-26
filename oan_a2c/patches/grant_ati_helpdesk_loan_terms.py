import frappe
from frappe.permissions import update_permission_property

from oan_a2c.a2c_marketplace.roles import ATI_HELPDESK_ROLE


def execute():
	"""Grant the ATI Helpdesk `view_loan_terms` on a site with its own A2C Lead permission rows.

	The DocType's row grants it, but Frappe ignores it once Custom DocPerm rows exist.
	"""
	if frappe.db.exists(
		"Custom DocPerm",
		{"parent": "A2C Lead", "role": ATI_HELPDESK_ROLE, "permlevel": 0, "read": 1, "if_owner": 0},
	):
		update_permission_property("A2C Lead", ATI_HELPDESK_ROLE, 0, "view_loan_terms", 1)
