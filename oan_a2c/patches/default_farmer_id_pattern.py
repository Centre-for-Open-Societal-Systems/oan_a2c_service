"""Give existing sites the default Farmer ID Pattern; a new field on a Single starts empty."""

import frappe

from oan_a2c.a2c_marketplace.farmer_identity import DEFAULT_FARMER_ID_PATTERN

SETTINGS = "A2C OpenG2P Settings"


def execute():
	if not frappe.db.get_single_value(SETTINGS, "farmer_id_pattern"):
		frappe.db.set_single_value(SETTINGS, "farmer_id_pattern", DEFAULT_FARMER_ID_PATTERN)
