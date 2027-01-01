from typing import get_args

import frappe
from frappe.installer import install_app, update_site_config

from oan_a2c.a2c_marketplace.lead_workflow import backfill_terminal_lead_visits, install_lead_workflow
from oan_a2c.a2c_marketplace.loan_workflow import install_loan_workflow
from oan_a2c.a2c_marketplace.roles import BANK_ADMIN_ROLE, BANK_APPLICANT_ROLE, FARMER_ROLE
from oan_a2c.api.utils import GenderValue
from oan_a2c.setup.administrative_areas import seed_administrative_areas
from oan_a2c.setup.bell_notifications import seed_bell_notifications
from oan_a2c.setup.custom_fields import setup_custom_fields
from oan_a2c.setup.integration_admin import ensure_role as ensure_integration_admin_role
from oan_a2c.setup.notifications import seed_notifications
from oan_a2c.setup.roles import setup_roles
from oan_a2c.setup.service_users import ensure_partner_service_user


def setup_self_registerable_roles():
	"""Ensure jwt_self_registerable_roles in site_config.json includes A2C Bank Applicant,
	and not A2C Bank Admin or A2C Farmer: A2C Bank Admin comes with a bank binding
	(register_bank), and holding it without one would mean seeing every bank; farmers
	cannot self-register."""
	current_roles = list(frappe.conf.get("jwt_self_registerable_roles") or [])
	required_roles = [BANK_APPLICANT_ROLE]
	disallowed_roles = {BANK_ADMIN_ROLE, FARMER_ROLE}
	updated = any(r in disallowed_roles for r in current_roles)
	current_roles = [r for r in current_roles if r not in disallowed_roles]
	for role in required_roles:
		if role not in current_roles:
			current_roles.append(role)
			updated = True
	if updated:
		update_site_config("jwt_self_registerable_roles", current_roles)


def setup_desk_home_page():
	"""Open the desk on the workspace instead of the setup wizard.

	`bench new-site` stores `setup-wizard` as the desk home page, and only the wizard's last step
	resets it. A site created by a job never runs the wizard, and `bench migrate` marks Frappe's
	setup complete as soon as a non-admin user exists (the seeded demo users). The desk then boots
	into the wizard, which sends it back to /desk, and the page reloads in a loop. A home page an
	admin chose is left alone.
	"""
	if frappe.db.get_default("desktop:home_page") == "setup-wizard":
		frappe.db.set_default("desktop:home_page", "workspace")


def setup_genders():
	"""Create the Gender records the API accepts.

	Frappe creates them in the setup wizard, which a site created by a job never runs, so
	every gender would be refused as unsupported.
	"""
	for gender in get_args(GenderValue):
		if not frappe.db.exists("Gender", gender):
			frappe.get_doc({"doctype": "Gender", "gender": gender}).insert(ignore_permissions=True)


def setup_country():
	"""Set System Settings `country` to Ethiopia on a site that has none.

	The messaging app reads a number without a country code in this country, and registries
	hold local `09...` numbers, which it rejects while the field is empty. A country an
	admin chose is left alone.
	"""
	if not frappe.db.get_single_value("System Settings", "country"):
		frappe.db.set_single_value("System Settings", "country", "Ethiopia")


def setup_strict_user_permissions():
	"""Hide a record whose Link is empty from a user with a User Permission on that Link.

	Without it Frappe lets such a record through, so a bank user would see a document with
	no bank and a farmer an application with no profile. This app's bank and farmer-profile
	scoping rests on User Permissions, so it must not leave that gap.
	"""
	frappe.db.set_single_value("System Settings", "apply_strict_user_permissions", 1)


def after_install():
	setup_roles()
	ensure_integration_admin_role()
	setup_strict_user_permissions()
	setup_genders()
	setup_country()
	# Patches do not run on a fresh install. Call both explicitly because doc_events hooks
	# are not yet loaded during after_install (frappe.local.doc_events_hooks is reset after).
	install_loan_workflow()
	install_lead_workflow()
	ensure_partner_service_user()
	setup_custom_fields()
	setup_self_registerable_roles()
	setup_desk_home_page()
	seed_administrative_areas()
	seed_notifications()
	seed_bell_notifications()


def ensure_messaging_app():
	"""Install oan_messaging_service on existing sites upgraded from oan_messaging_connector."""
	if "oan_messaging_service" not in frappe.get_installed_apps():
		install_app("oan_messaging_service", set_as_patched=True)


def after_migrate():
	ensure_messaging_app()
	setup_roles()
	ensure_integration_admin_role()
	setup_strict_user_permissions()
	setup_genders()
	setup_country()
	ensure_partner_service_user()
	setup_custom_fields()
	setup_self_registerable_roles()
	setup_desk_home_page()
	seed_administrative_areas()
	seed_notifications()
	seed_bell_notifications()
	backfill_terminal_lead_visits()
