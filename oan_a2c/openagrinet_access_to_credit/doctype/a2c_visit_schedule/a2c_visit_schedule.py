import frappe
from frappe import _
from frappe.model.document import Document

from oan_a2c.a2c_marketplace.lead_status import terminal_lead_statuses
from oan_a2c.a2c_marketplace.visit_status import initial_visit_status

_RESCHEDULE_FIELDS = ("visit_date", "visit_time", "administrative_area", "meeting_location", "notes")


class A2CVisitSchedule(Document):
	def validate(self):
		self.validate_lead_not_frozen()
		self.validate_reschedule()

	def validate_lead_not_frozen(self):
		if not self.is_new() or not self.lead:
			return
		lead_status = frappe.db.get_value("A2C Lead", self.lead, "status")
		if lead_status in terminal_lead_statuses():
			frappe.throw(
				_("Visit cannot be scheduled because the lead is already {0}.").format(_(lead_status)),
				frappe.ValidationError,
			)

	def validate_reschedule(self):
		"""Enforce reschedule permissions and initial-state requirement on direct saves too.

		Status transitions themselves are enforced by the `A2C Visit Schedule Workflow`.
		"""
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
