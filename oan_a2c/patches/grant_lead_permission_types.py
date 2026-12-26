import frappe
from frappe.permissions import update_permission_property

from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_HELPDESK_ROLE


def execute():
	"""Carry the old lead rules onto a site that has its own A2C Lead permission rows.

	The DocType's rows grant `work` and `view_loan_terms`, but Frappe ignores them once
	Custom DocPerm rows exist (Role Permission Manager, or a role made through the admin
	API). There, whoever read leads could work them except the Bank Admin, and the Bank
	Helpdesk saw loan terms.
	"""
	rows = frappe.get_all(
		"Custom DocPerm",
		filters={"parent": "A2C Lead", "permlevel": 0, "read": 1, "if_owner": 0},
		pluck="role",
	)
	for role in rows:
		if role != BANK_ADMIN_ROLE:
			update_permission_property("A2C Lead", role, 0, "work", 1)
		if role in (BANK_HELPDESK_ROLE, "A2C Administrator", "System Manager"):
			update_permission_property("A2C Lead", role, 0, "view_loan_terms", 1)
