# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from oan_a2c.a2c_marketplace.administrative_area import set_location


class A2CFarmerProfile(Document):
	def validate(self):
		if self.phone_number and not self.phone_number.isdigit() and not self.phone_number.startswith("+"):
			frappe.throw(_("Phone Number must contain only digits or start with +"))
		set_location(self)
		self._keep_own_fayda_id()

	def _keep_own_fayda_id(self):
		"""A farmer account's Fayda ID cannot be changed once recorded (A2C-563).

		It decides whose registry record, consent and applications the farmer may
		use, and farmers have write permission on their own profile. Saving the same
		ID in another form (e.g. with a "FAN-" prefix, as beneficiary360 sends it)
		is fine. A System Manager can still correct a wrong one.
		"""
		from oan_a2c.a2c_marketplace.farmer_identity import is_farmer_id, is_same_fayda_id
		from oan_a2c.a2c_marketplace.permissions import is_platform_admin

		if self.is_new() or not self.user:
			return
		before = self.get_doc_before_save()
		if not before or is_platform_admin():
			return
		from_registry = self.flags.from_registry
		# A Farmer ID identifies the farmer as much as the Fayda ID does.
		if not from_registry and self.farmer_id != before.farmer_id and is_farmer_id(self.farmer_id):
			frappe.throw(_("The Farmer ID of a farmer's account cannot be changed."), frappe.ValidationError)
		if not before.fayda_id or is_same_fayda_id(before.fayda_id, self.fayda_id):
			return
		# A farmer first known by their Farmer ID gets the registry's Fayda ID at consent.
		if from_registry and is_farmer_id(before.fayda_id) and self.farmer_id == before.fayda_id:
			return
		frappe.throw(_("The Fayda ID of a farmer's account cannot be changed."), frappe.ValidationError)
