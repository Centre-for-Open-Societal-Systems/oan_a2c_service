# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class A2CPendingLeadAssignment(Document):
	"""A lead handed to a registry agent who has not signed in to A2C yet.

	The lead stays unassigned and shows nothing until the agent's first sign-in
	(`apply_pending_assignments`), which makes it theirs.
	"""
