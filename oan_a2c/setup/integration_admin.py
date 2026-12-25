"""The integration admin of this site: a role for the integration settings, and the user that holds it.

The role reads and writes the DocTypes in `SETTINGS`, of this app and of the apps installed with it. The
fields listed there are moved to LOCKED_LEVEL, which the role can only read: an endpoint URL decides where
stored credentials are sent, and the sign-in fields decide whose tokens the site trusts and which roles they
carry. It also reads, writes and creates `Email Account`, with no field locked. Custom DocPerm and Property
Setters are used, so the shared apps stay unchanged.
"""

import os

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.permissions import add_permission, update_permission_property

ROLE = "A2C Integration Admin"
DEFAULT_USERNAME = "integration-admin"
DEFAULT_EMAIL = "integration-admin@a2c.oan.internal"
# A permlevel no DocType uses, so the rules below change nothing about the levels they already have.
LOCKED_LEVEL = 8
# DocType -> fields the role can read but not change.
SETTINGS = {
	"OAN IAM Service": (
		"base_url",
		"issuer",
		"userinfo_url",
		"jwks_url",
		"application",
		"client_id",
		"provider_id",
		"default_roles",
	),
	"OAN Messaging Settings": ("base_url", "telegram_api_url", "chat_link_source_url"),
	"A2C OpenG2P Settings": (
		"keycloak_url",
		"consent_manager_url",
		"composite_url",
		"agent_api_url",
		"da_registry_api_url",
		"da_services_url",
		"participant_registry_api_url",
		"mds_base_url",
		"verify_ssl",
	),
}


def ensure_role():
	"""Create the role and its permissions. Idempotent: runs on install, on migrate and before `sync`."""
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(
			ignore_permissions=True
		)
	for doctype, locked in SETTINGS.items():
		if not frappe.db.exists("DocType", doctype):
			continue
		for fieldname in locked:
			field = frappe.get_meta(doctype).get_field(fieldname)
			if field and field.permlevel == 0:
				make_property_setter(
					doctype, fieldname, "permlevel", LOCKED_LEVEL, "Int", validate_fields_for_doctype=False
				)
		_grant(doctype)
	# Outgoing and incoming mail. No field is locked: the role has to set the servers. No delete.
	_rule("Email Account", ROLE, 0, ("write", "create"))


def _grant(doctype):
	_rule(doctype, ROLE, 0, ("write",))
	# Whoever could read or write the DocType keeps that on the fields moved to LOCKED_LEVEL.
	holders = frappe.get_all(
		"Custom DocPerm",
		filters={"parent": doctype, "permlevel": 0, "if_owner": 0, "role": ("!=", ROLE)},
		fields=["role", "write"],
	)
	for holder in holders:
		_rule(doctype, holder.role, LOCKED_LEVEL, ("write",) if holder.write else ())
	_rule(doctype, ROLE, LOCKED_LEVEL, ())


def _rule(doctype, role, permlevel, ptypes):
	"""Grant read, plus `ptypes`, to `role` at `permlevel`."""
	if not frappe.db.exists(
		"Custom DocPerm", {"parent": doctype, "role": role, "permlevel": permlevel, "if_owner": 0}
	):
		add_permission(doctype, role, permlevel)
	for ptype in ptypes:
		update_permission_property(doctype, role, permlevel, ptype, 1)


def sync() -> str:
	"""Create the integration admin user from $OAN_INTEGRATION_ADMIN_USERNAME, _EMAIL and _PASSWORD.

	Skipped without a password. An existing user keeps its password and email, so what was changed in the
	Desk survives an upgrade. An account that holds any other role is left alone.
	"""
	ensure_role()
	password = os.environ.get("OAN_INTEGRATION_ADMIN_PASSWORD")
	if not password:
		return "Integration admin user: no password given, skipped"
	username = (os.environ.get("OAN_INTEGRATION_ADMIN_USERNAME") or "").strip().lower() or DEFAULT_USERNAME
	email = (os.environ.get("OAN_INTEGRATION_ADMIN_EMAIL") or "").strip().lower() or DEFAULT_EMAIL
	name = frappe.db.get_value("User", {"username": username}) or frappe.db.exists("User", email)
	message = f"Integration admin user {name or username} already exists"
	if name:
		roles = set(frappe.get_all("Has Role", {"parent": name, "parenttype": "User"}, pluck="role"))
		if name in ("Administrator", "Guest") or roles - {ROLE}:
			message = f"Integration admin user: {name} already holds other roles, left unchanged"
		elif not roles:
			frappe.get_doc("User", name).add_roles(ROLE)
	else:
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"username": username,
				"first_name": "Integration Admin",
				"send_welcome_email": 0,
				"new_password": password,
				"roles": [{"role": ROLE}],
			}
		).insert(ignore_permissions=True)
		# The Desk login page accepts a username only with this setting.
		frappe.db.set_single_value("System Settings", "allow_login_using_user_name", 1)
		message = f"Integration admin user {username} created"
	frappe.db.commit()  # nosemgrep -- a one-off deploy job, not a request
	return message  # printed by `bench execute`
