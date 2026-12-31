import functools

import frappe
from frappe import _
from frappe.core.doctype.permission_type.permission_type import get_doctype_ptype_map

from oan_a2c.a2c_marketplace.lead_status import (
	ASSIGNED_BANK_AGENT,
	ASSIGNED_DEVELOPMENT_AGENT,
	ASSIGNED_STATUSES,
	lead_statuses,
)
from oan_a2c.openagrinet_access_to_credit.doctype.a2c_consent_request.a2c_consent_request import (
	CONSENT_WITH_DATA,
)


def holds(user, doctype, ptype) -> bool:
	"""Whether the role permissions give `user` `ptype` on `doctype`.

	Reads the DocPerm rows, not frappe.has_permission: the scope hooks below call this,
	and has_permission on a bank-scoped DocType would call back into them.
	"""
	from frappe.permissions import get_role_permissions

	if user == "Administrator":
		return True
	return bool(get_role_permissions(frappe.get_meta(doctype), user=user).get(ptype))


A2C_MODULES = ("OpenAgriNet Access to Credit", "A2C Marketplace")
PERMISSION_ACTIONS = ("read", "create", "write", "delete", "report")


def permission_actions(doctype: str) -> tuple[str, ...]:
	"""The standard actions plus the custom Permission Types of `doctype`."""
	return PERMISSION_ACTIONS + tuple(get_doctype_ptype_map().get(doctype, []))


def a2c_doctypes() -> list[str]:
	"""This app's DocTypes (child tables excluded), the ones its permissions are reported on."""
	return sorted(
		frappe.get_all("DocType", filters={"module": ["in", A2C_MODULES], "istable": 0}, pluck="name")
	)


@frappe.request_cache
def role_grants() -> dict[str, frozenset[str]]:
	"""Each role's `"<DocType>:<action>"` grants over this app's DocTypes, from their DocPerm rows."""
	grants: dict[str, set[str]] = {}
	for doctype in a2c_doctypes():
		for row in frappe.get_meta(doctype).permissions:
			if row.permlevel:
				continue
			for action in permission_actions(doctype):
				if row.get(action):
					grants.setdefault(row.role, set()).add(f"{doctype}:{action}")
	return {role: frozenset(g) for role, g in grants.items()}


def grants_of(roles) -> frozenset[str]:
	"""Everything the given roles together may do on this app's DocTypes."""
	table = role_grants()
	return frozenset().union(*(table.get(r, frozenset()) for r in roles))


def bank_staff_roles() -> list[str]:
	"""Roles that work inside a bank: read A2C Participating Bank but may not delete one."""
	return [
		role
		for role, g in role_grants().items()
		if "A2C Participating Bank:read" in g and "A2C Participating Bank:delete" not in g
	]


def is_platform_admin(user=None) -> bool:
	"""True for the operators of the platform itself, who are exempt from the visibility
	rules below -- as opposed to Development Agents, who merely have no bank. Marked by
	`delete` on A2C Participating Bank, which only the platform holds."""
	return holds(user or frappe.session.user, "A2C Participating Bank", "delete")


def can_manage_all_leads(user=None) -> bool:
	"""True for whoever may write A2C Lead: platform admins and both helpdesks, who see
	and assign every lead. Agents only read the leads assigned to them, which their User
	Permission on `assigned_to` enforces (sync_lead_assignment_permission)."""
	return holds(user or frappe.session.user, "A2C Lead", "write")


def lead_worker_roles() -> list[str]:
	"""Roles that work leads without managing them: `work` on A2C Lead but not `write`."""
	return [role for role, g in role_grants().items() if "A2C Lead:work" in g and works_leads_only([role])]


def assigned_status_for(user) -> str:
	"""The lead status for being assigned to `user`: a bank's agent or a Development Agent."""
	return ASSIGNED_BANK_AGENT if get_user_bank(user) else ASSIGNED_DEVELOPMENT_AGENT


def visible_lead_statuses(user=None) -> tuple[str, ...]:
	"""The lead statuses `user` can ever have a lead in. An agent sees only their own leads,
	so never one assigned to the other kind of agent."""
	user = user or frappe.session.user
	statuses = lead_statuses()
	if not works_leads_only(frappe.get_roles(user)):
		return statuses
	other = set(ASSIGNED_STATUSES) - {assigned_status_for(user)}
	return tuple(status for status in statuses if status not in other)


def check_lead_assignee(caller, assignee) -> None:
	"""Raise unless `caller` may hand a lead to `assignee`.

	An assignee holds `work` on A2C Lead, whoever assigns. An agent also reads leads
	without writing them, and one bound to a bank must share the caller's bank, so a Bank
	Helpdesk reaches its own bank's agents and every Development Agent, and the ATI
	Helpdesk (no bank) reaches Development Agents only. Platform admins are held to the
	`work` rule alone.
	"""
	if not frappe.has_permission("A2C Lead", "work", user=assignee):
		frappe.throw(_("Leads can only be assigned to agents who work leads."), frappe.PermissionError)
	if is_platform_admin(caller):
		return
	if not works_leads_only(frappe.get_roles(assignee)):
		frappe.throw(_("Leads can only be assigned to agents who work leads."), frappe.PermissionError)
	assignee_bank = get_user_bank(assignee)
	if assignee_bank and assignee_bank != get_user_bank(caller):
		frappe.throw(
			_("You can only assign leads to Development Agents or agents of your own bank."),
			frappe.PermissionError,
		)


def get_user_farmer_profile(user=None):
	"""The A2C Farmer Profile bound to `user`, or None if the user is not a farmer.

	Read from the User Permission row (allow="A2C Farmer Profile") that
	sync_farmer_profile_permission keeps in step with the profile's `user`, the same way a
	bank binding is a User Permission on the bank. A farmer who has not completed a
	consent has an empty profile (see is_filled_profile), not none.

	Never writes, so permission hooks can call it freely. A farmer's profile is created at
	their first sign-in (auth.on_delegated_login).
	"""
	if not user:
		user = frappe.session.user
	return frappe.db.get_value("User Permission", {"user": user, "allow": "A2C Farmer Profile"}, "for_value")


def sync_farmer_profile_permission(doc, method=None):
	"""doc_events hook on A2C Farmer Profile: give the profile's `user` a User Permission on
	it (and take it from any user it was bound to before), so Frappe itself narrows what
	that farmer sees to their own profile and the records linked to it."""
	existing = frappe.get_all(
		"User Permission",
		filters={"allow": "A2C Farmer Profile", "for_value": doc.name},
		fields=["name", "user"],
	)
	for row in existing:
		if row.user != doc.user:
			frappe.delete_doc("User Permission", row.name, ignore_permissions=True, force=True)
	if doc.user and not any(row.user == doc.user for row in existing):
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": doc.user,
				"allow": "A2C Farmer Profile",
				"for_value": doc.name,
				"apply_to_all_doctypes": 1,
			}
		).insert(ignore_permissions=True)


def drop_farmer_profile_permission(doc, method=None):
	"""doc_events hook on A2C Farmer Profile: take the profile's User Permission with it."""
	for name in frappe.get_all(
		"User Permission", filters={"allow": "A2C Farmer Profile", "for_value": doc.name}, pluck="name"
	):
		frappe.delete_doc("User Permission", name, ignore_permissions=True, force=True)


def works_leads_only(roles) -> bool:
	"""True for the agents: they read A2C Lead, may not write it, and see only the leads
	assigned to them. Whoever may write leads (platform admins, helpdesks) sees all, and so
	does a Bank Admin, who only views them (views_leads_only)."""
	grants = grants_of(roles)
	return "A2C Lead:read" in grants and not (
		{"A2C Lead:write", "A2C Participating Bank:write"} & set(grants)
	)


# Working a lead: what an agent holds and a view-only Bank Admin does not.
LEAD_WORK_GRANTS = frozenset(
	f"{doctype}:{action}"
	for doctype in ("A2C Visit Schedule", "A2C Credit Information")
	for action in ("write", "create")
) | {"A2C Lead:work", "A2C Lead:reject"}


def outranks(roles, target_grants) -> bool:
	"""True if the holder of `roles` holds strictly more than `target_grants`, so may hand
	them out. A Bank Admin's agents work leads the admin only views; that is left out."""
	mine = grants_of(roles)
	if views_leads_only(roles):
		mine, target_grants = mine - LEAD_WORK_GRANTS, target_grants - LEAD_WORK_GRANTS
	return target_grants < mine


def views_leads_only(roles) -> bool:
	"""True for a Bank Admin: every lead to read, none to work (no `work` on A2C Lead)."""
	grants = grants_of(roles)
	return "A2C Lead:read" in grants and "A2C Lead:work" not in grants


def assert_can_work_lead(user=None) -> None:
	"""Refuse an action on a lead without the `work` permission on A2C Lead."""
	if not frappe.has_permission("A2C Lead", "work", user=user or frappe.session.user):
		frappe.throw(_("You can view leads but not change them."), frappe.PermissionError)


def is_lead_assignee(lead_id: str | None, user: str | None = None) -> bool:
	"""True when `user` is the lead's assigned_to user (source of truth on A2C Lead)."""
	if not lead_id:
		return False
	user = user or frappe.session.user
	assigned_to = frappe.db.get_value("A2C Lead", lead_id, "assigned_to")
	return bool(assigned_to) and assigned_to == user


def visit_schedule_actions(schedule, user: str | None = None) -> dict:
	"""Compute allowed action flags for a visit schedule from real DocPerms and Workflow.

	Helpdesk (can work the lead, not its assignee): reschedule only.
	Assigned agent (can work the lead, is lead.assigned_to): reschedule plus workflow outcomes.
	Terminal visits (states with no outgoing transition): no actions allowed.
	Cancel is system-only (Administrator workflow transition) and never exposed to users.
	"""
	from frappe.model.workflow import get_transitions

	from oan_a2c.a2c_marketplace.visit_status import (
		cancelled_visit_status,
		is_terminal_visit_status,
		status_category,
	)

	user = user or frappe.session.user
	if isinstance(schedule, dict):
		status = schedule.get("status")
		lead_id = schedule.get("lead")
		doc_name = schedule.get("name")
	else:
		status = getattr(schedule, "status", None)
		lead_id = getattr(schedule, "lead", None)
		doc_name = getattr(schedule, "name", None)

	is_terminal = is_terminal_visit_status(status)
	category = status_category(status)

	if is_terminal or not lead_id:
		return {
			"is_terminal": is_terminal,
			"status_category": category,
			"can_reschedule": False,
			"allowed_actions": [],
		}

	can_work = frappe.has_permission("A2C Lead", "work", user=user)
	can_read_lead = frappe.has_permission("A2C Lead", "read", doc=lead_id, user=user)
	can_write_schedule = frappe.has_permission("A2C Visit Schedule", "write", user=user)
	can_reschedule = bool(can_work and can_read_lead and can_write_schedule)

	allowed_actions = []
	if can_reschedule and doc_name:
		cancelled = cancelled_visit_status()
		doc = schedule if not isinstance(schedule, dict) else frappe.get_doc("A2C Visit Schedule", doc_name)
		seen = set()
		for transition in get_transitions(doc):
			next_state = transition.get("next_state")
			action = transition.get("action")
			if next_state == cancelled or not action or action in seen:
				continue
			seen.add(action)
			allowed_actions.append(
				{
					"action": action,
					"next_state": next_state,
					"category": status_category(next_state),
				}
			)

	return {
		"is_terminal": False,
		"status_category": category,
		"can_reschedule": can_reschedule,
		"allowed_actions": allowed_actions,
	}


def sync_lead_assignment_permission(doc, method=None):
	"""doc_events hook on User: bind an agent to their assigned leads by a User Permission.

	The row (allow="User", for_value=the user, applicable_for="A2C Lead") narrows the Link
	field `assigned_to` to the agent, so Frappe shows them only their own leads, and, with
	strict mode on, none of the unassigned ones. A user who may manage leads has no row and
	sees every lead. The row follows the user's roles, so it is added and removed here
	whenever they change.
	"""
	if doc.name in ("Administrator", "Guest"):
		return
	scoped = works_leads_only({r.role for r in doc.roles})
	filters = {"user": doc.name, "allow": "User", "for_value": doc.name, "applicable_for": "A2C Lead"}
	existing = frappe.db.get_value("User Permission", filters, "name")
	if scoped and not existing:
		frappe.get_doc({"doctype": "User Permission", **filters}).insert(ignore_permissions=True)
	elif existing and not scoped:
		frappe.delete_doc("User Permission", existing, ignore_permissions=True, force=True)


@frappe.request_cache
def get_user_bank(user=None):
	"""
	Returns the bank (A2C Participating Bank) bound to the user.
	Uses User Permission where allow="A2C Participating Bank".

	A bank user is always bound -- register_bank and the team invite create the User
	Permission -- so no binding means the platform side (admins, Development Agents,
	helpdesks without a bank, farmers), whom bank isolation does not narrow.
	"""
	if not user:
		user = frappe.session.user

	permissions = frappe.get_all(
		"User Permission", filters={"user": user, "allow": "A2C Participating Bank"}, fields=["for_value"]
	)

	if permissions:
		return permissions[0].for_value

	return None


def get_bank_members(bank, permission=None):
	"""Inverse of get_user_bank: users bound to `bank`, optionally narrowed to those
	holding `permission` (a (doctype, ptype) pair).

	get_user_bank answers "which bank does this user belong to?"; notifications need
	the other direction — "which users belong to this bank?". Both read the same
	source of truth: User Permission where allow="A2C Participating Bank" (here
	filtered by for_value=bank instead of by user).

	Narrowing by permission means a stale User Permission on a user who no longer works
	for a bank does not receive notifications.
	"""
	if not bank:
		return []

	users = frappe.get_all(
		"User Permission",
		filters={"allow": "A2C Participating Bank", "for_value": bank},
		pluck="user",
	)
	if permission:
		users = [u for u in users if holds(u, *permission)]
	return users


def bank_filters(user=None, base=None):
	"""
	Return a filters dict scoped to the caller's bank, for use with
	frappe.get_all / frappe.db.get_all on bank-scoped DocTypes.

	frappe.get_all bypasses permissions altogether -- the bank User Permission and the
	permission_query_conditions hooks -- so any endpoint that uses it must apply this
	helper to stay isolated. This is the single source of truth for that scoping:

	  - user with a bank -> bank filter added
	  - user with none   -> no bank filter added (sees all)

	`base` is merged first so callers can add their own filters. Supports both
	filter forms frappe.get_all accepts:
	  - dict:  bank_filters(base={"status": "Active"})  -> {..., "bank": <bank>}
	  - list:  bank_filters(base=[["status", "=", "Active"]])
	           -> [..., ["bank", "=", <bank>]]
	"""
	is_list = isinstance(base, (list, tuple))
	filters = list(base) if is_list else dict(base or {})

	if not user:
		user = frappe.session.user

	bank = get_user_bank(user)
	if not bank:
		return filters

	if is_list:
		filters.append(["bank", "=", bank])
	else:
		filters["bank"] = bank
	return filters


def bank_scoped(func=None, *, require_bank=True):
	"""Resolve the caller's bank scope, fail closed, and inject it as `bank`.

	Must be the innermost decorator (below @handle_api_errors).

	Resolution:
	  - user with a bank -> bank=<code>.
	  - user with none   -> bank=None (rejected if require_bank=True).
	"""

	def decorator(f):
		@functools.wraps(f)
		def wrapper(*args, **kwargs):
			# Never trust a client-supplied `bank`; we resolve it from the session.
			kwargs.pop("bank", None)

			bank = get_user_bank()
			if not bank and require_bank:
				# Someone who may register a bank but has not yet: point them at onboarding.
				if holds(frappe.session.user, "A2C Participating Bank", "create") and not is_platform_admin():
					frappe.throw(_("No bank is assigned to this user."), frappe.PermissionError)
				frappe.throw(_("Select a specific bank to perform this action."), frappe.PermissionError)

			return f(*args, bank=bank, **kwargs)

		return wrapper

	if func is not None:
		return decorator(func)
	return decorator


# "Self Service" marks an application a farmer raised through the B2C flow, as
# opposed to one a Development Agent raised in the CRM. Kept as one constant used
# by both the query hook and the single-doc hook below, so the two can't drift.
SELF_SERVICE = "Self Service"
AGENT_SOURCED_ONLY = f"ifnull(`application_source`, 'Agent') != '{SELF_SERVICE}'"


def loan_application_scope_query(user=None):
	if not user:
		user = frappe.session.user

	if not get_user_bank(user):
		if is_platform_admin(user):
			return ""
		# Development Agents run the agent-operated CRM pipeline; self-service
		# applications a farmer raised directly are not theirs to work. A farmer is in the
		# same position (no bank) but owns theirs: their User Permission on their profile
		# narrows `farmer_profile` to it, so the farmer's own applications are let through
		# here. It is the object-level key, not `owner`: an application an agent raised
		# *for* the farmer is owned by the agent and must stay visible to the farmer.
		# Filtered on indexed columns on the row itself -- never by materialising the set
		# of farmer users into a NOT IN, which grows with the user base.
		profile = get_user_farmer_profile(user)
		if profile:
			return f"`farmer_profile` = {frappe.db.escape(profile)}"
		# TODO: revisit this — loan application access currently depends on A2C Lead:read
		# to distinguish Development Agents/helpdesk from an unlinked farmer with no profile.
		if holds(user, "A2C Lead", "read"):
			return AGENT_SOURCED_ONLY
		return "1=0"

	# Bank users (Bank Admin, Bank Agent) DO see self-service applications, but only
	# once the workflow moves them past the draft (which is the farmer's private stage).
	from oan_a2c.a2c_marketplace.loan_workflow import draft_state

	return f"`status` != {frappe.db.escape(draft_state() or '')}"


# A product is on the marketplace only while its bank is too. A bank that is In
# Review or Suspended cannot trade, so its products -- even ones still marked
# Active -- must not be listed to, or picked by, farmers and Development Agents.
# Qualified with the outer table name so the subquery's own columns cannot shadow
# `bank`.
#
# One rule, two forms: this SQL for list queries, is_marketplace_product() for
# single-doc reads. Change both together;
# tests/test_farmer_b2c.py::TestSuspendedBankProducts.test_sql_and_python_rules_agree
# compares them over every product status x bank status.
MARKETPLACE_PRODUCT_CONDITION = (
	"`tabA2C Loan Product`.`status` = 'Active' and `tabA2C Loan Product`.`bank` in "
	"(select `name` from `tabA2C Participating Bank` where `status` = 'Active' and `a2c_enabled` = 1)"
)


def is_bank_active(bank) -> bool:
	"""True if `bank` names an A2C Participating Bank that is Active and enabled for A2C.

	Cached: this runs on every single-doc product read. Safe because a status
	change goes through doc.save or frappe.db.set_value, both of which clear the
	document cache (and again after commit or rollback); nothing in this app
	writes the bank's status with raw SQL.
	"""
	return (
		bool(bank)
		and frappe.get_cached_value("A2C Participating Bank", bank, "status") == "Active"
		and is_bank_enabled(bank)
	)


def is_bank_enabled(bank) -> bool:
	"""True if a platform admin has ticked `bank` for use through A2C."""
	return bool(frappe.get_cached_value("A2C Participating Bank", bank, "a2c_enabled"))


def assert_bank_active(bank: str | None, message: str | None = None) -> None:
	"""Block a bank-side write for a bank that isn't Active (e.g. In Review/Suspended).

	Bank binding alone (enforced by @bank_scoped) only proves the user belongs to a
	bank, not that the bank is approved to trade. A None bank is an unbound admin,
	who is exempt. Raises a PermissionError, a 403 whose
	message says the bank is not approved yet.

	Args:
		bank: A2C Participating Bank id, or None for an unbound admin.
		message: translated text naming what the caller was trying to do; "{0}" in
			it becomes the bank's current status. Defaults to the product wording.
	"""
	if not bank:
		return
	if not is_bank_enabled(bank):
		frappe.throw(_("Your bank is not enabled for A2C."), frappe.PermissionError)
	status = frappe.db.get_value("A2C Participating Bank", bank, "status")
	if status != "Active":
		template = message or _(
			"Your bank is not active yet (currently {0}). Complete onboarding to manage products."
		)
		frappe.throw(template.format(_(status or "Unknown")), frappe.PermissionError)


def is_marketplace_product(doc) -> bool:
	"""Single-doc twin of MARKETPLACE_PRODUCT_CONDITION -- keep the two in step."""
	return doc.get("status") == "Active" and is_bank_active(doc.get("bank"))


def loan_product_scope_query(user=None):
	"""permission_query_conditions for A2C Loan Product.

	Platform admins see all products across all banks and statuses (needed for
	product approvals and Desk). A bank user is narrowed to their bank by the
	User Permission and sees all statuses of their own bank. Everyone else with
	no bank binding -- farmers, Development Agents, helpdesks -- sees only
	Active products of Active banks across the marketplace.
	"""
	if not user:
		user = frappe.session.user

	if is_platform_admin(user) or get_user_bank(user):
		return ""

	return MARKETPLACE_PRODUCT_CONDITION


def bank_scope_doc(doc, user=None):
	"""
	has_permission doc hook.
	Returns True if allowed, False otherwise.
	"""
	if not user:
		user = frappe.session.user

	# Mirror of the query hooks above, for single-doc reads (get_doc, has_permission).
	if not get_user_bank(user):
		# Everyone with no bank browses products across banks, but only Active products of
		# Active banks -- platform admins included.
		if doc.doctype == "A2C Loan Product":
			return is_marketplace_product(doc)
		if is_platform_admin(user):
			return True
		# Mirror of loan_application_scope_query above: a farmer with a profile sees only
		# their own applications; a user without one needs A2C Lead:read for agent-sourced ones.
		if doc.doctype == "A2C Loan Application":
			profile = get_user_farmer_profile(user)
			if profile:
				return doc.get("farmer_profile") == profile
			# TODO: revisit this — loan application access currently depends on A2C Lead:read
			# to distinguish Development Agents/helpdesk from an unlinked farmer with no profile.
			if holds(user, "A2C Lead", "read"):
				return (doc.get("application_source") or "Agent") != SELF_SERVICE
			return False
		return True

	# A bank user reaches here bound to a bank, and which bank's documents they may open is
	# the User Permission's call. What it cannot say is the lifecycle gate: a bank user
	# cannot read an application until the workflow moves it past the draft.
	if doc.doctype == "A2C Loan Application":
		from oan_a2c.a2c_marketplace.loan_workflow import draft_state

		if doc.get("status") == draft_state():
			frappe.logger("bank_scope").info(
				f"Denied hidden loan application to bank user: user={user} {doc.doctype}={doc.name}"
			)
			return False

	return True
