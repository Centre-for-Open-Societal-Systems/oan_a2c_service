import frappe
from frappe import _
from frappe.model.document import Document

from oan_a2c.a2c_marketplace.lead_status import locked_statuses, terminal_lead_statuses
from oan_a2c.a2c_marketplace.permissions import can_manage_all_leads, check_lead_assignee


class A2CLead(Document):
	def before_save(self):
		self._enforce_assignment_rules()
		self._enforce_phone_uniqueness()
		self._enforce_external_id_uniqueness()

	def _enforce_assignment_rules(self):
		"""Only whoever manages leads assigns them, and only to an agent they may reach.

		Someone who works leads takes the lead they create; nothing else lets them assign.
		"""
		if self.flags.ignore_permissions or not self.assigned_to:
			return
		if not self.is_new() and not self.has_value_changed("assigned_to"):
			return
		caller = frappe.session.user
		if can_manage_all_leads(caller):
			check_lead_assignee(caller, self.assigned_to)
		elif not (
			self.is_new()
			and self.assigned_to == caller
			and frappe.has_permission("A2C Lead", "work", user=caller)
		):
			frappe.throw(_("Only a helpdesk can assign leads."), frappe.PermissionError)

	def after_insert(self):
		self._clear_number_card_cache()

	def on_update(self):
		self._cancel_visits_if_terminal()

	def _cancel_visits_if_terminal(self):
		"""System-cancel open visits whenever the lead enters a terminal status via any path."""
		current_status = self.get("workflow_state") or self.status
		previous = self.get_doc_before_save()
		prev_status = (previous.get("workflow_state") or previous.status) if previous else None
		if current_status != prev_status and current_status in terminal_lead_statuses():
			from oan_a2c.a2c_marketplace.lead_workflow import cancel_scheduled_visits_for_lead

			cancel_scheduled_visits_for_lead(self.name)

	def on_change(self):
		self._clear_number_card_cache()

	def on_trash(self):
		self._clear_number_card_cache()
		self._remove_lead_owned_records()

	def _remove_lead_owned_records(self):
		"""
		Let a lead be deleted together with the records that only exist for it.

		Runs from on_trash, which Frappe calls before its link check. The lead and
		its consent request point at each other (A2C Lead.consent_id and the consent
		request's reference_name), so neither record could go while the other still
		pointed at it. The pointers are cleared with db.set_value, which skips saving.

		A lead with a loan application is a committed record, so nothing is removed
		and the standard link check refuses the delete. Delete permission on the
		lead (System Manager / A2C Administrator) is what gates this.
		"""
		if frappe.db.exists("A2C Loan Application", {"lead_id": self.name}):
			return

		consents = frappe.get_all(
			"A2C Consent Request",
			filters={"reference_doctype": "A2C Lead", "reference_name": self.name},
			pluck="name",
		)
		if self.consent_id and self.consent_id not in consents:
			consents.append(self.consent_id)

		if consents:
			frappe.db.set_value("A2C Lead", self.name, "consent_id", None, update_modified=False)
			self.consent_id = None
			# The farmer profile outlives the lead; only its pointer to the consent goes.
			for profile in frappe.get_all(
				"A2C Farmer Profile", filters={"consent_id": ["in", consents]}, pluck="name"
			):
				frappe.db.set_value("A2C Farmer Profile", profile, "consent_id", None, update_modified=False)
			for consent in consents:
				frappe.delete_doc("A2C Consent Request", consent, ignore_permissions=True)

		for doctype in ("A2C Credit Information", "A2C Visit Schedule", "A2C Lead Audit Event"):
			for name in frappe.get_all(doctype, filters={"lead": self.name}, pluck="name"):
				frappe.delete_doc(doctype, name, ignore_permissions=True)

	def _clear_number_card_cache(self):
		"""
		Proactively invalidates Redis cache keys for all Dashboard Number Cards
		associated with the 'A2C Lead' DocType to maintain real-time aggregates.
		"""
		try:
			cards = frappe.get_all("Number Card", filters={"document_type": "A2C Lead"}, pluck="name")
			for card in cards:
				cache_key = f"number_card_data:{card}"
				frappe.cache().delete_value(cache_key)
		except Exception:
			# Fail close. Never allow cache clearance anomalies to block core lead
			# transactions — but leave a trace so silent cache drift is diagnosable.
			frappe.logger().warning(
				f"Number Card cache invalidation failed for lead {self.name}: {frappe.get_traceback(with_context=False)}"
			)

	def _enforce_external_id_uniqueness(self):
		"""
		Enforce uniqueness of external_id ONLY if it is populated.
		Allows multiple internal leads (where external_id is blank) to exist.
		"""
		if not self.external_id:
			return

		existing = frappe.db.get_value(
			"A2C Lead",
			{
				"external_id": self.external_id,
				"name": ("!=", self.name or ""),
			},
			"name",
		)
		if existing:
			frappe.throw(
				_("A lead ({0}) already exists with External Reference ID {1}.").format(
					existing, self.external_id
				),
				frappe.DuplicateEntryError,
			)

	def _enforce_phone_uniqueness(self):
		"""
		Enforce uniqueness of phone_number among active (non-terminal) leads only.

		A converted or closed lead must not block a new lead for the same farmer
		re-entering the funnel in a later season. Frappe's built-in 'unique'
		constraint is too coarse for this conditional requirement.
		"""
		if not self.phone_number:
			return

		existing = frappe.db.get_value(
			"A2C Lead",
			{
				"phone_number": self.phone_number,
				"status": ("not in", locked_statuses()),
				"name": ("!=", self.name or ""),
			},
			"name",
			for_update=True,
		)
		if existing:
			frappe.throw(
				_(
					"An active lead ({0}) already exists for phone number {1}. "
					"Duplicate leads are blocked to maintain clean funnel data."
				).format(existing, self.phone_number),
				frappe.DuplicateEntryError,
			)
