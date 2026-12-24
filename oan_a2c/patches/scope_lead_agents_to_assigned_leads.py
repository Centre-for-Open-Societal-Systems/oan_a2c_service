import frappe

from oan_a2c.a2c_marketplace.permissions import sync_lead_assignment_permission


def execute():
	"""Give every agent the User Permission that narrows A2C Lead to the leads assigned to them.

	Agents used to be scoped by a permission_query_conditions hook; the row replaces it, so
	each existing user needs it once, and is taken from anyone who may manage leads.
	"""
	for name in frappe.get_all("User", filters={"enabled": 1}, pluck="name"):
		sync_lead_assignment_permission(frappe.get_doc("User", name))
