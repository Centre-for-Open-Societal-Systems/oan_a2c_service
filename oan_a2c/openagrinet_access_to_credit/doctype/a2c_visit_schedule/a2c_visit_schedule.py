import frappe
from frappe import _
from frappe.model.document import Document

from oan_a2c.a2c_marketplace.lead_status import terminal_lead_statuses
from oan_a2c.a2c_marketplace.permissions import is_lead_assignee
from oan_a2c.a2c_marketplace.visit_status import (
	cancelled_visit_status,
	is_terminal_visit_status,
	outcome_visit_statuses,
)


class A2CVisitSchedule(Document):
	def validate(self):
		self.validate_lead_not_frozen()
		self.validate_status_transition()

	def validate_lead_not_frozen(self):
		if not self.is_new() or not self.lead:
			return
		lead_status = frappe.db.get_value("A2C Lead", self.lead, "status")
		if lead_status in terminal_lead_statuses():
			frappe.throw(
				_("Visit cannot be scheduled because the lead is already {0}.").format(_(lead_status)),
				frappe.ValidationError,
			)

	def validate_status_transition(self):
		if self.is_new():
			return
		db_status = frappe.db.get_value("A2C Visit Schedule", self.name, "status")
		if db_status == self.status:
			return
		if is_terminal_visit_status(db_status):
			frappe.throw(
				_("Cannot update status of a {0} visit.").format(db_status), frappe.ValidationError
			)
		if self.status == cancelled_visit_status():
			if not self.flags.get("system_cancel"):
				frappe.throw(
					_("Visits cannot be cancelled manually."), frappe.PermissionError
				)
			return
		if self.status in outcome_visit_statuses():
			if not (
				frappe.has_permission("A2C Lead", "work", user=frappe.session.user)
				and is_lead_assignee(self.lead, frappe.session.user)
			):
				frappe.throw(
					_("Only the assigned agent can mark a visit as {0}.").format(_(self.status)),
					frappe.PermissionError,
				)
