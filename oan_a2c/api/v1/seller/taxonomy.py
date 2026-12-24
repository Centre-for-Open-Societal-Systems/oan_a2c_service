import frappe
from frappe import _
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import api_doc, handle_api_errors, success_response, validate_request
from pydantic import BaseModel, Field

route = prefixed("/api")


class SetTermsSchema(BaseModel):
	product_id: str = Field(..., min_length=1, max_length=140)
	term_ids: list[str]


class SetAttributesSchema(BaseModel):
	product_id: str = Field(..., min_length=1, max_length=140)
	attributes: dict[str, list[str]]


class CreateCategorySchema(BaseModel):
	term_name: str = Field(..., min_length=1, max_length=140)
	description: str | None = Field(None, max_length=2000)
	parent_category: str | None = Field(None, max_length=140)


class CreateTagSchema(BaseModel):
	term_name: str = Field(..., min_length=1, max_length=140)
	description: str | None = Field(None, max_length=2000)


class CreateTermSchema(BaseModel):
	term_name: str = Field(..., min_length=1, max_length=140)


# A2C-570: every product needs a Loan Type (a category), on create and on edit.
LOAN_TYPE_REQUIRED = "Loan Type is required: give at least one category id."

# term_type on A2C Term Relationship -> (term doctype, link field on the relationship)
_PRODUCT_TERM_TYPES = {
	"Category": ("A2C Term Category", "term_category"),
	"Tag": ("A2C Term Tag", "term_tag"),
}


def assert_terms_exist(term_type: str, term_ids) -> None:
	"""Throw a ValidationError naming the first category/tag id that does not exist (1 query)."""
	term_ids = list(term_ids)
	if not term_ids:
		return
	doctype, _field = _PRODUCT_TERM_TYPES[term_type]
	valid_ids = set(frappe.get_all(doctype, filters={"name": ["in", term_ids]}, pluck="name"))
	missing = [term_id for term_id in term_ids if term_id not in valid_ids]
	if not missing:
		return
	if term_type == "Category":
		frappe.throw(_("Category '{0}' does not exist.").format(missing[0]), frappe.ValidationError)
	frappe.throw(_("Tag '{0}' does not exist.").format(missing[0]), frappe.ValidationError)


def add_product_terms(product_id: str, bank: str, term_type: str, term_ids) -> None:
	"""Link categories or tags to a product. The ids must already be validated."""
	_doctype, field = _PRODUCT_TERM_TYPES[term_type]
	for term_id in term_ids:
		rel = frappe.new_doc("A2C Term Relationship")
		rel.loan_product = product_id
		rel.term_type = term_type
		rel.set(field, term_id)
		rel.bank = bank
		rel.insert(ignore_permissions=False)


@route(
	"/v1/taxonomy/categories",
	methods=("GET",),
	summary="List marketplace categories",
	tier="authenticated-core",
)
@handle_api_errors
@api_doc(summary="List marketplace categories", tags=["Bank Cataloging"])
def get_categories():
	categories = frappe.get_all("A2C Term Category", fields=["name as term_id", "parent_category"])
	for cat in categories:
		term = frappe.get_value("A2C Term Category", cat.term_id, "term")
		cat.term_name = frappe.get_value("A2C Term", term, "term_name") if term else cat.term_id
	return success_response(data={"categories": categories})


@route("/v1/taxonomy/tags", methods=("GET",), summary="List marketplace tags", tier="authenticated-core")
@handle_api_errors
@api_doc(summary="List marketplace tags", tags=["Bank Cataloging"])
def get_tags():
	tags = frappe.get_all("A2C Term Tag", fields=["name as term_id"])
	for tag in tags:
		term = frappe.get_value("A2C Term Tag", tag.term_id, "term")
		tag.term_name = frappe.get_value("A2C Term", term, "term_name") if term else tag.term_id
	return success_response(data={"tags": tags})


@route(
	"/v1/taxonomy/attributes",
	methods=("GET",),
	summary="List marketplace attributes",
	tier="authenticated-core",
)
@handle_api_errors
@api_doc(summary="List marketplace attributes", tags=["Bank Cataloging"])
def get_attributes():
	claimed = frappe.get_all("A2C Term Category", pluck="term") + frappe.get_all("A2C Term Tag", pluck="term")
	filters = [["name", "not in", claimed]] if claimed else []
	terms = frappe.get_all("A2C Term", filters=filters, fields=["name as term_id", "term_name", "slug"])
	return success_response(data={"attributes": terms})


@route(
	"/v1/banks/me/products/<product_id>/categories",
	methods=("PUT",),
	summary="Set a product's categories",
	tier="bank-partner-standard",
)
@validate_request(SetTermsSchema)
@handle_api_errors
@api_doc(summary="Set a product's categories", tags=["Bank Cataloging"])
def set_product_categories(product_id: str, term_ids: list):
	if not frappe.has_permission("A2C Loan Product", "write", product_id):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	target_ids = set(term_ids)
	if not target_ids:
		frappe.throw(_(LOAN_TYPE_REQUIRED), frappe.ValidationError)
	assert_terms_exist("Category", target_ids)

	product = frappe.get_doc("A2C Loan Product", product_id)

	# Fetch existing category relationships for this product (1 query).
	# get_list applies the A2C Term Relationship bank scope; product_id is already
	# write-authorized above.
	existing_rels = frappe.get_list(
		"A2C Term Relationship",
		filters={"loan_product": product_id, "term_type": "Category"},
		fields=["name", "term_category"],
	)

	existing_map = {rel.term_category: rel.name for rel in existing_rels}
	existing_ids = set(existing_map.keys())

	to_delete = existing_ids - target_ids
	to_insert = target_ids - existing_ids

	# Delete only removed categories (1 query)
	if to_delete:
		names_to_delete = [existing_map[cat] for cat in to_delete]
		frappe.db.delete("A2C Term Relationship", {"name": ["in", names_to_delete]})

	add_product_terms(product_id, product.bank, "Category", to_insert)

	return success_response(data={"message": _("Categories updated")})


@route(
	"/v1/banks/me/products/<product_id>/tags",
	methods=("PUT",),
	summary="Set a product's tags",
	tier="bank-partner-standard",
)
@validate_request(SetTermsSchema)
@handle_api_errors
@api_doc(summary="Set a product's tags", tags=["Bank Cataloging"])
def set_product_tags(product_id: str, term_ids: list):
	if not frappe.has_permission("A2C Loan Product", "write", product_id):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	target_ids = set(term_ids)
	assert_terms_exist("Tag", target_ids)

	product = frappe.get_doc("A2C Loan Product", product_id)

	# Fetch existing tag relationships for this product (1 query).
	# get_list applies the bank scope; product_id is already write-authorized above.
	existing_rels = frappe.get_list(
		"A2C Term Relationship",
		filters={"loan_product": product_id, "term_type": "Tag"},
		fields=["name", "term_tag"],
	)

	existing_map = {rel.term_tag: rel.name for rel in existing_rels}
	existing_ids = set(existing_map.keys())

	to_delete = existing_ids - target_ids
	to_insert = target_ids - existing_ids

	# Delete only removed tags (1 query)
	if to_delete:
		names_to_delete = [existing_map[tag] for tag in to_delete]
		frappe.db.delete("A2C Term Relationship", {"name": ["in", names_to_delete]})

	add_product_terms(product_id, product.bank, "Tag", to_insert)

	return success_response(data={"message": _("Tags updated")})


@route(
	"/v1/banks/me/products/<product_id>/attributes",
	methods=("PUT",),
	summary="Set a product's attributes",
	tier="bank-partner-standard",
)
@validate_request(SetAttributesSchema)
@handle_api_errors
@api_doc(summary="Set a product's attributes", tags=["Bank Cataloging"])
def set_product_attributes(product_id: str, attributes: dict):
	if not frappe.has_permission("A2C Loan Product", "write", product_id):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	target_pairs = set()
	all_term_ids = set()

	for taxonomy, term_ids in attributes.items():
		for term_id in term_ids:
			target_pairs.add((taxonomy, term_id))
			all_term_ids.add(term_id)

	# Bulk validate all term IDs in 1 query
	if all_term_ids:
		valid_term_ids = set(
			frappe.get_all("A2C Term", filters={"name": ["in", list(all_term_ids)]}, pluck="name")
		)
		missing = all_term_ids - valid_term_ids
		if missing:
			frappe.throw(_("Term '{0}' does not exist.").format(next(iter(missing))), frappe.ValidationError)

	product = frappe.get_doc("A2C Loan Product", product_id)

	# Fetch existing attribute lookups (1 query)
	# bank-scope-exempt — product_id already bank-validated by has_permission("A2C Loan Product", "write") above
	existing_lookups = frappe.get_all(
		"A2C Loan Product Attribute Lookup",
		filters={"loan_product": product_id},
		fields=["name", "taxonomy", "term_id"],
	)

	existing_map = {(l.taxonomy, l.term_id): l.name for l in existing_lookups}
	existing_pairs = set(existing_map.keys())

	to_delete = existing_pairs - target_pairs
	to_insert = target_pairs - existing_pairs

	# Delete only removed attribute lookups (1 query)
	if to_delete:
		names_to_delete = [existing_map[pair] for pair in to_delete]
		frappe.db.delete("A2C Loan Product Attribute Lookup", {"name": ["in", names_to_delete]})

	# Insert only newly added attribute lookups
	for taxonomy, term_id in to_insert:
		lookup = frappe.new_doc("A2C Loan Product Attribute Lookup")
		lookup.loan_product = product_id
		lookup.bank = product.bank
		lookup.taxonomy = taxonomy
		lookup.term_id = term_id
		lookup.accepting = 1
		lookup.insert(ignore_permissions=True)

	return success_response(data={"message": _("Attributes updated")})


def _get_or_create_term(term_name: str) -> str:
	from oan_a2c.a2c_marketplace.taxonomy import get_unique_term_id

	term_id = get_unique_term_id(term_name)
	if not frappe.db.exists("A2C Term", term_id):
		if not frappe.has_permission("A2C Term", "create"):
			frappe.throw(_("Not permitted to create A2C Term"), frappe.PermissionError)
		term = frappe.get_doc(
			{
				"doctype": "A2C Term",
				"term_id": term_id,
				"term_name": term_name,
				"slug": term_id,
			}
		)
		term.insert(ignore_permissions=True)
	return term_id


@route(
	"/v1/admin/taxonomy/categories",
	methods=("POST",),
	summary="Create a marketplace category",
	tier="crm-internal",
)
@validate_request(CreateCategorySchema)
@handle_api_errors
@api_doc(summary="Create a marketplace category", tags=["Bank Cataloging"])
def create_category(term_name: str, description: str | None = None, parent_category: str | None = None):
	if not frappe.has_permission("A2C Term Category", "create"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	term_id = _get_or_create_term(term_name)

	if frappe.db.exists("A2C Term Category", term_id):
		frappe.throw(_("Category '{0}' already exists.").format(term_name), frappe.DuplicateEntryError)

	cat = frappe.get_doc(
		{
			"doctype": "A2C Term Category",
			"term": term_id,
			"description": description,
			"parent_category": parent_category,
		}
	)
	cat.insert(ignore_permissions=True)

	return success_response(data={"message": _("Category created"), "term_id": term_id})


@route("/v1/admin/taxonomy/tags", methods=("POST",), summary="Create a marketplace tag", tier="crm-internal")
@validate_request(CreateTagSchema)
@handle_api_errors
@api_doc(summary="Create a marketplace tag", tags=["Bank Cataloging"])
def create_tag(term_name: str, description: str | None = None):
	if not frappe.has_permission("A2C Term Tag", "create"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	term_id = _get_or_create_term(term_name)

	if frappe.db.exists("A2C Term Tag", term_id):
		frappe.throw(_("Tag '{0}' already exists.").format(term_name), frappe.DuplicateEntryError)

	tag = frappe.get_doc({"doctype": "A2C Term Tag", "term": term_id, "description": description})
	tag.insert(ignore_permissions=True)

	return success_response(data={"message": _("Tag created"), "term_id": term_id})


@route(
	"/v1/admin/taxonomy/attribute-terms",
	methods=("POST",),
	summary="Create a product attribute term",
	tier="crm-internal",
)
@validate_request(CreateTermSchema)
@handle_api_errors
@api_doc(summary="Create a product attribute term", tags=["Bank Cataloging"])
def create_attribute_term(term_name: str):
	if not frappe.has_permission("A2C Term", "create"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	term_id = _get_or_create_term(term_name)
	return success_response(data={"message": _("Attribute term ready"), "term_id": term_id})
