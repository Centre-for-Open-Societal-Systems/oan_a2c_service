import frappe
from frappe import _
from frappe.model.document import Document


class A2CCreditInformation(Document):
	"""A lead's credit request: exactly one per lead (A2C-561).

	It can be added only while the lead is not yet verified, and edited until a loan
	application exists for the lead. There is no delete path for users; the row goes
	only with its lead (A2CLead._remove_lead_owned_records).

	All checks live here, so the API endpoints only set fields and insert/save. The
	lead rules run first, so a second add reports the duplicate, not a product error.
	"""

	def before_save(self):
		self._validate_lead_existence()
		if self.is_new():
			self._enforce_single_entry_per_lead()
		else:
			self._enforce_editable()
		self._validate_loan_amount()
		self._validate_loan_product()
		self._set_loan_type()
		self._populate_creator()

	def _validate_lead_existence(self):
		if not self.lead:
			frappe.throw(_("Lead is required"), frappe.MandatoryError)
		if not frappe.db.exists("A2C Lead", self.lead):
			frappe.throw(_("A2C Lead {0} does not exist").format(self.lead), frappe.DoesNotExistError)

	def _enforce_single_entry_per_lead(self):
		from oan_a2c.openagrinet_access_to_credit.doctype.a2c_lead.a2c_lead import A2CLead

		# Lock the lead row so two concurrent adds for the same lead are serialised and
		# the second one sees the first instead of both passing the existence check.
		lead_status = frappe.db.get_value("A2C Lead", self.lead, "status", for_update=True)
		if lead_status in A2CLead.VERIFIED_OR_LATER_STATUSES:
			frappe.throw(
				_("Credit information cannot be added because the lead is already {0}.").format(
					_(lead_status)
				),
				frappe.ValidationError,
			)
		if frappe.db.exists("A2C Credit Information", {"lead": self.lead}):
			frappe.throw(
				_("Credit information already exists for this lead. Edit the existing entry instead."),
				frappe.DuplicateEntryError,
			)

	def _enforce_editable(self):
		from oan_a2c.openagrinet_access_to_credit.doctype.a2c_lead.a2c_lead import A2CLead

		if self.has_value_changed("lead"):
			frappe.throw(_("Credit information cannot be moved to another lead."), frappe.ValidationError)
		if frappe.db.exists("A2C Loan Application", {"lead_id": self.lead}):
			frappe.throw(
				_("Credit information cannot be edited because a loan application exists for this lead."),
				frappe.ValidationError,
			)
		lead_status = frappe.db.get_value("A2C Lead", self.lead, "status")
		if lead_status in A2CLead.LOCKED_STATUSES:
			frappe.throw(
				_("Credit information cannot be edited because the lead is {0}.").format(_(lead_status)),
				frappe.ValidationError,
			)

	def _validate_loan_amount(self):
		try:
			amount = float(self.loan_amount or 0)
		except (ValueError, TypeError):
			frappe.throw(_("Loan Amount must be a valid number"), frappe.ValidationError)

		if amount <= 0:
			frappe.throw(_("Loan Amount must be a positive non-zero number"), frappe.ValidationError)

	def _validate_loan_product(self):
		if not self.loan_product:
			return
		product_info = frappe.db.get_value(
			"A2C Loan Product",
			self.loan_product,
			["status", "min_amount", "max_amount", "bank"],
			as_dict=True,
		)
		if not product_info:
			frappe.throw(
				_("Loan Product {0} does not exist").format(self.loan_product), frappe.DoesNotExistError
			)
		from oan_a2c.api.utils import (
			assert_amount_within_product_range,
			assert_product_active,
			assert_product_selectable,
		)

		# The bank part only when the product is being chosen: a row saved before
		# its bank was suspended must not wedge an unrelated save.
		# create_loan_application checks the bank again, so such a row can never
		# become an application.
		if self.is_new() or self.has_value_changed("loan_product"):
			assert_product_selectable(self.loan_product, product_info.status, product_info.bank)
		else:
			assert_product_active(self.loan_product, product_info.status)
		if self.loan_amount:
			assert_amount_within_product_range(
				self.loan_amount,
				min_amount=product_info.min_amount,
				max_amount=product_info.max_amount,
			)

	def _set_loan_type(self):
		# The caller may name the loan type; otherwise it is the product's Category term.
		if self.loan_product and not self.loan_type:
			self.loan_type = loan_type_from_product(self.loan_product)

	def _populate_creator(self):
		if not self.created_by:
			self.created_by = frappe.session.user


def loan_type_from_product(loan_product: str) -> str:
	"""The loan type stored on credit information: the name of the product's Category term."""
	category = frappe.db.get_value(
		"A2C Term Relationship",
		{"loan_product": loan_product, "term_type": "Category"},
		"term_category",
	)
	if not category:
		frappe.throw(
			_("Loan Product {0} has no category to derive a loan type from.").format(loan_product),
			frappe.ValidationError,
		)

	# term_category stores the taxonomy term ID; resolve to the human-readable
	# term name, which is what we store as the loan_type.
	term = frappe.db.get_value("A2C Term Category", category, "term")
	loan_type = frappe.db.get_value("A2C Term", term, "term_name") if term else None
	if not loan_type:
		frappe.throw(
			_("Could not resolve a loan type from the product's category."),
			frappe.ValidationError,
		)
	return loan_type


def sync_lead_loan_amount(doc, method=None):
	"""Denormalize this credit info's loan_amount onto its A2C Lead.

	`A2C Lead.loan_amount` is a read-only snapshot used so the leads list can
	sort/filter by amount at the DB layer (loan_amount natively lives here, on a
	linked doctype). A lead has exactly one Credit Information (enforced in
	before_save), so the lead simply mirrors its credit row; on trash we clear it.

	Best-effort: a sync failure must not fail the credit-info write.
	"""
	if not doc.lead:
		return
	try:
		value = 0 if method == "on_trash" else (doc.loan_amount or 0)
		# db_set on the Lead avoids a full doc load/validate cycle and doesn't
		# bump modified, keeping this a pure denormalization side-channel.
		frappe.db.set_value("A2C Lead", doc.lead, "loan_amount", value, update_modified=False)
	except Exception:
		frappe.logger().warning(
			f"Could not sync loan_amount to A2C Lead {doc.lead} from Credit Information {doc.name}"
		)
