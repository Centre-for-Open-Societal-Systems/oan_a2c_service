# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from pydantic import ValidationError

from oan_a2c.a2c_marketplace.bank_profile import DOCTYPE_UNCHECKED_FIELDS, BankProfileFields
from oan_a2c.api.utils import FieldValidationError


class A2CParticipatingBank(Document):
	def validate(self):
		"""Apply the API's profile rules to every save, Desk edits included (A2C-596).

		Only fields that are new or changed are checked: a bank saved before a rule
		existed is not blocked from an unrelated save (status, contacts, KYC) by a
		stored value the rule would now refuse. The checked values are saved as the
		rules return them (trimmed text, E.164 phone). DOCTYPE_UNCHECKED_FIELDS
		(bank_code, A2C-597) are left to the API.
		"""
		changed = {
			field: self.get(field)
			for field in BankProfileFields.model_fields
			if field not in DOCTYPE_UNCHECKED_FIELDS and (self.is_new() or self.has_value_changed(field))
		}
		if not changed:
			return
		try:
			checked = BankProfileFields(**changed)
		except ValidationError as e:
			errors = {
				str(error["loc"][0]): error["msg"].removeprefix("Value error, ") for error in e.errors()
			}
			# The dialog for Desk; the field-keyed error for an API caller, which
			# handle_api_errors answers with a 400 whose details name the fields.
			frappe.msgprint(
				list(errors.values()), title=_("Invalid bank details"), indicator="red", as_list=True
			)
			raise FieldValidationError(errors=errors) from None
		for field in changed:
			self.set(field, getattr(checked, field))

	def after_insert(self):
		# Seed default stages for the newly created bank
		default_stages = [
			{"label": "Submitted", "archetype_state": "In Transition", "sequence": 1},
			{"label": "Processed", "archetype_state": "In Transition", "sequence": 2},
			{"label": "Verified", "archetype_state": "In Transition", "sequence": 3},
			{"label": "Approved", "archetype_state": "In Transition", "sequence": 4},
			{"label": "Disbursed", "archetype_state": "Completed", "sequence": 5},
			{"label": "Rejected", "archetype_state": "Rejected", "sequence": 6},
		]
		for stage in default_stages:
			frappe.get_doc(
				{
					"doctype": "A2C Loan Status Stage",
					"bank": self.name,
					"label": stage["label"],
					"archetype_state": stage["archetype_state"],
					"sequence": stage["sequence"],
				}
			).insert(ignore_permissions=True)

	def on_update(self):
		# Only enforce activation requirements (and run status side effects) when the
		# status actually transitions. on_update fires on every save, so gating on
		# has_value_changed keeps unrelated edits (contacts, profile) from re-triggering
		# the KYC/contacts guard once the bank is already Active.
		if not self.has_value_changed("status"):
			return

		if self.status == "Active":
			if not self.kyc_document:
				frappe.throw(_("KYC Document is required to activate the bank."))
			if not self.gro_name or not self.ops_name:
				frappe.throw(_("GRO Name and Ops Name are required to activate the bank."))

		# Handle Suspended / Active side effects on User records.
		# If suspended, disable users. If active, enable users.
		if self.status == "Suspended":
			self.set_users_enabled(0)
			self.withdraw_active_products()
		elif self.status == "Active":
			self.set_users_enabled(1)

	def withdraw_active_products(self):
		"""Move the bank's Active loan products back to Pending Approval.

		A suspension must not be undone silently for the catalog: if the products
		stayed Active, reinstating the bank would put every one of them back in
		front of farmers and Development Agents with no action from the bank. A
		Bank Admin re-activates each product they still want to offer.

		Each product is saved through its controller, so the catalog lookup is
		refreshed, a Status Changed audit event records the reason and the bank's
		team is notified. ignore_validate skips the content checks (and the
		before_save role logic, which could flip the status back): only the
		status changes, and a legacy product that fails today's content rules
		must not block the suspension.
		"""
		for name in frappe.get_all(  # bank-scope-exempt: system side effect, filtered to this bank
			"A2C Loan Product", filters={"bank": self.name, "status": "Active"}, pluck="name"
		):
			product = frappe.get_doc("A2C Loan Product", name)
			product.status = "Pending Approval"
			product._status_reason = _("Bank suspended. A Bank Admin must re-activate the product.")
			product.flags.ignore_validate = True
			product.save(ignore_permissions=True)

	def set_users_enabled(self, enabled):
		users = frappe.get_all(
			"User Permission",
			filters={"allow": "A2C Participating Bank", "for_value": self.name},
			fields=["user"],
		)
		for u in users:
			frappe.db.set_value("User", u.user, "enabled", enabled)
