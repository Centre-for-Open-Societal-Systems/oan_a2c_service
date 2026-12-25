"""Settings the oan-a2c-service chart writes into the DB on every install and upgrade.

The chart's site-settings Job runs `bench execute oan_a2c.setup.site_settings.sync` with the values
in environment variables: lists and maps from the chart values as JSON, credentials from a Kubernetes
Secret. Nothing is written to site_config.json.
"""

import json
import os

import frappe
from frappe import _
from frappe.utils import cint
from oan_messaging_service.site_settings import sync_settings as sync_messaging_settings

from oan_a2c.a2c_marketplace.roles import INTEGRATION_ADMIN_ROLE

IAM_SERVICE_DOCTYPE = "OAN IAM Service"
OPENG2P_SETTINGS_DOCTYPE = "A2C OpenG2P Settings"
IAM_SERVICES_ENV = "OAN_IAM_SERVICES"
OPENG2P_SETTINGS_ENV = "OAN_OPENG2P_SETTINGS"
MDS_GEOGRAPHY_ENV = "OAN_MDS_GEOGRAPHY"
# Partner credentials, read from the Secret the chart's openg2pPartnerSecret names.
OPENG2P_PARTNER_ENV = {
	"partner_client_id": "OAN_OPENG2P_PARTNER_CLIENT_ID",
	"partner_client_secret": "OAN_OPENG2P_PARTNER_CLIENT_SECRET",
	"partner_username": "OAN_OPENG2P_PARTNER_USERNAME",
	"partner_password": "OAN_OPENG2P_PARTNER_PASSWORD",
}
# The staff-realm service account that lists agents in the registries, read from the Secret the
# chart's openg2pStaffSecret names.
OPENG2P_STAFF_ENV = {
	"staff_client_id": "OAN_OPENG2P_STAFF_CLIENT_ID",
	"staff_client_secret": "OAN_OPENG2P_STAFF_CLIENT_SECRET",
}


def sync():
	sync_iam_services()
	sync_openg2p_settings()
	sync_mds_geography()
	sync_messaging_settings()
	sync_integration_admin()


def sync_integration_admin():
	"""Create the user that holds only the integration admin role, from $OAN_A2C_INTEGRATION_ADMIN_EMAIL and
	$OAN_A2C_INTEGRATION_ADMIN_PASSWORD.

	Skipped when either is empty. An existing user keeps its password, so a password changed in the
	Desk survives an upgrade. An account that holds any other role is left alone.
	"""
	email = (os.environ.get("OAN_A2C_INTEGRATION_ADMIN_EMAIL") or "").strip().lower()
	password = os.environ.get("OAN_A2C_INTEGRATION_ADMIN_PASSWORD")
	if not email or not password:
		print("Integration admin user: no email and password given, skipped")
		return
	if not frappe.db.exists("User", email):
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Integration Admin",
				"send_welcome_email": 0,
				"new_password": password,
				"roles": [{"role": INTEGRATION_ADMIN_ROLE}],
			}
		)
		user.insert(ignore_permissions=True)
		print(f"Integration admin user {email} created")
		return
	roles = set(frappe.get_all("Has Role", {"parent": email, "parenttype": "User"}, pluck="role"))
	if email in ("administrator", "guest") or roles - {INTEGRATION_ADMIN_ROLE}:
		print(f"Integration admin user: {email} already holds other roles, left unchanged")
	elif not roles:
		frappe.get_doc("User", email).add_roles(INTEGRATION_ADMIN_ROLE)


def sync_iam_services():
	"""Create or update the `OAN IAM Service` rows given as a JSON list in $OAN_IAM_SERVICES.

	Each entry is matched by `key` and uses the DocType's field names; the fields it names are set and
	the others are left as they are. `default_roles` is a list of role names. Rows that are not listed
	are kept.
	"""
	entries = json.loads(os.environ.get(IAM_SERVICES_ENV) or "[]")
	meta = frappe.get_meta(IAM_SERVICE_DOCTYPE)
	for entry in entries:
		key = entry.get("key")
		if not key:
			frappe.throw(_("Every entry of {0} needs a `key`.").format(IAM_SERVICES_ENV))
		doc = (
			frappe.get_doc(IAM_SERVICE_DOCTYPE, key)
			if frappe.db.exists(IAM_SERVICE_DOCTYPE, key)
			else frappe.new_doc(IAM_SERVICE_DOCTYPE)
		)
		for fieldname, value in entry.items():
			if fieldname == "default_roles":
				doc.set("default_roles", [{"role": role} for role in value or []])
			elif meta.has_field(fieldname):
				doc.set(fieldname, value)
			else:
				frappe.throw(
					_("{0}[{1}]: {2} has no field `{3}`.").format(
						IAM_SERVICES_ENV, key, IAM_SERVICE_DOCTYPE, fieldname
					)
				)
		doc.save(ignore_permissions=True)
	print(f"{IAM_SERVICE_DOCTYPE}: {len(entries)} row(s) written")


def sync_openg2p_settings():
	"""Set the `A2C OpenG2P Settings` fields given in $OAN_OPENG2P_SETTINGS (a JSON map) and the partner
	credentials in $OAN_OPENG2P_PARTNER_* and $OAN_OPENG2P_STAFF_*.

	Empty values are skipped, so a field left out or a credential missing from the Secret keeps what
	the DB has. Password fields are stored encrypted with the site's encryption_key.
	"""
	values = {
		fieldname: value
		for fieldname, value in json.loads(os.environ.get(OPENG2P_SETTINGS_ENV) or "{}").items()
		if value not in (None, "")
	}
	for fieldname, env in {**OPENG2P_PARTNER_ENV, **OPENG2P_STAFF_ENV}.items():
		if os.environ.get(env):
			values[fieldname] = os.environ[env]
	if not values:
		return
	_write_openg2p_settings(values)


def sync_mds_geography():
	"""Set the MDS geography fields on `A2C OpenG2P Settings` from $OAN_MDS_GEOGRAPHY."""
	values = {
		fieldname: value
		for fieldname, value in json.loads(os.environ.get(MDS_GEOGRAPHY_ENV) or "{}").items()
		if value not in (None, "")
	}
	if "mds_geo_sync_enabled" in values:
		values["mds_geo_sync_enabled"] = cint(values["mds_geo_sync_enabled"])
	if not values:
		return
	_write_openg2p_settings(values)


def _write_openg2p_settings(values: dict):
	meta = frappe.get_meta(OPENG2P_SETTINGS_DOCTYPE)
	unknown = sorted(fieldname for fieldname in values if not meta.has_field(fieldname))
	if unknown:
		frappe.throw(_("{0} has no field {1}.").format(OPENG2P_SETTINGS_DOCTYPE, ", ".join(unknown)))
	doc = frappe.get_single(OPENG2P_SETTINGS_DOCTYPE)
	doc.update(values)
	doc.save(ignore_permissions=True)
	print(f"{OPENG2P_SETTINGS_DOCTYPE}: {', '.join(sorted(values))} written")
