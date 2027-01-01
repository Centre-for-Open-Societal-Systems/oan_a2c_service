"""
- Enforces JWT session validation.
- Explicitly executes frappe.has_permission.
- Leverages frappe.get_list() to ensure Frappe's RBAC and User Permissions (multi-tenant
  data isolation) are dynamically applied at the database query layer.
"""

import re
import zlib
from typing import Literal

import frappe
from frappe import _
from frappe.utils import flt, get_time, getdate, sanitize_html, strip_html
from oan_auth_service.api.router import prefixed
from oan_auth_service.api.utils import (
	RequiredPhone,
	SafeDate,
	SafeEmail,
	api_doc,
	handle_api_errors,
	parse_multi_value,
	success_response,
	to_tz_aware_iso,
	validate_request,
)
from pydantic import BaseModel, Field, model_validator

from oan_a2c.a2c_marketplace import registry_agents
from oan_a2c.a2c_marketplace.administrative_area import LOCATION_LEVELS, get_ancestors, location_names
from oan_a2c.a2c_marketplace.farmer_identity import (
	find_profiles_by_fayda_id,
	get_or_create_profile_for_fayda_id,
)
from oan_a2c.a2c_marketplace.lead_status import (
	ACTIVE,
	ASSIGNED_BANK_AGENT,
	ASSIGNED_DEVELOPMENT_AGENT,
	DUPLICATE,
	REJECTED,
	VERIFIED_STATUSES,
	lead_statuses,
	terminal_lead_statuses,
)
from oan_a2c.a2c_marketplace.lead_workflow import (
	_farmer_profiles_for_lead,
	_reject_transitions_have_condition,
	can_mark_duplicate_lead,
	can_reject_lead,
	find_possible_duplicate_lead,
	log_lead_status_change,
	set_lead_status,
	visible_lead_ids,
)
from oan_a2c.a2c_marketplace.loan_workflow import LOAN_SNAPSHOT_FIELDS, terminal_states
from oan_a2c.a2c_marketplace.permissions import (
	assert_can_work_lead,
	assigned_status_for,
	bank_filters,
	can_manage_all_leads,
	get_user_bank,
	is_platform_admin,
	lead_worker_roles,
	visible_lead_statuses,
	visit_schedule_actions,
	works_leads_only,
)
from oan_a2c.a2c_marketplace.visit_status import (
	cancelled_visit_status,
	initial_visit_status,
	is_terminal_visit_status,
	outcome_visit_statuses,
)
from oan_a2c.api.auth import (
	_SYNTHETIC_USER_DOMAINS,
	account_email,
	resolve_user_emails,
	user_by_email,
	user_display_email,
)
from oan_a2c.api.utils import apply_status_transition, check_status_transition, file_download_response
from oan_a2c.api.v1 import da_services_client

route = prefixed("/api")


class GetLeadsSchema(BaseModel):
	start: int | None = Field(None, ge=0)
	page_length: int | None = Field(None, ge=1, le=100)
	search_query: str | None = Field(None, max_length=140)
	status: str | None = Field(None, max_length=140)
	lead_source: str | None = Field(None, max_length=140)
	loan_type: str | None = Field(None, max_length=140)
	assigned_to: str | None = Field(None, max_length=140)
	# Location lives on the linked A2C Farmer Profile, not on A2C Lead -- the response
	# has always carried it (see the enrichment in get_leads) but there was no way to
	# filter by it, so the leads drawer folded the value into `search_query`, which only
	# ORs over name/phone/external_id and therefore guaranteed an empty page.
	region: str | None = Field(None, max_length=140)
	woreda: str | None = Field(None, max_length=140)
	kebele: str | None = Field(None, max_length=140)
	# Narrows to the leads linked to the farmer holding this Fayda ID.
	fayda_id: str | None = Field(None, max_length=140)
	start_date: SafeDate = None
	end_date: SafeDate = None
	min_loan_amount: float | None = Field(None, ge=0, le=999999999999.0)
	max_loan_amount: float | None = Field(None, ge=0, le=999999999999.0)
	sort_by: Literal["loan_amount", "creation"] | None = None
	sort_order: Literal["asc", "desc"] | None = None

	@model_validator(mode="after")
	def validate_loan_amount_range(self):
		if self.min_loan_amount is not None and self.max_loan_amount is not None:
			if self.min_loan_amount > self.max_loan_amount:
				raise ValueError("min_loan_amount cannot be greater than max_loan_amount.")
		return self


class CreateLeadSchema(BaseModel):
	phone_number: RequiredPhone
	first_name: str | None = Field(None, max_length=140)
	last_name: str | None = Field(None, max_length=140)
	email: SafeEmail = None
	lead_source: Literal["Missed Call", "IVR", "SMS", "Agent Entry"] | None = None
	external_id: str | None = Field(None, max_length=140)
	fayda_id: str | None = Field(None, min_length=1, max_length=140)


class AddLeadCreditInfoSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	loan_type: str | None = Field(default=None, max_length=140)
	loan_amount: float = Field(..., gt=0, le=999999999999.0)
	purpose_message: str = Field(..., min_length=1, max_length=2000)
	loan_product: str = Field(..., min_length=1, max_length=140)


class UpdateLeadCreditInfoSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	credit_info_id: str = Field(..., min_length=1, max_length=140)
	loan_type: str | None = Field(default=None, max_length=140)
	loan_amount: float | None = Field(default=None, gt=0, le=999999999999.0)
	purpose_message: str | None = Field(default=None, min_length=1, max_length=2000)
	loan_product: str | None = Field(default=None, min_length=1, max_length=140)

	@model_validator(mode="after")
	def require_a_change(self):
		if all(
			value is None
			for value in (self.loan_type, self.loan_amount, self.purpose_message, self.loan_product)
		):
			raise ValueError(
				"Provide at least one of loan_product, loan_amount, purpose_message or loan_type."
			)
		return self


class LeadIDSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)


class UpdateLeadStatusSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	status: Literal["Rejected", "Duplicate"]
	reason: str | None = Field(None, max_length=2000)
	duplicate_of: str | None = Field(None, min_length=1, max_length=140)

	@model_validator(mode="after")
	def require_duplicate_of(self):
		if self.status == "Duplicate" and not (self.duplicate_of and self.duplicate_of.strip()):
			raise ValueError("duplicate_of is required when marking a lead as Duplicate.")
		return self


class GetAssignableUsersSchema(BaseModel):
	search_query: str | None = Field(None, max_length=140)
	start: int | None = Field(None, ge=0)
	page_length: int | None = Field(None, ge=1, le=100)


class GetAssignableAgentsSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	source: Literal["da", "bank_agent"] | None = None
	search_query: str | None = Field(None, max_length=140)
	start: int | None = Field(None, ge=0)
	page_length: int | None = Field(None, ge=1, le=100)


class AssignLeadSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	assigned_to: str = Field(..., min_length=1, max_length=140)
	# A registry agent: `assigned_to` is their email (bank agent) or registry ID (DA).
	agent_kind: Literal["da", "bank_agent"] | None = None
	agent_id: str | None = Field(None, max_length=140)


class AddLeadCommentSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	content: str = Field(..., min_length=1, max_length=2000)


class GetLeadTimelineSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	event_type: str | None = Field(None, max_length=140)


class ScheduleVisitSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	visit_date: str = Field(..., min_length=1, max_length=50)
	visit_time: str = Field(..., min_length=1, max_length=50)
	administrative_area: str = Field(..., min_length=1, max_length=140)
	meeting_location: str | None = Field(None, max_length=255)
	notes: str | None = Field(None, max_length=2000)


class GetVisitSchedulesSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	fayda_id: str | None = Field(None, max_length=140)
	start_date: SafeDate = None
	end_date: SafeDate = None
	status: str | None = None
	start: int | None = Field(None, ge=0)
	page_length: int | None = Field(None, ge=1, le=100)


class UpdateVisitScheduleStatusSchema(BaseModel):
	schedule_id: str = Field(..., min_length=1)
	status: str = Field(..., min_length=1, max_length=140)


def _latest_application_amounts(lead_ids: list[str]) -> dict[str, float]:
	"""Amount on each lead's latest loan application: approved once the bank sets it.

	Scoped like the loan terms in the lead timeline: an application reader gets what it may
	read, `view_loan_terms` gets the caller's bank's (every bank's for a caller bound to
	none), anyone else gets none.
	One query for all the leads.
	"""
	query = {
		"filters": {"lead_id": ["in", lead_ids], "docstatus": ["!=", 2]},
		"fields": ["lead_id", "loan_amount", "approved_amount"],
		"order_by": "creation desc, name desc",
	}
	if frappe.has_permission("A2C Loan Application", "read"):
		apps = frappe.get_list("A2C Loan Application", limit_page_length=0, **query)
	elif frappe.has_permission("A2C Lead", "view_loan_terms"):
		query["filters"] = bank_filters(base=query["filters"])
		apps = frappe.get_all("A2C Loan Application", **query)  # bank-scope-exempt: bank_filters above
	else:
		return {}

	amounts = {}
	for app in apps:
		amounts.setdefault(app["lead_id"], flt(app["approved_amount"]) or flt(app["loan_amount"]))
	return amounts


@route("/v1/leads", methods=("GET",), summary="List and search leads", tier="crm-internal")
@validate_request(GetLeadsSchema)
@handle_api_errors
@api_doc(summary="List and search leads", tags=["CRM - Leads & Field Ops"])
def get_leads(**kwargs):
	"""
	Retrieves a paginated list of A2C Leads with multi-faceted search and filter configurations.

	Security Specs:
	        - Parametrizes all inputs to prevent SQL Injection.
	"""
	start = kwargs.get("start") or 0
	page_length = kwargs.get("page_length") or 20
	search_query = kwargs.get("search_query")
	status = kwargs.get("status")
	lead_source = kwargs.get("lead_source")
	loan_type = kwargs.get("loan_type")
	assigned_to = kwargs.get("assigned_to")
	start_date = kwargs.get("start_date")
	end_date = kwargs.get("end_date")
	min_loan_amount = kwargs.get("min_loan_amount")
	max_loan_amount = kwargs.get("max_loan_amount")
	region = kwargs.get("region")
	woreda = kwargs.get("woreda")
	kebele = kwargs.get("kebele")
	fayda_id = kwargs.get("fayda_id")

	# Sorting: sort_by is Literal-constrained to safe columns (both native to
	# A2C Lead -- loan_amount is denormalized from Credit Information), so it can't
	# inject into order_by. Defaults preserve the prior "newest first" behavior.
	#
	# `name asc` tiebreaks. This query is paginated and sort_by allows loan_amount,
	# where ties are common -- without a deterministic second key the order between
	# equal rows is undefined, so paging can repeat one lead and skip another.
	sort_by = kwargs.get("sort_by") or "creation"
	sort_order = "asc" if kwargs.get("sort_order") == "asc" else "desc"
	order_by = f"{sort_by} {sort_order}, name asc"

	# 1. Enforce Role-Based Access Control
	frappe.has_permission("A2C Lead", "read", throw=True)

	# 3. Construct Filters
	filters = []

	# Apply Status Filter (single or comma-separated multi-value)
	# Note: Should we check if the status string is valid and raise a ValidationError if not?
	if status:
		valid_statuses = parse_multi_value(status, lead_statuses())
		if valid_statuses:
			filters.append(["status", "in", valid_statuses])

	# Apply Lead Source Filter (single or comma-separated multi-value)
	if lead_source:
		allowed_sources = ("Missed Call", "IVR", "SMS", "Agent Entry")
		valid_sources = parse_multi_value(lead_source, allowed_sources)
		if valid_sources:
			filters.append(["lead_source", "in", valid_sources])

	# Apply Assigned Agent Filter (single user, comma-separated users, or the literal
	# "unassigned" to return leads with no agent). User values are not constrained to an
	# allowlist here; an unknown user simply yields no matches.
	# Assignment tab filter: exactly three options, matching get_lead_summary's
	# tab_counts -- "all" (no filter), "my" (assigned to caller), "unassigned"
	# (no assignee). Any other value is ignored (treated as "all").
	if assigned_to:
		tab = str(assigned_to).strip().lower()
		if tab == "my":
			filters.append(["assigned_to", "=", frappe.session.user])
		elif tab == "unassigned":
			filters.append(["assigned_to", "in", ["", None]])
		elif tab != "all":
			filters.append(["assigned_to", "=", assigned_to])

	# Apply Creation Date Range Filter
	if start_date and end_date:
		filters.append(["creation", "between", [start_date, end_date]])
	elif start_date:
		filters.append(["creation", ">=", start_date])
	elif end_date:
		# `between` expands a date-only bound to end-of-day itself; a bare `<=` does
		# not, so it resolved to midnight and dropped everything created on the last
		# day of the range.
		filters.append(["creation", "<=", f"{end_date} 23:59:59"])

	# Apply Loan Amount / Loan Type Filter via the linked A2C Credit Information.
	# Amount range and loan_type (single or comma-separated multi-value) are intersected
	# in one subquery so a lead must satisfy all supplied credit criteria.
	valid_loan_types = []
	if loan_type:
		# loan_type is free-text (derived from product category), so accept any value.
		valid_loan_types = parse_multi_value(loan_type)

	if min_loan_amount is not None or max_loan_amount is not None or valid_loan_types:
		credit_filters = {}
		if min_loan_amount is not None and max_loan_amount is not None:
			credit_filters["loan_amount"] = ("between", [min_loan_amount, max_loan_amount])
		elif min_loan_amount is not None:
			credit_filters["loan_amount"] = (">=", min_loan_amount)
		elif max_loan_amount is not None:
			credit_filters["loan_amount"] = ("<=", max_loan_amount)

		if valid_loan_types:
			credit_filters["loan_type"] = ("in", valid_loan_types)

		matching_credit_leads = frappe.get_all(
			"A2C Credit Information", filters=credit_filters, pluck="lead", distinct=True
		)

		if matching_credit_leads:
			filters.append(["name", "in", matching_credit_leads])
		else:
			# Ensure no leads match if the credit criteria yielded no matching credit infos
			filters.append(["name", "in", ["__NONE__"]])

	# Apply Location Filter via the linked A2C Farmer Profile, which is where the
	# hierarchy actually lives -- A2C Lead has only a `farmer_profile` link. Resolved
	# to a set of profile names first, the same idiom as the credit-information filter
	# above, because Frappe's filters cannot join to a linked doctype: a
	# ["A2C Farmer Profile", "region", ...] tuple adds the table with no join
	# condition and cross-products the result instead of narrowing it.
	#
	# Levels are ANDed and prefix-matched, matching get_all_loans. A lead that has not
	# been profiled yet has no location, so it cannot satisfy a location filter.
	if region or woreda or kebele:
		profile_filters = {}
		for location_field, location_value in (("region", region), ("woreda", woreda), ("kebele", kebele)):
			if location_value:
				profile_filters[location_field] = ("like", f"{location_value}%")

		matching_profiles = frappe.get_all("A2C Farmer Profile", filters=profile_filters, pluck="name")

		if matching_profiles:
			filters.append(["farmer_profile", "in", matching_profiles])
		else:
			filters.append(["name", "in", ["__NONE__"]])

	# Farmer filter: the lead's only link to a farmer is `farmer_profile`.
	if fayda_id:
		farmer_profiles = find_profiles_by_fayda_id(fayda_id)
		filters.append(["farmer_profile", "in", farmer_profiles or ["__NONE__"]])

	# 4. Construct Search Or-Filters
	or_filters = []
	if search_query:
		# Search by Lead ID (name), Phone Number, or External ID
		search_query_param = f"%{search_query}%"
		or_filters.append(["name", "like", search_query_param])
		or_filters.append(["phone_number", "like", search_query_param])
		or_filters.append(["external_id", "like", search_query_param])

	# 5. Fetch Total Record Count (Respecting RBAC and User Permissions via get_list counted select)
	count_res = frappe.get_list(
		"A2C Lead",
		filters=filters,
		or_filters=or_filters or None,
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
	)
	total_count = count_res[0].get("count") if count_res else 0

	# 6. Fetch Paginated Records
	leads = frappe.get_list(
		"A2C Lead",
		fields=[
			"name",
			"phone_number",
			"first_name",
			"last_name",
			"external_id",
			"lead_source",
			"status",
			"assigned_to",
			"assigned_date",
			"assignee_name",
			"farmer_profile",
			"duplicate_of",
			"creation",
		],
		filters=filters,
		or_filters=or_filters or None,
		limit_start=start,
		page_length=page_length,
		order_by=order_by,
	)

	# An assigned lead carries only the User link; show that user's name, not their login id.
	assigned_users = {lead["assigned_to"] for lead in leads if lead.get("assigned_to")}
	if assigned_users:
		user_names = dict(
			frappe.get_all(  # bank-scope-exempt: User is not a bank-scoped doctype
				"User",
				filters={"name": ["in", list(assigned_users)]},
				fields=["name", "full_name"],
				as_list=True,
			)
		)
		for lead in leads:
			if lead.get("assigned_to") and not lead.get("assignee_name"):
				lead["assignee_name"] = user_names.get(lead["assigned_to"]) or None

	# Fetch linked loan_type and loan_amount from Credit Information for each lead in a single query (resolving N+1 query issue)
	terminal = set(terminal_lead_statuses())
	candidate_dups = [
		lead.get("duplicate_of")
		for lead in leads
		if lead.get("duplicate_of") and (lead.get("status") == DUPLICATE or not lead.get("assigned_to"))
	]
	readable_dups = visible_lead_ids(candidate_dups)
	has_open_candidates = any(
		lead.get("duplicate_of") in readable_dups
		and lead.get("status") != DUPLICATE
		and not lead.get("assigned_to")
		for lead in leads
	)
	reject_has_conditions = _reject_transitions_have_condition() if has_open_candidates else False
	reject_cache: dict[tuple[str | None, str | None], bool] = {}
	for lead in leads:
		lead["is_terminal"] = lead.get("status") in terminal
		dup_id = lead.get("duplicate_of")
		if dup_id and dup_id in readable_dups:
			if lead.get("status") != DUPLICATE:
				if lead.get("assigned_to"):
					lead.pop("duplicate_of", None)
				else:
					lead_doc = frappe.get_doc("A2C Lead", lead["name"])
					if not can_reject_lead(
						lead_doc, cache=reject_cache, has_conditions=reject_has_conditions
					):
						lead.pop("duplicate_of", None)
		else:
			lead.pop("duplicate_of", None)

	if leads:
		lead_names = [lead["name"] for lead in leads]
		all_credit_infos = frappe.get_all(
			"A2C Credit Information",
			filters={"lead": ["in", lead_names]},
			fields=["lead", "loan_type", "loan_amount"],
			order_by="creation desc",
		)

		latest_credit_map = {}
		for info in all_credit_infos:
			lead_name = info["lead"]
			if lead_name not in latest_credit_map:
				latest_credit_map[lead_name] = info

		for lead in leads:
			info = latest_credit_map.get(lead["name"])
			lead["loan_type"] = info.get("loan_type") if info else None
			lead["loan_amount"] = info.get("loan_amount") if info else None

		# What the loan stands at now: the latest application's amount (the bank updates
		# it), else what the farmer requested. `loan_amount` stays the requested amount,
		# which the amount filters, the sort and the credit-info form rely on.
		application_amounts = _latest_application_amounts(lead_names)
		for lead in leads:
			amount = application_amounts.get(lead["name"])
			source = "application"
			if not amount:
				amount = lead["loan_amount"]
				source = "request" if amount else None
			lead["current_loan_amount"] = amount or None
			lead["loan_amount_source"] = source

		# Fold each lead's latest visit (date + status) into the list response in a single
		# query scoped to this page's leads, instead of the frontend bulk-prefetching every
		# Visit Schedule on each render. Visit Schedule remains the source of truth (read on
		# demand here); no field is stored on the Lead and no write-back hook fires on visit
		# changes, so there is nothing to keep in sync and no staleness.
		all_visits = frappe.get_all(
			"A2C Visit Schedule",
			filters={"lead": ["in", lead_names]},
			fields=["lead", "visit_date", "status"],
			order_by="visit_date desc, visit_time desc",
		)

		latest_visit_map = {}
		for visit in all_visits:
			lead_name = visit["lead"]
			if lead_name not in latest_visit_map:
				latest_visit_map[lead_name] = visit

		for lead in leads:
			visit = latest_visit_map.get(lead["name"])
			lead["visit_date"] = visit.get("visit_date") if visit else None
			lead["schedule_status"] = visit.get("status") if visit else None

		# When the lead's status last changed: the newest "Status Changed" audit event, or the
		# creation time when it has never changed (its first status was set on creation).
		# One query for the page, like credit info and visits above.
		latest_status_change = {}
		for event in frappe.get_all(
			"A2C Lead Audit Event",
			filters={"lead": ["in", lead_names], "event_type": "Status Changed"},
			fields=["lead", "creation"],
			order_by="creation desc",
		):
			latest_status_change.setdefault(event["lead"], event["creation"])

		for lead in leads:
			lead["status_changed_at"] = latest_status_change.get(lead["name"]) or lead["creation"]

		# A2C Lead itself stores no location -- it lives on the linked farmer profile,
		# which only exists once the lead has been through basic profiling. One batched
		# query for the page (same idiom as credit info and visits above); leads with no
		# profile yet legitimately report no location rather than an empty string that
		# reads as "unknown region".
		profile_ids = list({lead["farmer_profile"] for lead in leads if lead.get("farmer_profile")})
		profile_map = {}
		if profile_ids:
			for profile in frappe.get_all(
				"A2C Farmer Profile",
				filters={"name": ["in", profile_ids]},
				fields=["name", "administrative_area", "region", "woreda", "kebele"],
			):
				profile_map[profile["name"]] = profile

		for lead in leads:
			profile = profile_map.get(lead.get("farmer_profile"))
			# The area is what the visit scheduler prefills; the names are for display and filters.
			lead["administrative_area"] = profile.get("administrative_area") if profile else None
			lead["region"] = profile.get("region") if profile else None
			lead["woreda"] = profile.get("woreda") if profile else None
			lead["kebele"] = profile.get("kebele") if profile else None

	total_pages = -(-total_count // page_length)
	has_next = start + page_length < total_count

	pagination = {
		"page": (start // page_length) + 1,
		"limit": page_length,
		"total": total_count,
		"total_pages": total_pages,
		"has_next": has_next,
	}

	return success_response(data=leads, message="Leads retrieved successfully", pagination=pagination)


@route("/v1/leads", methods=("POST",), summary="Create a lead", tier="crm-internal")
@validate_request(CreateLeadSchema)
@handle_api_errors
@api_doc(summary="Create a lead", tags=["CRM - Leads & Field Ops"])
def create_lead(**kwargs):
	"""
	Natively creates a new A2C Lead document from the A2C application interface.

	Security Specs:
	  - Enforces JWT session validation.
	  - Validates role creation permissions natively.
	  - Validates and sanitizes all input strings, including strict email formatting checks.
	"""
	frappe.has_permission("A2C Lead", "create", throw=True)

	phone_number = kwargs.get("phone_number")
	first_name = kwargs.get("first_name")
	last_name = kwargs.get("last_name")
	email = kwargs.get("email")
	lead_source = kwargs.get("lead_source", "Agent Entry")
	external_id = kwargs.get("external_id")

	# Phone uniqueness among active leads is enforced by A2CLead._enforce_phone_uniqueness
	# (which excludes locked_statuses()), raising DuplicateEntryError on insert.
	if external_id:
		frappe.db.get_value("A2C Lead", {"external_id": external_id}, "name", for_update=True)
		if frappe.db.exists("A2C Lead", {"external_id": external_id}):
			frappe.throw(
				_("Lead with external ID {0} already exists").format(external_id), frappe.DuplicateEntryError
			)

	lead = frappe.new_doc("A2C Lead")
	if kwargs.get("fayda_id"):
		lead.farmer_profile = get_or_create_profile_for_fayda_id(kwargs["fayda_id"])
	lead.phone_number = phone_number
	lead.first_name = first_name
	lead.last_name = last_name
	lead.email = email
	lead.lead_source = lead_source
	lead.external_id = external_id
	lead.status = ACTIVE
	# A lead an agent creates is theirs: assigned to the creator so it shows up as "my
	# lead" and they can take its consent. It stays Active until verification, which then
	# moves it to the assigned status. A helpdesk's stays unassigned, for it to hand out.
	# Only someone who works leads can hold one.
	if not can_manage_all_leads() and frappe.has_permission("A2C Lead", "work"):
		lead.assigned_to = frappe.session.user
		lead.assigned_date = frappe.utils.nowdate()
	lead.insert(ignore_permissions=False)

	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead.name
	audit_event.event_type = "Created"
	audit_event.event_title = "Lead Created"
	audit_event.event_description = f"Imported from {lead_source}" if lead_source else "Manually created"
	audit_event.insert()

	return success_response(
		data={
			"lead_id": lead.name,
			"lead": {
				"name": lead.name,
				"phone_number": lead.phone_number,
				"first_name": lead.first_name,
				"last_name": lead.last_name,
				"email": lead.email,
				"lead_source": lead.lead_source,
				"external_id": lead.external_id,
				"status": lead.status,
				"farmer_profile": lead.farmer_profile,
			},
		},
		message="Lead created successfully.",
	)


@route("/v1/leads/summary", methods=("GET",), summary="Get lead counts by status", tier="crm-internal")
@handle_api_errors
@api_doc(summary="Get lead counts by status", tags=["CRM - Leads & Field Ops"])
def get_lead_summary():
	"""
	Returns aggregated lead counts: total count and status-wise counts.
	Enforces JWT session validation and native role-based permissions (RBAC).
	"""
	# 1. Enforce Role-Based Access Control
	frappe.has_permission("A2C Lead", "read", throw=True)

	allowed_statuses = visible_lead_statuses()
	counts_by_status = {st: 0 for st in allowed_statuses}
	total_count = 0

	grouped = frappe.get_list(
		"A2C Lead",
		filters={"status": ["in", list(allowed_statuses)]},
		fields=["status", {"COUNT": "*", "as": "count"}],
		group_by="status",
	)
	for row in grouped:
		st = row.get("status")
		cnt = row.get("count", 0)
		if st in counts_by_status:
			counts_by_status[st] = cnt
			total_count += cnt

	# Assignment split, mirroring get_loan_summary's tab_counts: "my" = leads
	# assigned to the caller, "unassigned" = leads with no assignee.
	user = frappe.session.user
	my_res = frappe.get_list(
		"A2C Lead",
		filters={"status": ["in", list(allowed_statuses)], "assigned_to": user},
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
	)
	my_count = my_res[0].get("count") if my_res else 0

	unassigned_res = frappe.get_list(
		"A2C Lead",
		filters={"status": ["in", list(allowed_statuses)], "assigned_to": ["in", ["", None]]},
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
	)
	unassigned_count = unassigned_res[0].get("count") if unassigned_res else 0

	return success_response(
		data={
			"total": total_count,
			"by_status": counts_by_status,
			"tab_counts": {"all": total_count, "my": my_count, "unassigned": unassigned_count},
		},
		message="Lead summary retrieved successfully",
	)


@route("/v1/leads/metadata", methods=("GET",), summary="Get lead form dropdown options", tier="crm-internal")
@handle_api_errors
@api_doc(summary="Get lead form dropdown options", tags=["CRM - Leads & Field Ops"])
def get_lead_metadata():
	"""
	Returns dynamic options for dropdown fields in A2C Lead and Credit Information forms.
	Enforces JWT session validation and native role-based permissions (RBAC).
	"""
	frappe.has_permission("A2C Lead", "read", throw=True)

	# The statuses come from the lead workflow (loan states included, see lead_status.py),
	# read from its cached definition; the sources are the doctype's Select options.
	source_field = frappe.get_meta("A2C Lead").get_field("lead_source")
	data = {
		"statuses": list(visible_lead_statuses()),
		"sources": source_field.options.split("\n") if source_field else [],
	}

	return success_response(data=data, message="Lead metadata retrieved successfully")


@route(
	"/v1/leads/<lead_id>/credit-info",
	methods=("POST",),
	summary="Add credit information for a lead",
	tier="crm-internal",
)
@validate_request(AddLeadCreditInfoSchema)
@handle_api_errors
@api_doc(summary="Add credit information for a lead", tags=["CRM - Leads & Field Ops"])
def add_lead_credit_info(**kwargs):
	"""
	Creates the lead's A2C Credit Information record.

	A lead has exactly one credit entry (A2C-561): a second add is refused (edit the
	existing one with update_lead_credit_info), and so is an add once the lead is
	rejected or on a loan application.

	Security & Validation:
	  - Enforces JWT session validation.
	  - Checks user has 'read' access to the lead (agents read the leads assigned to them) and 'create' permission on A2C Credit Information.
	  - Validates and sanitizes parameters.
	"""
	lead_id = kwargs.get("lead_id")
	loan_type = kwargs.get("loan_type")
	loan_amount = kwargs.get("loan_amount")
	purpose_message = kwargs.get("purpose_message")
	loan_product = kwargs.get("loan_product")

	if purpose_message:
		purpose_message = strip_html(purpose_message)

	# Verify permissions first to prevent pre-auth resource enumeration
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
	frappe.has_permission("A2C Credit Information", "create", throw=True)

	lead_status = frappe.db.get_value("A2C Lead", lead_id, "status")
	if not lead_status:
		frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
	if lead_status in terminal_lead_statuses():
		frappe.throw(
			_("Credit information cannot be added because the lead is already {0}.").format(_(lead_status)),
			frappe.ValidationError,
		)

	# The controller checks the one-entry rule, the lead status and the product (its
	# status, its bank's status and the amount range), and derives the loan type from
	# the product when none is given.
	credit_info = frappe.new_doc("A2C Credit Information")
	credit_info.lead = lead_id
	credit_info.loan_type = loan_type
	credit_info.loan_amount = loan_amount
	credit_info.purpose_message = purpose_message
	credit_info.loan_product = loan_product
	credit_info.insert(ignore_permissions=False)

	# Insert Audit Event
	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead_id
	audit_event.event_type = "Credit Info Added"
	audit_event.event_title = "Credit Info Added"
	audit_event.event_description = _("Credit Information added: {0} for ETB {1:,.2f}.").format(
		credit_info.loan_type, float(loan_amount)
	)
	audit_event.insert()

	return success_response(
		data={"credit_info_id": credit_info.name}, message="Credit information added successfully."
	)


@route(
	"/v1/leads/<lead_id>/credit-info",
	methods=("GET",),
	summary="List credit information for a lead",
	tier="crm-internal",
)
@validate_request(LeadIDSchema)
@handle_api_errors
@api_doc(summary="List credit information for a lead", tags=["CRM - Leads & Field Ops"])
def get_lead_credit_infos(**kwargs):
	"""
	Retrieves a list of A2C Credit Information records for a specific lead.
	Enforces read permissions on A2C Credit Information and standard RBAC.
	"""
	lead_id = kwargs.get("lead_id")

	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
	frappe.has_permission("A2C Credit Information", "read", throw=True)

	results = frappe.get_list(
		"A2C Credit Information",
		fields=[
			"name",
			"loan_type",
			"loan_amount",
			"purpose_message",
			# The edit form pre-fills the product from this.
			"loan_product",
			"created_by",
			"creation",
		],
		filters={"lead": lead_id},
		order_by="creation desc",
	)

	return success_response(data=results, message="Lead credit information retrieved successfully")


@route(
	"/v1/leads/<lead_id>/credit-info/<credit_info_id>",
	methods=("PATCH",),
	summary="Edit a lead's credit information",
	tier="crm-internal",
)
@validate_request(UpdateLeadCreditInfoSchema)
@handle_api_errors
@api_doc(summary="Edit a lead's credit information", tags=["CRM - Leads & Field Ops"])
def update_lead_credit_info(**kwargs):
	"""
	Edits the lead's credit information (A2C-561: one entry per lead, edited in place,
	never deleted by the user).

	Only the supplied fields change. Changing the loan product re-derives the loan type
	unless one is given. The controller checks the product and the amount again, and
	refuses the edit once a loan application exists for the lead or the lead is
	Processed / Granted / Rejected.
	"""
	lead_id = kwargs.get("lead_id")
	credit_info_id = kwargs.get("credit_info_id")

	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
	frappe.has_permission("A2C Credit Information", "write", doc=credit_info_id, throw=True)

	lead_status = frappe.db.get_value("A2C Lead", lead_id, "status")
	if not lead_status:
		frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
	if lead_status in terminal_lead_statuses():
		frappe.throw(
			_("Credit information cannot be edited because the lead is already {0}.").format(_(lead_status)),
			frappe.ValidationError,
		)
	if frappe.db.get_value("A2C Credit Information", credit_info_id, "lead") != lead_id:
		frappe.throw(
			_("Credit Information {0} not found for lead {1}").format(credit_info_id, lead_id),
			frappe.DoesNotExistError,
		)

	credit_info = frappe.get_doc("A2C Credit Information", credit_info_id)

	# Only the fields whose value differs are set; none set means a no-op.
	changes = {}
	if kwargs.get("purpose_message") is not None:
		kwargs["purpose_message"] = strip_html(kwargs["purpose_message"])
	for field in ("loan_product", "loan_type", "loan_amount", "purpose_message"):
		value = kwargs.get(field)
		if value is not None and value != credit_info.get(field):
			changes[field] = value
	if "loan_product" in changes and "loan_type" not in changes and not kwargs.get("loan_type"):
		# Left empty, the controller derives it from the new product.
		changes["loan_type"] = None

	if not changes:
		return success_response(
			data={"credit_info_id": credit_info.name}, message="Credit information is unchanged."
		)

	credit_info.update(changes)
	credit_info.save(ignore_permissions=False)

	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead_id
	audit_event.event_type = "Credit Info Updated"
	audit_event.event_title = "Credit Info Updated"
	audit_event.event_description = _("Credit Information updated: {0} for ETB {1:,.2f}.").format(
		credit_info.loan_type, float(credit_info.loan_amount)
	)
	audit_event.insert()

	return success_response(
		data={"credit_info_id": credit_info.name}, message="Credit information updated successfully."
	)


@route(
	"/v1/leads/<lead_id>/status", methods=("PATCH",), summary="Update a lead's status", tier="crm-internal"
)
@validate_request(UpdateLeadStatusSchema)
@handle_api_errors
@api_doc(summary="Update a lead's status", tags=["CRM - Leads & Field Ops"])
def update_lead_status(**kwargs):
	"""
	Updates an A2C Lead to Rejected or Duplicate. Every other status follows the lead's
	assignment, its consent, or its loan application.
	Enforces:
	  - JWT authentication.
	  - 'reject' on A2C Lead, for a lead the caller can see (an agent: an assigned lead).
	  - The A2C Lead Workflow: a terminal lead, or one on a loan application, cannot be changed.
	  - For Duplicate: lead must be unassigned, caller must have the Mark as Duplicate
	    workflow transition, and duplicate_of must match the open active-loan lead
	    returned by find_possible_duplicate_lead.
	  - Inserts the reason as part of the status timeline event.
	"""
	lead_id = kwargs.get("lead_id")
	target_status = kwargs.get("status")
	reason = kwargs.get("reason")
	duplicate_of = (kwargs.get("duplicate_of") or "").strip() or None

	if reason:
		reason = sanitize_html(reason)

	# Enforce permissions before the existence check to prevent pre-auth resource enumeration
	frappe.has_permission("A2C Lead", "reject", doc=lead_id, throw=True)

	if not frappe.db.exists("A2C Lead", lead_id):
		frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)

	lead_doc = frappe.get_doc("A2C Lead", lead_id)
	if lead_doc.status in terminal_lead_statuses():
		frappe.throw(
			_("Lead status cannot be changed because the lead is already {0}.").format(_(lead_doc.status)),
			frappe.ValidationError,
		)

	if target_status == DUPLICATE:
		# Lock farmer profiles sorted, then leads sorted by name (including the candidate)
		# to serialize concurrent duplicate/assign/verification writes without deadlocking.
		profiles = _farmer_profiles_for_lead(lead_doc.farmer_profile, lead_doc.consent_id)
		for profile_name in profiles:
			frappe.db.get_value("A2C Farmer Profile", profile_name, "name", for_update=True)

		for lid in sorted({lead_id, duplicate_of}):
			frappe.db.get_value("A2C Lead", lid, "name", for_update=True)

		# Re-read the target lead and candidate lead under the locks before re-checking gates.
		locked_row = frappe.db.get_value(
			"A2C Lead",
			lead_id,
			["status", "assigned_to", "farmer_profile", "consent_id"],
			as_dict=True,
			for_update=True,
		)
		if not locked_row:
			frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
		if locked_row.status in terminal_lead_statuses():
			frappe.throw(
				_("Lead status cannot be changed because the lead is already {0}.").format(
					_(locked_row.status)
				),
				frappe.ValidationError,
			)
		candidate_row = frappe.db.get_value(
			"A2C Lead", duplicate_of, ["status"], as_dict=True, for_update=True
		)
		if not candidate_row or candidate_row.status in terminal_lead_statuses():
			frappe.throw(
				_("Lead {0} cannot be marked as a duplicate of {1}.").format(lead_id, duplicate_of),
				frappe.ValidationError,
			)

		lead_doc = frappe.get_doc("A2C Lead", lead_id)
		if not can_mark_duplicate_lead(lead_doc):
			frappe.throw(
				_("You are not allowed to mark lead {0} as Duplicate.").format(lead_id),
				frappe.PermissionError,
			)
		expected_dup = find_possible_duplicate_lead(
			lead_id,
			lead_doc.farmer_profile,
			lead_doc.consent_id,
			respect_permissions=True,
		)
		if not expected_dup or expected_dup != duplicate_of:
			frappe.throw(
				_("Lead {0} cannot be marked as a duplicate of {1}.").format(lead_id, duplicate_of),
				frappe.ValidationError,
			)

		# Lock the candidate's loan rows in sorted order and verify an active loan still exists.
		candidate_loans = frappe.get_all(  # bank-scope-exempt: duplicate check must lock any active loan app on candidate lead
			"A2C Loan Application",
			filters={"docstatus": ("!=", 2), "lead_id": expected_dup},
			pluck="name",
			order_by="name asc",
		)
		closed_states = set(terminal_states())
		has_locked_active_loan = False
		for loan_name in candidate_loans:
			loan_row = frappe.db.get_value(
				"A2C Loan Application", loan_name, ["docstatus", "status"], as_dict=True, for_update=True
			)
			if loan_row and loan_row.docstatus != 2 and loan_row.status not in closed_states:
				has_locked_active_loan = True
		if not has_locked_active_loan:
			frappe.throw(
				_("Lead {0} cannot be marked as a duplicate of {1}.").format(lead_id, duplicate_of),
				frappe.ValidationError,
			)

		frappe.db.set_value("A2C Lead", lead_id, "duplicate_of", expected_dup)
		set_lead_status(lead_id, DUPLICATE, reason or _("duplicate of open lead {0}").format(expected_dup))
		return success_response(
			data={"lead_id": lead_id, "new_status": DUPLICATE, "duplicate_of": expected_dup},
			message="Lead status updated successfully.",
		)

	# The permission above decides who; the workflow decides from which states, so a lead
	# on a loan application has no transition and is refused.
	set_lead_status(lead_id, REJECTED, reason)

	return success_response(
		data={"lead_id": lead_id, "new_status": REJECTED}, message="Lead status updated successfully."
	)


@route("/v1/leads/assignable-users", methods=("GET",), summary="List assignable agents", tier="crm-internal")
@validate_request(GetAssignableUsersSchema)
@handle_api_errors
@api_doc(summary="List assignable agents", tags=["CRM - Leads & Field Ops"])
def get_assignable_users(**kwargs):
	"""
	Retrieves potential lead assignees: active users of the roles that work leads.
	- Platform admins see all of them.
	- A helpdesk sees those bound to no bank (Development Agents) and those of its own bank.
	- Anyone else assigns nothing, so sees no one.
	Optionally filters by search_query (full_name, name, or email) and supports pagination.
	"""
	frappe.has_permission("A2C Lead", "read", throw=True)

	search_query = kwargs.get("search_query")
	start_idx = kwargs.get("start") or 0
	page_len = kwargs.get("page_length") or 20

	# Only whoever manages leads assigns them. They reach every agent who works leads and
	# belongs to no bank, plus the agents of their own bank; platform admins reach all.
	caller = frappe.session.user
	role_users = []
	if can_manage_all_leads(caller):
		# ignore_permissions=True is required because standard users do not have
		# permission to read/query the Has Role doctype.
		role_users = list(
			set(
				frappe.get_list(
					"Has Role",
					filters={"role": ["in", lead_worker_roles()], "parenttype": "User"},
					pluck="parent",
					ignore_permissions=True,
				)
			)
		)
		if role_users and not is_platform_admin(caller):
			banks = dict(
				frappe.get_all(
					"User Permission",
					filters={"allow": "A2C Participating Bank", "user": ["in", role_users]},
					fields=["user", "for_value"],
					as_list=True,
				)
			)
			caller_bank = get_user_bank(caller)
			role_users = [u for u in role_users if banks.get(u) in (None, caller_bank)]

	if not role_users:
		return success_response(
			data=[],
			message="Assignable users retrieved successfully",
			pagination={"start": start_idx, "page_length": page_len, "total_count": 0, "has_next": False},
		)

	# Construct DB query filters
	user_filters = {"name": ["in", list(set(role_users))], "enabled": 1}

	# If search_query is supplied, perform fuzzy matching
	or_filters = []
	if search_query:
		fuzzy = f"%{search_query}%"
		or_filters.append(["full_name", "like", fuzzy])
		or_filters.append(["email", "like", fuzzy])
		or_filters.append(["oan_login_email", "like", fuzzy])
		or_filters.append(["name", "like", fuzzy])

	# Query total count for pagination.
	# ignore_permissions=True is required because standard users lack permissions to query the system User table.
	count_res = frappe.get_list(
		"User",
		filters=user_filters,
		or_filters=or_filters or None,
		fields=[{"COUNT": "*", "as": "count"}],
		order_by="",
		ignore_permissions=True,
	)
	total_count = count_res[0].get("count") if count_res else 0

	# Query Users.
	# ignore_permissions=True is required because standard users lack permissions to query the system User table.
	users = frappe.get_list(
		"User",
		fields=["name", "email", "oan_login_email", "full_name", "username", "location"],
		filters=user_filters,
		or_filters=or_filters or None,
		order_by="full_name asc",
		limit_start=start_idx,
		page_length=page_len,
		ignore_permissions=True,
	)

	# Format response properties to match UI mockup requirements (agent_id and region)
	formatted_results = []
	for u in users:
		# Use username if populated, else mock AG-2024-XXXX using standard user name/hash
		agent_id = u.username or f"AG-2024-{zlib.adler32(u.name.encode('utf-8')) % 10000:04d}"
		# Map user's location as their region, fallback to Oromia if blank
		region = u.location or "Oromia"
		login_email = account_email(u) or ("" if u.name.endswith(_SYNTHETIC_USER_DOMAINS) else u.name)

		formatted_results.append(
			{
				"email": login_email,
				"full_name": u.full_name or u.name,
				"agent_id": agent_id,
				"region": region,
			}
		)

	has_next = (start_idx + page_len) < total_count
	# Note: This pagination shape ({start, page_length, total_count, has_next}) is intentional
	# and conforms to the API contract in openapi/openapi_v1.yaml.
	pagination = {
		"start": start_idx,
		"page_length": page_len,
		"total_count": total_count,
		"has_next": has_next,
	}

	return success_response(
		data=formatted_results, message="Assignable users retrieved successfully", pagination=pagination
	)


@route(
	"/v1/leads/assignable-agents",
	methods=("GET",),
	summary="List registry agents for a lead",
	tier="crm-internal",
)
@validate_request(GetAssignableAgentsSchema)
@handle_api_errors
@api_doc(summary="List registry agents a lead can be assigned to", tags=["CRM - Leads & Field Ops"])
def get_assignable_agents(**kwargs):
	"""
	Lists the agents of the DA registry (narrowed to the lead's kebele) and, for a bank
	login, of the Participant Registry's Staff register (the caller's bank, the lead's woreda).
	`sources` tells the client which of the two the caller may pick from.
	"""
	lead_id = kwargs["lead_id"]
	frappe.has_permission("A2C Lead", "write", doc=lead_id, throw=True)

	sources = registry_agents.caller_sources()
	source = kwargs.get("source") or sources[0]
	start_idx = kwargs.get("start") or 0
	page_len = kwargs.get("page_length") or 20

	woreda, kebele = _lead_place(lead_id)
	agents, has_next = registry_agents.list_agents(
		source,
		bank=get_user_bank(frappe.session.user),
		woreda=woreda,
		woreda_code=_lead_woreda_code(lead_id),
		kebele=kebele,
		search=kwargs.get("search_query") or "",
		start=start_idx,
		page_length=page_len,
	)
	return success_response(
		data=agents,
		message="Assignable agents retrieved successfully",
		pagination={
			"start": start_idx,
			"page_length": page_len,
			"total_count": len(agents),
			"has_next": has_next,
		},
		meta={"sources": sources, "source": source},
	)


def _lead_place(lead_id: str) -> tuple[str | None, str | None]:
	"""The woreda and kebele of the lead's farmer."""
	profile = frappe.db.get_value("A2C Lead", lead_id, "farmer_profile")
	if not profile:
		return None, None
	woreda, kebele = frappe.db.get_value("A2C Farmer Profile", profile, ["woreda", "kebele"]) or (None, None)
	return woreda, kebele


def _lead_woreda_code(lead_id: str) -> str | None:
	"""The code of the woreda of the lead's farmer, when their place is linked to the area tree."""
	profile = frappe.db.get_value("A2C Lead", lead_id, "farmer_profile")
	area = profile and frappe.db.get_value("A2C Farmer Profile", profile, "administrative_area")
	if not area:
		return None
	crumbs = get_ancestors(area)["breadcrumbs"]
	return next((c["code"] for c in crumbs if c["level_name"] == "Woreda"), None)


@route(
	"/v1/leads/<lead_id>/assignment",
	methods=("PATCH",),
	summary="Assign a lead to an agent",
	tier="crm-internal",
)
@validate_request(AssignLeadSchema)
@handle_api_errors
@api_doc(summary="Assign a lead to an agent", tags=["CRM - Leads & Field Ops"])
def assign_lead(**kwargs):
	"""
	Assigns a lead to a specified agent.
	Updates:
	  - assigned_to (User reference)
	  - assigned_date (Current system date)
	Side Effect:
	  - Appends timeline comment to track assignment log.
	"""
	lead_id = kwargs.get("lead_id")
	assigned_to = kwargs.get("assigned_to")

	# Enforce write permissions first to prevent pre-auth resource enumeration
	frappe.has_permission("A2C Lead", "write", doc=lead_id, throw=True)

	lead_status = frappe.db.get_value("A2C Lead", lead_id, "status")
	if not lead_status:
		frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
	if lead_status in terminal_lead_statuses():
		frappe.throw(
			_("Lead cannot be assigned because the lead is already {0}.").format(_(lead_status)),
			frappe.ValidationError,
		)

	agent_kind = kwargs.get("agent_kind")
	if agent_kind:
		agent_id = (
			kwargs.get("agent_id") or (assigned_to if agent_kind == registry_agents.DA else "")
		).strip()
		assignee_user = registry_agents.user_for_agent(agent_kind, agent_id, assigned_to)
		if not assignee_user:
			return _hold_for_first_sign_in(lead_id, agent_kind, agent_id, assigned_to)
	else:
		# Verify assignee is a valid enabled User (accept login email or User docname)
		assignee_user = user_by_email(assigned_to) or assigned_to
		if not frappe.db.exists("User", {"name": assignee_user, "enabled": 1}):
			frappe.throw(
				_("User '{0}' is not a valid active agent").format(assigned_to), frappe.DoesNotExistError
			)

	now_date = _apply_assignment(lead_id, assignee_user)

	return success_response(
		data={
			"lead_id": lead_id,
			"assigned_to": user_display_email(assignee_user) or assignee_user,
			"assigned_date": now_date,
		},
		message="Lead assigned successfully.",
	)


def _apply_assignment(lead_id: str, assignee_user: str, *, ignore_permissions: bool = False) -> str:
	"""Make the lead `assignee_user`'s, move a verified lead to its assigned status and log it."""
	from frappe.utils import today

	assignee_name = frappe.db.get_value("User", assignee_user, "full_name") or assignee_user
	now_date = today()

	lead_doc = frappe.get_doc("A2C Lead", lead_id)
	# A verified lead takes the assigned status; check the workflow transition before saving
	# so a denied move leaves the lead untouched.
	if not ignore_permissions and lead_doc.status in VERIFIED_STATUSES:
		check_status_transition(lead_doc, assigned_status_for(assignee_user))
	lead_doc.assigned_to = assignee_user
	lead_doc.assigned_date = now_date
	# Whoever the lead was held for is no longer waiting.
	lead_doc.assignee_kind = lead_doc.assignee_ref = lead_doc.assignee_name = None
	lead_doc.save(ignore_permissions=ignore_permissions)
	# An Active lead keeps its status until verification moves it on, and a lead on a loan
	# keeps its own.
	if lead_doc.status in VERIFIED_STATUSES:
		apply_status_transition(lead_doc, assigned_status_for(assignee_user))

	_log_assignment(lead_id, assignee_name)
	return now_date


def _log_assignment(lead_id: str, assignee_name: str) -> None:
	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead_id
	audit_event.event_type = "Assigned"
	audit_event.event_title = "Assigned to Owner"
	audit_event.event_description = _("Assigned to {0}").format(assignee_name)
	audit_event.insert(ignore_permissions=True)


def _hold_for_first_sign_in(lead_id: str, kind: str, agent_id: str, email: str):
	"""A registry agent with no A2C account yet: keep the hand-over on the lead until they first sign in.

	`assigned_to` is a link to a User, so it stays as it was; the lead carries the agent's
	registry ID (or email) and name, which `apply_pending_assignments` turns into the
	assignment at their first sign-in. Only an agent the registry lists for this lead may be
	held for, so the caller cannot name anyone else.
	"""
	agent_id = (agent_id or "").strip()
	email_key = (email or "").strip().lower()
	woreda, kebele = _lead_place(lead_id)
	listed, _has_next = registry_agents.list_agents(
		kind,
		bank=get_user_bank(frappe.session.user),
		woreda=woreda,
		woreda_code=_lead_woreda_code(lead_id),
		kebele=kebele,
		search=agent_id if kind == registry_agents.DA else email_key,
		page_length=20,
	)
	if agent_id:
		agent = next((a for a in listed if a["agent_id"] == agent_id), None)
	else:
		agent = next(
			(a for a in listed if email_key and (a.get("email") or "").strip().lower() == email_key),
			None,
		)
	if not agent:
		frappe.throw(
			_("Agent '{0}' is not listed for this lead.").format(agent_id or email), frappe.DoesNotExistError
		)

	resolved_id = (agent_id or agent.get("agent_id") or "").strip()
	frappe.db.set_value(
		"A2C Lead",
		lead_id,
		{
			"assignee_kind": kind,
			"assignee_ref": (
				resolved_id.upper() if resolved_id else ("" if kind == registry_agents.DA else email_key)
			),
			"assignee_name": agent["full_name"],
		},
	)
	# The status moves with the hand-over, not with the agent's first sign-in.
	lead_doc = frappe.get_doc("A2C Lead", lead_id)
	if lead_doc.status in VERIFIED_STATUSES:
		apply_status_transition(
			lead_doc,
			ASSIGNED_BANK_AGENT if kind == registry_agents.BANK_AGENT else ASSIGNED_DEVELOPMENT_AGENT,
		)
	_log_assignment(lead_id, agent["full_name"])
	return success_response(
		data={"lead_id": lead_id, "assigned_to": None, "pending": True, "assignee_name": agent["full_name"]},
		message="The agent has not signed in to A2C yet; the lead is theirs from their first sign-in.",
	)


def apply_pending_assignments(user: str) -> bool:
	"""On `user`'s sign-in, hand them the leads held for their registry ID (username).

	Matches both `da` and `bank_agent` holds by stripped uppercased `User.username`
	(same rule as `registry_agents.user_for_agent`).

	Returns whether any lead was handed over.
	"""
	username = (frappe.db.get_value("User", user, "username") or "").strip().upper()
	# Assigned with ignore_permissions below, so the assignee is checked here.
	if not username or not frappe.has_permission("A2C Lead", "work", user=user):
		return False
	held = frappe.get_all(
		"A2C Lead",
		filters={"assignee_kind": ["in", ["da", "bank_agent"]], "assignee_ref": username},
		pluck="name",
		ignore_permissions=True,
	)
	for lead_id in set(held):
		_apply_assignment(lead_id, user, ignore_permissions=True)
	return bool(held)


@route(
	"/v1/leads/<lead_id>/comments", methods=("POST",), summary="Add a comment to a lead", tier="crm-internal"
)
@validate_request(AddLeadCommentSchema)
@handle_api_errors
@api_doc(summary="Add a comment to a lead", tags=["CRM - Leads & Field Ops"])
def add_lead_comment(**kwargs):
	"""
	Decoupled API bridge to attach a comment or manual timeline note to a specific A2C Lead.
	Enforces JWT session validation, read access to the lead, and input validation.
	"""
	lead_id = kwargs.get("lead_id")
	content = kwargs.get("content")

	content = sanitize_html(content)

	# Verify user can reach this specific lead document
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
	assert_can_work_lead()

	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead_id
	audit_event.event_type = "Commented"
	audit_event.event_title = "Agent Note"
	audit_event.event_description = content
	audit_event.insert(ignore_permissions=False)

	return success_response(
		data={"comment_id": audit_event.name, "owner": user_display_email(frappe.session.user)},
		message="Comment added successfully.",
	)


@route(
	"/v1/leads/<lead_id>/timeline",
	methods=("GET",),
	summary="Get a lead's activity timeline",
	tier="crm-internal",
)
@validate_request(GetLeadTimelineSchema)
@handle_api_errors
@api_doc(summary="Get a lead's activity timeline", tags=["CRM - Leads & Field Ops"])
def get_lead_timeline(**kwargs):
	"""
	Retrieves the historical timeline of comments and system activities for a specific lead.
	Optionally filter by event_type (e.g., 'Commented' for manual notes only).
	Enforces JWT session validation and explicit document-level read permissions.
	"""
	lead_id = kwargs.get("lead_id")
	event_type = kwargs.get("event_type")

	# Verify user has read permissions on this specific lead document
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)

	filters = {"lead": lead_id}
	if event_type:
		filters["event_type"] = event_type

	timeline = frappe.get_list(
		"A2C Lead Audit Event",
		fields=["name", "event_type", "event_title", "event_description", "creation", "owner"],
		filters=filters,
		order_by="creation desc",
	)

	owner_map = resolve_user_emails([e.get("owner") for e in timeline if e.get("owner")])
	for event in timeline:
		if event.get("creation"):
			event["creation"] = to_tz_aware_iso(event["creation"])
		raw_owner = event.get("owner")
		if raw_owner:
			if raw_owner in owner_map:
				event["owner"] = owner_map[raw_owner]
			elif raw_owner.strip().lower().endswith(_SYNTHETIC_USER_DOMAINS):
				event["owner"] = None

	return success_response(
		data={
			"lead_id": lead_id,
			"timeline": timeline,
			"loan_application_audit": _get_lead_loan_application_audit(lead_id),
		},
		message="Lead timeline retrieved successfully",
	)


def _extract_loan_audit_status(
	event_type: str | None, event_title: str | None, description: str | None
) -> str:
	"""Derive a concise status label from a loan application audit event."""
	first_line = (description or "").splitlines()[0].strip() if description else ""
	if first_line.startswith("Reported by the bank as "):
		return first_line.removeprefix("Reported by the bank as ").strip()
	if first_line.startswith("Changed to "):
		label = first_line.removeprefix("Changed to ").strip()
		if label.endswith(")") and " (" in label:
			label = label.rsplit(" (", 1)[0].strip()
		return label
	return (event_title or event_type or "").strip()


def _loan_audit_details(apps: list[dict], events: list[dict]) -> dict[str, dict]:
	"""Per audit event: the application's loan fields, and what a bank update changed in them.

	A bank update saves them on its event; any other event shows the application as it is now.
	Empty fields are left out. `apps` must already be scoped to what the caller may see.
	"""
	app_by_name = {a["name"]: a for a in apps}
	snapshots = {
		row["name"]: frappe.parse_json(row["loan_snapshot"])
		for row in frappe.get_all(  # bank-scope-exempt: the events of applications the caller sees
			"A2C Loan Application Audit Event",
			filters={"name": ["in", [e["name"] for e in events]], "loan_snapshot": ["is", "set"]},
			fields=["name", "loan_snapshot"],
		)
	}

	details = {}
	for event in events:
		if event.get("event_type") == "Invalid":
			continue
		snapshot = snapshots.get(event["name"])
		if snapshot is None:
			app = app_by_name.get(event["loan_application"]) or {}
			snapshot = {field: app.get(field) for field in LOAN_SNAPSHOT_FIELDS}
			snapshot["requested_amount"] = snapshot["requested_amount"] or app.get("loan_amount")
		values = {field: snapshot[field] for field in LOAN_SNAPSHOT_FIELDS if snapshot.get(field)}
		if not values:
			continue
		previous = {k: v for k, v in (snapshot.get("previous") or {}).items() if k in values}
		# Only a bank update saves a snapshot, and it stores the bank's amount as
		# requested_amount. Name it for what it is.
		if event["name"] in snapshots and "requested_amount" in values:
			values["reported_amount"] = values["requested_amount"]
			if "requested_amount" in previous:
				previous["reported_amount"] = previous["requested_amount"]
		for group in (values, previous):
			if group.get("loan_reason"):
				group["loan_reason"] = _EMAIL.sub("", group["loan_reason"]).strip()
		details[event["name"]] = {**values, "previous": previous}
	return details


_EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


def _loan_audit_actors(user_ids: list[str | None]) -> dict[str, tuple[str | None, bool]]:
	"""Each user's full name (None when none is known) and whether they are a bank's user.

	An address stored as a name does not count: this view never sends an email address.
	"""
	ids = sorted({u for u in user_ids if u})
	if not ids:
		return {}
	rows = frappe.get_all(
		"User", filters={"name": ["in", ids]}, fields=["name", "full_name"], ignore_permissions=True
	)
	actors = {}
	for row in rows:
		full_name = (row.get("full_name") or "").strip()
		if "@" in full_name:
			full_name = ""
		actors[row["name"]] = (full_name or None, bool(get_user_bank(row["name"])))
	return actors


def _hide_emails(description: str | None, actor: str) -> str | None:
	"""Name the actor where saved history text carries an email address."""
	if not description:
		return description
	description = re.sub(r"(?m)^Updated by: .*$", lambda _match: f"Updated by: {actor}", description)
	return _EMAIL.sub(lambda _match: actor, description)


def _get_lead_loan_application_audit(lead_id: str) -> list[dict]:
	"""Return loan application audit events for all loan applications linked to a lead.

	The caller has been checked against the lead. A helpdesk reads that history but not the
	applications. With `view_loan_terms` on A2C Lead it also gets each event's loan terms: a
	bank's user (the Bank Helpdesk) for its own bank only, a caller bound to no bank (the ATI
	Helpdesk) for every bank. For any other such caller only what labels an event is looked up.
	"""
	fields = ["name", "external_id", "bank", "status", "stage_label"]
	can_read_applications = frappe.has_permission("A2C Loan Application", "read")
	# Read-only summary; this grants no permission on the application or on loan_snapshot.
	may_view_terms = frappe.has_permission("A2C Lead", "view_loan_terms")
	sees_loan_terms = can_read_applications or may_view_terms
	if sees_loan_terms:
		fields += [*LOAN_SNAPSHOT_FIELDS, "loan_amount"]
	if can_read_applications:
		apps = frappe.get_list("A2C Loan Application", filters={"lead_id": lead_id}, fields=fields)
	else:
		apps = frappe.get_all(  # bank-scope-exempt: bank_filters applies the caller's bank
			"A2C Loan Application", filters=bank_filters(base={"lead_id": lead_id}), fields=fields
		)
	app_by_name = {a["name"]: a for a in apps}
	distinct_app_ids = sorted({a["name"] for a in apps if a.get("name")})
	distinct_external_ids = sorted({a["external_id"] for a in apps if a.get("external_id")})
	has_mismatch = len(distinct_app_ids) > 1 or len(distinct_external_ids) > 1

	or_filters = [["lead", "=", lead_id]]
	if app_by_name:
		or_filters.append(["loan_application", "in", list(app_by_name.keys())])

	events = frappe.get_list(
		"A2C Loan Application Audit Event",
		or_filters=or_filters,
		fields=[
			"name",
			"loan_application",
			"lead",
			"external_id",
			"bank",
			"event_type",
			"event_title",
			"event_description",
			"creation",
			"owner",
		],
		order_by="creation asc",
	)
	if not events:
		return []

	bank_ids = {e.get("bank") for e in events if e.get("bank")} | {
		a.get("bank") for a in apps if a.get("bank")
	}
	bank_map = {}
	if bank_ids:
		for b in frappe.get_all(
			"A2C Participating Bank",
			filters={"name": ["in", list(bank_ids)]},
			fields=["name", "bank_code", "bank_name"],
		):
			bank_map[b["name"]] = b

	loan_details = _loan_audit_details(apps, events) if sees_loan_terms else {}
	actors = _loan_audit_actors([e.get("owner") for e in events])
	for event in events:
		app_row = app_by_name.get(event.get("loan_application"), {})
		bank_id = event.get("bank") or app_row.get("bank")
		bank_info = bank_map.get(bank_id, {}) if bank_id else {}
		event["bank"] = bank_id
		event["bank_code"] = bank_info.get("bank_code") or bank_id
		event["bank_name"] = bank_info.get("bank_name") or event["bank_code"]
		event["loan_details"] = loan_details.get(event["name"])
		event["external_id"] = app_row.get("external_id") or event.get("external_id")
		event["application_id_mismatch"] = has_mismatch
		event["lead_application_ids"] = distinct_app_ids
		event["lead_external_ids"] = distinct_external_ids
		event["application_status"] = app_row.get("stage_label") or app_row.get("status")
		event["status_label"] = _extract_loan_audit_status(
			event.get("event_type"), event.get("event_title"), event.get("event_description")
		)
		if event.get("creation"):
			event["creation"] = to_tz_aware_iso(event["creation"])
		name, is_bank_user = actors.get(event.get("owner"), (None, False))
		event["owner"] = name or (event["bank_name"] if is_bank_user else None) or _("Staff")
		event["event_description"] = _hide_emails(event.get("event_description"), event["owner"])

	return events


@route(
	"/v1/leads/<lead_id>/call-logs",
	methods=("GET",),
	summary="Get a lead's call history",
	tier="crm-internal",
)
@validate_request(LeadIDSchema)
@handle_api_errors
@api_doc(summary="Get a lead's call history", tags=["CRM - Leads & Field Ops"])
def get_lead_call_logs(**kwargs):
	"""
	Retrieves and parses the call history/event logs for a specific A2C Lead.
	Enforces JWT session validation and document-level read permissions.
	"""
	lead_id = kwargs.get("lead_id")

	# Verify user has read permissions on this specific lead document
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)

	call_notes = frappe.db.get_value("A2C Lead", lead_id, "call_notes") or ""

	parsed_logs = []
	raw_lines = [line.strip() for line in call_notes.split("\n") if line.strip()]

	for line in raw_lines:
		# A line looks like:
		# "Source: Missed Call | Ref ID: TELCO-778899 | Received: 2026-07-03 14:22:01 | Timestamp: 2026-05-27T12:00:00Z"
		# "received" is the reliable server receive time (always present); "timestamp"
		# is the caller-reported time (optional/untrusted). Both are sent to the frontend.
		parts = [p.strip() for p in line.split(" | ")]
		log_entry = {}
		for part in parts:
			if ":" in part:
				key, val = part.split(":", 1)
				log_entry[key.strip().lower().replace(" ", "_")] = val.strip()
		if log_entry:
			# Always expose both time keys so the frontend has a stable shape.
			# Fall back to the reliable server time when the reported one is absent.
			log_entry.setdefault("received", None)
			log_entry.setdefault("timestamp", log_entry.get("received"))
			# Only normalize the server-recorded time; timestamp is caller-reported
			# and may already carry timezone info — pass it through verbatim.
			if log_entry.get("received"):
				log_entry["received"] = to_tz_aware_iso(log_entry["received"])
			parsed_logs.append(log_entry)

	return success_response(
		data={"lead_id": lead_id, "call_logs": parsed_logs}, message="Lead call logs retrieved successfully"
	)


class VoiceNoteSchema(BaseModel):
	lead_id: str = Field(..., min_length=1, max_length=140)
	file_name: str = Field(..., min_length=1, max_length=255)


@route(
	"/v1/leads/<lead_id>/voice-notes/<file_name>",
	methods=("GET",),
	summary="Play a lead's voice note",
	tier="crm-internal",
)
@validate_request(VoiceNoteSchema)
@handle_api_errors
@api_doc(summary="Play a lead's voice note", tags=["CRM - Leads & Field Ops"])
def get_lead_voice_note(**kwargs):
	"""Stream a recording named in the lead's call log.

	The file is private, and /private/files/... is outside what the JWT middleware covers,
	so this is how a client reads it. Byte ranges are served: audio players seek with them.
	"""
	lead_id = kwargs.get("lead_id")
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)

	name = frappe.db.get_value(
		"File",
		{
			"file_url": f"/private/files/{kwargs.get('file_name')}",
			"attached_to_doctype": "A2C Lead",
			"attached_to_name": lead_id,
		},
	)
	if not name:
		frappe.throw(_("Voice note not found."), frappe.DoesNotExistError)

	response = file_download_response(frappe.get_doc("File", name), inline=True)
	return response.make_conditional(
		frappe.request, accept_ranges=True, complete_length=response.calculate_content_length()
	)


class RescheduleVisitSchema(BaseModel):
	schedule_id: str = Field(..., min_length=1)
	visit_date: str = Field(..., min_length=1, max_length=50)
	visit_time: str = Field(..., min_length=1, max_length=50)
	# DA Services' reschedule reasons; its field takes nothing else.
	reason: (
		Literal[
			"Farmer unavailable",
			"Weather or road access",
			"Agent schedule conflict",
			"Inputs not yet delivered",
			"Other",
		]
		| None
	) = None
	# The visit's place and notes; left as they are when not sent. A2C only: DA Services keeps its own.
	administrative_area: str | None = Field(None, min_length=1, max_length=140)
	meeting_location: str | None = Field(None, max_length=255)
	notes: str | None = Field(None, max_length=2000)


# DA Services requires both on every visit; A2C asks the user for neither.
DA_VISIT_TYPE = "Services"
DA_VISIT_DURATION_MIN = 60


def _da_visit_time(schedule) -> dict:
	"""The schedule's date and time as DA Services reads them; the time may arrive as `10:00 AM`."""
	return {
		"scheduled_date": getdate(schedule.visit_date).isoformat(),
		"scheduled_time": get_time(schedule.visit_time).strftime("%H:%M:%S"),
	}


def _da_visit_geo(area: str) -> dict:
	"""`region_code` to `kebele_code` from the path down to `area`; both sites use the same codes."""
	return {
		f"{LOCATION_LEVELS[crumb['level_name']]}_code": crumb["code"]
		for crumb in get_ancestors(area)["breadcrumbs"]
		if crumb["level_name"] in LOCATION_LEVELS
	}


def _plan_da_visit(schedule) -> str | None:
	"""Mirror a new visit to DA Services when a helpdesk handed the lead to a Development Agent.

	Returns None for any other lead, including one a DA created and so holds: that visit stays in A2C.
	"""
	lead = frappe.db.get_value(
		"A2C Lead",
		schedule.lead,
		["owner", "assigned_to", "assignee_kind", "assignee_ref", "farmer_profile"],
		as_dict=True,
	)
	da_user, profile = lead.assigned_to, lead.farmer_profile
	# A lead assigned to a DA before their first sign-in (or not yet handed over) stores the DA ID in
	# assignee_ref with assigned_to still empty; resolve the User by username when they exist.
	if not da_user and lead.assignee_kind == "da" and lead.assignee_ref:
		da_user = frappe.db.get_value("User", {"username": lead.assignee_ref}, "name")
	if (
		not da_user
		or da_user == lead.owner
		or not (
			frappe.has_permission("A2C Lead", "work", user=da_user)
			and works_leads_only(frappe.get_roles(da_user))
			and not get_user_bank(da_user)
		)
	):
		return None

	farmer = (
		frappe.db.get_value(
			"A2C Farmer Profile", profile, ["farmer_id", "first_name", "last_name"], as_dict=True
		)
		if profile
		else None
	)
	if not farmer or not farmer.farmer_id:
		frappe.throw(_("This lead has no Farmer ID, so a visit cannot be scheduled."), frappe.ValidationError)

	return da_services_client.plan(
		{
			"user": da_user,
			"farmer_id": farmer.farmer_id,
			"farmer_name": " ".join(part for part in (farmer.first_name, farmer.last_name) if part)
			or farmer.farmer_id,
			"visit_type": DA_VISIT_TYPE,
			"duration_min": DA_VISIT_DURATION_MIN,
			**_da_visit_time(schedule),
			**_da_visit_geo(schedule.administrative_area),
			"purpose": (schedule.meeting_location or "")[:140] or None,
			# A2C sends the farmer's SMS itself (oan_messaging/notify.py).
			"notify_farmer_sms": False,
		}
	)


@route("/v1/visit-schedules", methods=("POST",), summary="Schedule a field visit", tier="crm-internal")
@validate_request(ScheduleVisitSchema)
@handle_api_errors
@api_doc(summary="Schedule a field visit", tags=["CRM - Leads & Field Ops"])
def schedule_visit(**kwargs):
	"""
	Schedules a new visit for an A2C Lead.
	- Enforces JWT session validation.
	- Enforces user read access to the Lead and create permissions on the Visit Schedule.
	- Inserts a system Comment on the lead's timeline.
	"""
	lead_id = kwargs.get("lead_id")
	visit_date = kwargs.get("visit_date")
	visit_time = kwargs.get("visit_time")
	administrative_area = kwargs.get("administrative_area")
	meeting_location = kwargs.get("meeting_location")
	notes = kwargs.get("notes")

	if notes:
		notes = sanitize_html(notes)

	# Check permissions first to prevent pre-auth resource enumeration
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)
	frappe.has_permission("A2C Visit Schedule", "create", throw=True)

	lead_status = frappe.db.get_value("A2C Lead", lead_id, "status", for_update=True)
	if not lead_status:
		frappe.throw(_("A2C Lead {0} not found").format(lead_id), frappe.DoesNotExistError)
	if lead_status in terminal_lead_statuses():
		frappe.throw(
			_("Visit cannot be scheduled because the lead is already {0}.").format(_(lead_status)),
			frappe.ValidationError,
		)

	schedule = frappe.new_doc("A2C Visit Schedule")
	schedule.lead = lead_id
	schedule.visit_date = visit_date
	schedule.visit_time = visit_time
	schedule.administrative_area = administrative_area
	schedule.meeting_location = meeting_location
	schedule.notes = notes
	schedule.scheduled_by = frappe.session.user
	schedule.status = initial_visit_status()
	schedule.insert(ignore_permissions=False)

	# After the insert, so A2C's own checks run first; a refusal here rolls the insert back.
	if da_services_client.enabled():
		schedule.db_set("da_visit_id", _plan_da_visit(schedule))

	# Insert Audit Event
	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead_id
	audit_event.event_type = "Visit Scheduled"
	audit_event.event_title = "Visit Scheduled"
	audit_event.event_description = _("Visit scheduled for {0} at {1}.").format(visit_date, visit_time)
	audit_event.insert()

	return success_response(data={"schedule_id": schedule.name}, message="Visit scheduled successfully.")


@route("/v1/visit-schedules", methods=("GET",), summary="List scheduled visits", tier="crm-internal")
@validate_request(GetVisitSchedulesSchema)
@handle_api_errors
@api_doc(summary="List scheduled visits", tags=["CRM - Leads & Field Ops"])
def get_visit_schedules(**kwargs):
	"""
	Retrieves a paginated list of one lead's visit schedules; only who can read the lead
	sees them.
	- Enforces JWT session validation.
	- Enforces read permissions on A2C Visit Schedule.
	- Utilizes frappe.get_list for RBAC & user permission isolation.
	"""
	lead_id = kwargs.get("lead_id")
	fayda_id = kwargs.get("fayda_id")
	start_date = kwargs.get("start_date")
	end_date = kwargs.get("end_date")
	status = kwargs.get("status")
	start = kwargs.get("start") if kwargs.get("start") is not None else 0
	page_length = kwargs.get("page_length") if kwargs.get("page_length") is not None else 20

	frappe.has_permission("A2C Visit Schedule", "read", throw=True)
	frappe.has_permission("A2C Lead", "read", doc=lead_id, throw=True)

	filters = [["lead", "=", lead_id]]
	if fayda_id:
		farmer_leads = frappe.get_all(
			"A2C Lead",
			filters={"farmer_profile": ("in", find_profiles_by_fayda_id(fayda_id) or ["__NONE__"])},
			pluck="name",
		)
		filters.append(["lead", "in", farmer_leads or ["__NONE__"]])
	if status:
		filters.append(["status", "=", status])

	if start_date and end_date:
		filters.append(["visit_date", "between", [start_date, end_date]])
	elif start_date:
		filters.append(["visit_date", ">=", start_date])
	elif end_date:
		filters.append(["visit_date", "<=", end_date])

	count_res = frappe.get_list(
		"A2C Visit Schedule", filters=filters, fields=[{"COUNT": "*", "as": "count"}], order_by=""
	)
	total_count = count_res[0].get("count") if count_res else 0

	schedules = frappe.get_list(
		"A2C Visit Schedule",
		fields=[
			"name",
			"lead",
			"visit_date",
			"visit_time",
			"meeting_location",
			"administrative_area",
			"status",
			"scheduled_by",
			"creation",
		],
		filters=filters,
		limit_start=start,
		page_length=page_length,
		order_by="visit_date desc, visit_time desc",
	)

	scheduler_map = resolve_user_emails([s.get("scheduled_by") for s in schedules if s.get("scheduled_by")])
	# The visit stores only its area; the region..kebele names are read off the area's path.
	place_names = {}
	for schedule in schedules:
		area = schedule.get("administrative_area")
		if area not in place_names:
			place_names[area] = location_names(area) if area else dict.fromkeys(LOCATION_LEVELS.values())
		schedule.update(place_names[area])
		raw_scheduler = schedule.get("scheduled_by")
		if raw_scheduler:
			if raw_scheduler in scheduler_map:
				schedule["scheduled_by"] = scheduler_map[raw_scheduler]
			elif raw_scheduler.strip().lower().endswith(_SYNTHETIC_USER_DOMAINS):
				schedule["scheduled_by"] = None
		schedule.update(visit_schedule_actions(schedule))

	total_pages = -(-total_count // page_length)
	has_next = start + page_length < total_count

	pagination = {
		"page": (start // page_length) + 1,
		"limit": page_length,
		"total": total_count,
		"total_pages": total_pages,
		"has_next": has_next,
	}

	return success_response(
		data=schedules, message="Visit schedules retrieved successfully", pagination=pagination
	)


@route(
	"/v1/visit-schedules/<schedule_id>/status",
	methods=("PATCH",),
	summary="Update a visit's status",
	tier="crm-internal",
)
@validate_request(UpdateVisitScheduleStatusSchema)
@handle_api_errors
@api_doc(summary="Update a visit's status", tags=["CRM - Leads & Field Ops"])
def update_visit_schedule_status(**kwargs):
	"""Apply an allowed workflow outcome transition to a visit schedule.

	Cancellation is system-only (when a lead enters a terminal status).
	Terminal visits have no outgoing workflow transitions.
	"""
	from frappe.model.workflow import apply_workflow, get_transitions

	schedule_id = kwargs.get("schedule_id")
	status = kwargs.get("status")

	assert_can_work_lead()
	lead = None
	if frappe.db.exists("A2C Visit Schedule", schedule_id):
		lead = frappe.db.get_value("A2C Visit Schedule", schedule_id, "lead")

	if lead:
		frappe.has_permission("A2C Lead", "read", doc=lead, throw=True)
	else:
		frappe.has_permission("A2C Lead", "read", throw=True)
		frappe.throw(_("A2C Visit Schedule {0} not found").format(schedule_id), frappe.DoesNotExistError)

	if status == cancelled_visit_status():
		frappe.throw(_("Visits cannot be cancelled manually."), frappe.PermissionError)

	schedule = frappe.get_doc("A2C Visit Schedule", schedule_id)
	schedule.check_permission("write")

	if is_terminal_visit_status(schedule.status):
		frappe.throw(
			_("Cannot update status of a {0} visit.").format(schedule.status),
			frappe.ValidationError,
		)

	if status not in outcome_visit_statuses():
		frappe.throw(_("Invalid visit status '{0}'.").format(status), frappe.ValidationError)

	transition = next(
		(t for t in get_transitions(schedule) if t.get("next_state") == status),
		None,
	)
	if not transition:
		frappe.throw(
			_("Only the assigned agent can mark a visit as {0}.").format(_(status)),
			frappe.PermissionError,
		)

	apply_workflow(schedule, transition["action"])

	return success_response(
		data={"schedule_id": schedule_id, "new_status": status},
		message="Visit schedule status updated successfully.",
	)


@route(
	"/v1/visit-schedules/<schedule_id>/reschedule",
	methods=("POST",),
	summary="Move a visit to a new time",
	tier="crm-internal",
)
@validate_request(RescheduleVisitSchema)
@handle_api_errors
@api_doc(summary="Move a visit to a new time", tags=["CRM - Leads & Field Ops"])
def reschedule_visit(**kwargs):
	"""Move an open visit to a new date and time. The schedule id stays the same.

	`administrative_area`, `meeting_location` and `notes` may be changed along with it.
	"""
	schedule_id = kwargs.get("schedule_id")

	assert_can_work_lead()
	frappe.has_permission("A2C Lead", "read", throw=True)
	lead = frappe.db.get_value("A2C Visit Schedule", schedule_id, "lead")
	if not lead:
		frappe.throw(_("A2C Visit Schedule {0} not found").format(schedule_id), frappe.DoesNotExistError)
	frappe.has_permission("A2C Lead", "read", doc=lead, throw=True)

	schedule = frappe.get_doc("A2C Visit Schedule", schedule_id)
	schedule.check_permission("write")
	if schedule.status != initial_visit_status():
		frappe.throw(
			_("Only a {0} visit can be rescheduled.").format(_(initial_visit_status())),
			frappe.ValidationError,
		)

	schedule.visit_date = kwargs.get("visit_date")
	schedule.visit_time = kwargs.get("visit_time")
	for field in ("administrative_area", "meeting_location", "notes"):
		value = kwargs.get(field)
		if value is not None:
			schedule.set(field, sanitize_html(value) if field == "notes" else value)
	schedule.save()

	if schedule.da_visit_id and da_services_client.enabled():
		schedule.db_set(
			"da_visit_id",
			da_services_client.reschedule(
				schedule.da_visit_id,
				**_da_visit_time(schedule),
				reason=kwargs.get("reason"),
			),
		)

	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead
	audit_event.event_type = "Visit Rescheduled"
	audit_event.event_title = "Visit Rescheduled"
	audit_event.event_description = _("Visit moved to {0} at {1}.").format(
		schedule.visit_date, schedule.visit_time
	)
	audit_event.insert()

	return success_response(data={"schedule_id": schedule.name}, message="Visit rescheduled successfully.")
