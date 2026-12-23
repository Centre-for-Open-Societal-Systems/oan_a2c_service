import frappe
from frappe import _
from frappe.model.document import Document

from oan_a2c.a2c_marketplace.lead_status import terminal_lead_statuses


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
		if not self.is_new():
			# Fetch the previous status database value
			db_status = frappe.db.get_value("A2C Visit Schedule", self.name, "status")
			if db_status in ("Missed", "Completed") and db_status != self.status:
				frappe.throw(
					_("Cannot update status of a {0} visit.").format(db_status), frappe.ValidationError
				)
