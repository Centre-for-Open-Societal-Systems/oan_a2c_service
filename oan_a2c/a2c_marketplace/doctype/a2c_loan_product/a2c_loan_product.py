# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt
from oan_auth_service.api.v1.notifications import notify_users
from pydantic import ValidationError

from oan_a2c.a2c_marketplace.doctype_schemas import SingleProductSchema
from oan_a2c.a2c_marketplace.lookups import refresh_product_lookups
from oan_a2c.a2c_marketplace.permissions import get_bank_members
from oan_a2c.api.utils import FieldValidationError


class A2CLoanProduct(Document):
	def after_insert(self):
		"""Notify Bank Admins that a new (Pending Approval) product needs activation."""
		notify_users(
			get_bank_members(self.bank, permission=("A2C Loan Product", "delete")),
			subject="New loan product created",
			message=f"New loan product created: {self.product_name} ({self.bank})",
			doctype="A2C Loan Product",
			docname=self.name,
		)

	def validate(self):
		"""The one home of the product rules, for the API and Desk alike (A2C-604).

		Per-field limits come from SingleProductSchema; the rules that compare fields
		are below. Both see the whole document, so an edit that sends one end of a
		range is compared with the stored other end. A save that changes none of
		CONTENT_FIELDS (archive, approve, reject) is not checked: it must not fail on
		stored values it did not touch.
		"""
		if not self.is_new() and not any(self.has_value_changed(f) for f in self.CONTENT_FIELDS):
			return

		errors = self._field_limit_errors()
		# Max Interest Rate is optional, but a blank one is stored as 0 (Percent
		# column), so 0 means "not set" and is not compared.
		if flt(self.max_interest_rate) and flt(self.min_interest_rate) > flt(self.max_interest_rate):
			errors.setdefault(
				"min_interest_rate", self._order_message("min_interest_rate", "max_interest_rate")
			)
		if self.max_amount is not None and flt(self.min_amount) > flt(self.max_amount):
			errors.setdefault("min_amount", self._order_message("min_amount", "max_amount"))

		if errors:
			# The dialog for Desk; the field-keyed error for an API caller, which
			# handle_api_errors answers with a 400 whose details name the fields.
			frappe.msgprint(
				list(errors.values()), title=_("Invalid loan product"), indicator="red", as_list=True
			)
			raise FieldValidationError(errors=errors)

	def _field_limit_errors(self) -> dict[str, str]:
		"""SingleProductSchema's errors, keyed by field, each message led by the field label."""
		data = {field: self.get(field) for field in self.CONTENT_FIELDS}
		try:
			SingleProductSchema.model_validate(data)
		except ValidationError as exc:
			errors = {}
			for err in exc.errors():
				field = str(err["loc"][0])
				msg = err["msg"].removeprefix("Value error, ")
				errors.setdefault(field, f"{_(self.meta.get_label(field))}: {msg}")
			return errors
		return {}

	def _order_message(self, low: str, high: str) -> str:
		"""'Minimum interest rate cannot be greater than maximum interest rate.', from the labels."""
		return _("{0} cannot be greater than {1}.").format(
			_(self.meta.get_label(low)).capitalize(), _(self.meta.get_label(high)).lower()
		)

	# Content fields: the product's offer as a farmer sees it. They can be changed only
	# while the product is under review (Pending Approval) or after a rejection.
	CONTENT_FIELDS = (
		"product_name",
		"min_interest_rate",
		"max_interest_rate",
		"min_amount",
		"max_amount",
		"tenure_months",
		"description",
		"image",
	)

	def before_save(self):
		# `delete` marks who may approve a product without review (Bank Admin and up).
		is_bank_admin = frappe.has_permission("A2C Loan Product", "delete")

		if self.is_new():
			if is_bank_admin:
				self.status = "Active"
		else:
			before = self.get_doc_before_save()
			if before:
				has_content_changes = any(
					self.has_value_changed(f) and (before.get(f) or self.get(f)) for f in self.CONTENT_FIELDS
				)

				# A2C-603: these rules apply to every role, Bank Admin included. A content edit
				# never activates a product; only set_product_status does, with a reason.
				if has_content_changes:
					# 1. A live (Active) or retired (Archived) product cannot be edited.
					if before.status == "Active":
						frappe.throw(
							frappe._("Cannot edit a loan product once it is approved (Active)."),
							frappe.PermissionError,
						)
					if before.status == "Archived":
						frappe.throw(
							frappe._("Cannot edit an archived loan product."),
							frappe.PermissionError,
						)

					# 2. Editing a Rejected product resubmits it for approval (Pending Approval).
					#    A Pending Approval product stays pending.
					if before.status == "Rejected":
						self.status = "Pending Approval"

		if self.product_name:
			base_slug = frappe.scrub(self.product_name).replace("_", "-")
			candidate_slug = f"{self.bank}-{base_slug}"
			if frappe.db.exists(
				"A2C Loan Product", {"slug": candidate_slug, "name": ["!=", self.name or ""]}
			):
				frappe.throw(
					frappe._("A loan product named '{0}' already exists for your bank.").format(
						self.product_name
					),
					frappe.ValidationError,
				)
			# The slug is the product's id in links, so it is set once (set_only_once):
			# a rename keeps it. The check above still runs on a rename.
			if self.is_new():
				self.slug = candidate_slug

	def on_update(self):
		refresh_product_lookups(self)

		before = self.get_doc_before_save()
		if before:
			status_changed = before.status != self.status
			changed_fields = {}
			for f in self.CONTENT_FIELDS:
				if self.has_value_changed(f):
					old_val = before.get(f)
					new_val = self.get(f)
					if str(old_val or "") != str(new_val or ""):
						changed_fields[f] = (old_val, new_val)

			if status_changed or changed_fields:
				from oan_a2c.a2c_marketplace.doctype.a2c_loan_product_audit_event.a2c_loan_product_audit_event import (
					log_product_audit_event,
				)

				log_product_audit_event(
					product_doc=self,
					event_type="Status Changed" if status_changed else "Product Updated",
					from_status=before.status if status_changed else None,
					to_status=self.status if status_changed else None,
					reason=getattr(self, "_status_reason", None),
					changed_fields=changed_fields,
				)

			# Notify the bank team on an actual status change
			if status_changed:
				msg = f"Loan product {self.product_name} ({self.bank}) is now {self.status}"
				reason = getattr(self, "_status_reason", None)
				if reason:
					msg += f". Reason: {reason}"

				notify_users(
					get_bank_members(self.bank, permission=("A2C Participating Bank", "read")),
					subject=f"Loan product {self.product_name} is now {self.status}",
					message=msg,
					doctype="A2C Loan Product",
					docname=self.name,
				)
