import frappe
from frappe import _
from frappe.model.document import Document

from oan_a2c.a2c_marketplace.lead_status import terminal_lead_statuses
from oan_a2c.a2c_marketplace.permissions import is_lead_assignee
from oan_a2c.a2c_marketplace.visit_status import (
	cancelled_visit_status,
	initial_visit_status,
	is_system_visit_cancel,
	is_terminal_visit_status,
	outcome_visit_statuses,
)

_RESCHEDULE_FIELDS = ("visit_date", "visit_time", "administrative_area", "meeting_location", "notes")


class A2CVisitSchedule(Document):
	def validate(self):
		self.validate_lead_not_frozen()
		self.validate_status_transition()
		self.validate_reschedule()

	def validate_workflow(self):
		"""Bypass Workflow transition check only for trusted in-process system cancellation."""
		if is_system_visit_cancel() and self.status == cancelled_visit_status():
			return
		super().validate_workflow()

	def validate_lead_not_frozen(self):
		if not self.is_new() or not self.lead:
			return
		lead_status = frappe.db.get_value("A2C Lead", self.lead, "status", for_update=True)
		if not lead_status:
			frappe.throw(_("A2C Lead {0} not found").format(self.lead), frappe.DoesNotExistError)
		if lead_status in terminal_lead_statuses():
			frappe.throw(
				_("Visit cannot be scheduled because the lead is already {0}.").format(_(lead_status)),
				frappe.ValidationError,
			)

	def validate_status_transition(self):
		"""Enforce no manual cancellation (even Administrator) and lead permissions on outcomes."""
		if self.is_new():
			return
		db_status = frappe.db.get_value("A2C Visit Schedule", self.name, "status")
		if db_status == self.status:
			return
		if is_terminal_visit_status(db_status):
			frappe.throw(
				_("Cannot update status of a {0} visit.").format(_(db_status)),
				frappe.ValidationError,
			)
		if self.status == cancelled_visit_status():
			if not is_system_visit_cancel():
				frappe.throw(_("Visits cannot be cancelled manually."), frappe.PermissionError)
			return
		if self.status in outcome_visit_statuses():
			user = frappe.session.user
			if not (
				frappe.has_permission("A2C Lead", "work", user=user)
				and frappe.has_permission("A2C Lead", "read", doc=self.lead, user=user)
				and frappe.has_permission("A2C Visit Schedule", "write", user=user)
				and is_lead_assignee(self.lead, user)
			):
				frappe.throw(
					_("Only the assigned agent can mark a visit as {0}.").format(_(self.status)),
					frappe.PermissionError,
				)

	def validate_reschedule(self):
		"""Enforce reschedule permissions and initial-state requirement on direct saves too."""
		if self.is_new() or self.flags.get("ignore_permissions"):
			return
		if not any(self.has_value_changed(field) for field in _RESCHEDULE_FIELDS):
			return
		initial = initial_visit_status()
		db_status = frappe.db.get_value("A2C Visit Schedule", self.name, "status")
		if db_status != initial:
			frappe.throw(
				_("Only a {0} visit can be rescheduled.").format(_(initial)),
				frappe.ValidationError,
			)
		user = frappe.session.user
		if not (
			frappe.has_permission("A2C Lead", "work", user=user)
			and frappe.has_permission("A2C Lead", "read", doc=self.lead, user=user)
			and frappe.has_permission("A2C Visit Schedule", "write", user=user)
		):
			frappe.throw(
				_("You do not have permission to reschedule this visit."),
				frappe.PermissionError,
			)
