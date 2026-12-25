# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt
"""
Provision and maintain app-owned roles declaratively in code.

Runs idempotently on both `after_install` and `after_migrate`.
"""

import frappe
from frappe.permissions import add_permission, update_permission_property

from oan_a2c.a2c_marketplace.roles import (
	ADMIN_ROLE,
	ATI_HELPDESK_ROLE,
	BANK_ADMIN_ROLE,
	BANK_AGENT_ROLE,
	BANK_APPLICANT_ROLE,
	BANK_HELPDESK_ROLE,
	DASHBOARD_VIEWER_ROLE,
	DEVELOPMENT_AGENT_ROLE,
	FARMER_ROLE,
	INTEGRATION_ADMIN_ROLE,
)

# App roles and their desk_access requirements.
# Only the platform admin and the integration admin work in the Frappe Desk. Everyone
# else uses the JWT API through their own portal, so their roles have desk_access = 0: holders stay Website
# Users, never see /app, and do not consume Desk seats.
APP_ROLES = [
	{"role_name": ADMIN_ROLE, "desk_access": 1},
	{"role_name": INTEGRATION_ADMIN_ROLE, "desk_access": 1},
	{"role_name": BANK_ADMIN_ROLE, "desk_access": 0},
	{"role_name": BANK_AGENT_ROLE, "desk_access": 0},
	{"role_name": BANK_HELPDESK_ROLE, "desk_access": 0},
	{"role_name": ATI_HELPDESK_ROLE, "desk_access": 0},
	{"role_name": BANK_APPLICANT_ROLE, "desk_access": 0},
	{"role_name": DEVELOPMENT_AGENT_ROLE, "desk_access": 0},
	{"role_name": FARMER_ROLE, "desk_access": 0},
	{"role_name": DASHBOARD_VIEWER_ROLE, "desk_access": 0},
]


def setup_roles():
	"""Ensure all A2C roles exist with the correct desk_access configuration."""
	for role in APP_ROLES:
		role_name = role["role_name"]
		desk_access = role["desk_access"]
		if frappe.db.exists("Role", role_name):
			role_doc = frappe.get_doc("Role", role_name)
			if role_doc.desk_access != desk_access:
				# Save the document, not db.set_value: Role.on_update re-evaluates every
				# holder's user_type (System vs Website User) when desk_access changes.
				role_doc.desk_access = desk_access
				role_doc.save(ignore_permissions=True)
		else:
			frappe.get_doc(
				{
					"doctype": "Role",
					"role_name": role_name,
					"desk_access": desk_access,
				}
			).insert(ignore_permissions=True)


def setup_integration_permissions():
	"""Let the integration admin edit `OAN Messaging Settings`, which belongs to oan_messaging_service.

	Permlevel 1 holds its endpoint URLs: whoever changes one can send the stored credentials to another
	server, so the integration admin only reads them. The System Manager rows are set here too, because
	Custom DocPerm, once present, replaces the DocType's own permissions. A2C OpenG2P Settings carries
	its rows in its own JSON.
	"""
	doctype = "OAN Messaging Settings"
	rules = (
		("System Manager", 0, ("write", "create")),
		(INTEGRATION_ADMIN_ROLE, 0, ("write", "create")),
		("System Manager", 1, ("write",)),
		(INTEGRATION_ADMIN_ROLE, 1, ()),
	)
	for role, permlevel, ptypes in rules:
		if not frappe.db.exists(
			"Custom DocPerm", {"parent": doctype, "role": role, "permlevel": permlevel, "if_owner": 0}
		):
			add_permission(doctype, role, permlevel)
		for ptype in ptypes:
			update_permission_property(doctype, role, permlevel, ptype, 1)
