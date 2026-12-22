# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class A2CTermRelationship(Document):
	def before_save(self):
		if self.loan_product and not self.bank:
			self.bank = frappe.db.get_value("A2C Loan Product", self.loan_product, "bank")
