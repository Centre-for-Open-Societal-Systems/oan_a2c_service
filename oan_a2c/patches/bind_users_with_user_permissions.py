import frappe

from oan_a2c.a2c_marketplace.farmer_identity import ensure_profile
from oan_a2c.a2c_marketplace.permissions import sync_farmer_profile_permission
from oan_a2c.a2c_marketplace.roles import FARMER_ROLE


def execute():
	"""Make the bank and farmer-profile bindings real User Permissions.

	A Loan Application's `bank` is now a Link, so Frappe applies a bank user's User
	Permission to it. That needs the value to be the bank's name, not its bank_code, in
	both the permission and the applications. A farmer's profile gets the User Permission
	its `user` implies, which scopes the farmer to it the way a bank's staff are scoped
	to their bank, after giving any farmer who has none an empty one.
	"""
	by_code = {
		row.bank_code: row.name
		for row in frappe.get_all("A2C Participating Bank", fields=["name", "bank_code"])
		if row.bank_code and row.bank_code != row.name
	}
	for code, name in by_code.items():
		frappe.db.set_value(
			"User Permission",
			{"allow": "A2C Participating Bank", "for_value": code},
			"for_value",
			name,
			update_modified=False,
		)
		frappe.db.set_value("A2C Loan Application", {"bank": code}, "bank", name, update_modified=False)

	# Farmers get their profile when they sign in; those who signed in before that did not.
	for farmer in frappe.get_all(
		"Has Role", filters={"role": FARMER_ROLE, "parenttype": "User"}, pluck="parent"
	):
		ensure_profile(farmer)

	for profile in frappe.get_all(
		"A2C Farmer Profile", filters={"user": ["is", "set"]}, fields=["name", "user"]
	):
		sync_farmer_profile_permission(profile)
