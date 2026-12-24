"""How an assigned lead's status reads on its page: who holds it and where.

The stored status stays the workflow state; this is only its label.
"""

import frappe
from frappe import _

from oan_a2c.a2c_marketplace.lead_status import ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT
from oan_a2c.a2c_marketplace.permissions import get_user_bank


def assigned_status_label(lead, woreda: str | None, kebele: str | None) -> str | None:
	""" "(Assigned) to <bank>, <woreda>" for a bank agent's lead, "(Assigned) to <name>,
	Extension Dept, <kebele>" for a Development Agent's; None for any other status.

	The place is the farmer's. A part with no value is left out.
	"""
	user = lead.get("assigned_to")
	held_name = lead.get("assignee_name")
	if not (user or held_name) or lead.get("status") not in (ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT):
		return None
	if lead.status == ASSIGNED_BANK_AGENT:
		# An agent not yet signed in has no bank of their own; the lead was handed over within the caller's.
		bank = get_user_bank(user or frappe.session.user)
		bank_name = frappe.db.get_value("A2C Participating Bank", bank, "bank_name") if bank else None
		parts = [bank_name, woreda]
	else:
		name = (frappe.db.get_value("User", user, "full_name") or user) if user else held_name
		parts = [name, "Extension Dept", kebele]
	return _("(Assigned) to {0}").format(", ".join(p for p in parts if p))
