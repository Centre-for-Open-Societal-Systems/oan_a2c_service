# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt
"""
Custom fields this app adds to standard (Frappe-owned) doctypes.

These live in code and are installed idempotently from both the `after_install`
and `after_migrate` hooks. This is the mechanism ERPNext and other official
Frappe apps use to own fields on doctypes they don't ship.

Why not a patch: `install_app()` calls `set_all_patches_as_completed()`, which
records every entry in `patches.txt` as already-run *without executing it*. So a
patch that creates a custom field never runs on a fresh install (e.g. CI's
`bench new-site` + `install-app`), and the column is missing. `after_install`
runs on that path; `after_migrate` keeps already-provisioned sites self-healing.

`create_custom_fields` is idempotent (it updates in place), so running on every
migrate is safe.
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

# `User.oan_must_change_password` is owned by oan_auth_service. The old
# `a2c_must_change_password` field is no longer created; the migrate_must_change_password
# patch copies its values across.
#
# `User.a2c_fayda_id` (A2C-563) is the farmer's own Fayda ID, recorded by the first
# registry lookup that finds it (see a2c_marketplace.farmer_identity). Farmer
# self-service consent and applications are refused for any other ID.
# set_only_once: nobody can repoint it through the API once it is set; a System
# Manager corrects a wrong binding with frappe.db.set_value from the console.
CUSTOM_FIELDS: dict = {
	"User": [
		{
			"fieldname": "a2c_fayda_id",
			"label": "Fayda ID (A2C)",
			"fieldtype": "Data",
			"insert_after": "mobile_no",
			"set_only_once": 1,
			"no_copy": 1,
			"description": "The farmer's own Fayda ID. Self-service consent and loan applications are limited to it.",
		}
	]
}


def setup_custom_fields():
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
