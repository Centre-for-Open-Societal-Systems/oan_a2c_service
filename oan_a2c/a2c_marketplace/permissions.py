import functools

import frappe
from frappe import _

from oan_a2c.a2c_marketplace.lead_status import ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT
from oan_a2c.openagrinet_access_to_credit.doctype.a2c_consent_request.a2c_consent_request import (
	CONSENT_WITH_DATA,
)


class BankNotOnboarded(frappe.PermissionError):
	"""Raised when a bank-bound user has no A2C Participating Bank binding yet.

	Subclasses PermissionError so it still fails closed everywhere a plain
	PermissionError would (and stays a 403). This is the "role but no org registered"
	case, NOT a cross-bank access attempt.
	"""


class BankNotActive(frappe.PermissionError):
	"""Raised when a bank is registered but not yet Active (In Review/Suspended).

	Subclasses PermissionError so it still fails closed as a 403. This is the
	"registered but not approved to trade" case, distinct from BankNotOnboarded
	(no bank binding at all).
	"""


class NotOwnFaydaId(frappe.PermissionError):
	"""Raised when a farmer names a Fayda ID that is not their own (A2C-563).

	Also raised when the ID is not in the registry, so the answer never tells the
	caller whether someone else exists.
	"""


class ProfileNotEditable(frappe.PermissionError):
	"""Raised when a user tries to edit their My Profile, which is read-only (A2C-598).

	Bank staff details come from the account and bank records; Farmer and Development
	Agent profiles come from outside oan_a2c.
	"""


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
			for action in PERMISSION_ACTIONS:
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
	and assign every lead. Agents only read the leads assigned to them."""
	return holds(user or frappe.session.user, "A2C Lead", "write")


def lead_worker_roles() -> list[str]:
	"""Roles that work leads without managing them: read A2C Lead but may not write it."""
	return [role for role, g in role_grants().items() if "A2C Lead:read" in g and "A2C Lead:write" not in g]


def assigned_status_for(user) -> str:
	"""The lead status for being assigned to `user`: a bank's agent or a Development Agent."""
	return ASSIGNED_BANK_AGENT if get_user_bank(user) else ASSIGNED_DEVELOPMENT_AGENT


def check_lead_assignee(caller, assignee) -> None:
	"""Raise unless `caller` may hand a lead to `assignee`.

	An assignee works leads (reads them without writing them). One bound to a bank must
	share the caller's bank, so a Bank Helpdesk reaches its own bank's agents and every
	Development Agent, and the ATI Helpdesk (no bank) reaches Development Agents only.
	Platform admins may assign to anyone.
	"""
	if is_platform_admin(caller):
		return
	if not holds(assignee, "A2C Lead", "read") or holds(assignee, "A2C Lead", "write"):
		frappe.throw(_("Leads can only be assigned to agents who work leads."), frappe.PermissionError)
	assignee_bank = get_user_bank(assignee)
	if assignee_bank and assignee_bank != get_user_bank(caller):
		frappe.throw(
			_("You can only assign leads to Development Agents or agents of your own bank."),
			frappe.PermissionError,
		)


def is_development_agent(user=None) -> bool:
	"""True if the user works leads without being a bank user or platform admin."""
	user = user or frappe.session.user
	return (
		holds(user, "A2C Lead", "read")
		and not holds(user, "A2C Participating Bank", "read")
		and not is_platform_admin(user)
	)


def is_farmer(user=None):
	"""True if the user is a marketplace applicant (scoped by ownership, not bank): reads
	farmer profiles but holds no staff right on leads."""
	user = user or frappe.session.user
	return holds(user, "A2C Farmer Profile", "read") and not holds(user, "A2C Lead", "read")


def require_farmer(fn):
	"""Decorator that restricts farmer-only endpoints to callers satisfying is_farmer().

	Must sit below @handle_api_errors.
	"""

	@functools.wraps(fn)
	def wrapper(*args, **kwargs):
		if not is_farmer():
			frappe.throw(_("Only farmers can perform this action."), frappe.PermissionError)
		return fn(*args, **kwargs)

	return wrapper


def _is_bank_staff(user: str) -> bool:
	"""True for users who hold bank-side rights without platform-admin delete."""
	return (
		holds(user, "A2C Participating Bank", "read") or holds(user, "A2C Participating Bank", "create")
	) and not is_platform_admin(user)


def is_bank_unbound(user=None):
	"""True if the user has no bank binding and is not bank staff (so bank isolation
	does not narrow what it sees).

	Bank staff without a binding fail closed instead of seeing every bank.
	"""
	user = user or frappe.session.user
	return not get_user_bank(user) and not _is_bank_staff(user)


def can_see_onboarding_step(user=None) -> bool:
	"""True for farmers and users with no bank (Dev Agents, Platform Admins).

	Bank-bound users only review submitted applications and do not see the farmer's
	private onboarding wizard step.
	"""
	if not user:
		user = frappe.session.user
	return is_bank_unbound(user) or is_farmer(user)


def get_user_farmer_profile(user=None):
	"""The A2C Farmer Profile bound to `user`, or None before consent binds one.

	A registered farmer who has never completed a consent has no profile. That is
	a normal state, not an error: it means they have nothing to see yet.

	Deliberately NOT @frappe.request_cache, unlike get_user_bank below. Two reasons:

	  1. A farmer's profile can come into existence *during* a request -- the consent
	     flow creates it, and the claim branch below binds it. A cached `None` from an
	     earlier call in the same request would then make every later scope check
	     resolve to `1=0`, and the farmer would see nothing until their next request.
	  2. This function writes (the claim below). Caching a function with a side
	     effect hides whether the write happened, and this one runs from permission
	     hooks that fire many times per request.

	The reads it performs are single indexed lookups, which is the right price for
	always being correct about what the caller can see.
	"""
	if not user:
		user = frappe.session.user
	profile = frappe.db.get_value("A2C Farmer Profile", {"user": user}, "name")
	if not profile and user and is_farmer(user) and user != "Administrator":
		latest_consent = frappe.db.get_value(
			"A2C Consent Request",
			{"owner": user, **CONSENT_WITH_DATA},
			"name",
			order_by="creation desc",
		)
		if latest_consent:
			profile = frappe.db.get_value("A2C Farmer Profile", {"consent_id": latest_consent}, "name")
			if profile:
				# Never claim a profile already bound to another account: `user` scopes
				# loan-application visibility, so overwriting it would transfer that
				# account's applications to this one.
				bound_to = frappe.db.get_value("A2C Farmer Profile", profile, "user")
				if bound_to and bound_to != user:
					profile = None
				elif not frappe.flags.read_only:
					# The binding is a repair, not a precondition: `profile` is already
					# resolved and returned either way. Skipping the write on a read-only
					# connection (replica reads) therefore costs nothing but a repeat of
					# this lookup next request, whereas attempting it would raise.
					frappe.db.set_value("A2C Farmer Profile", profile, "user", user, update_modified=False)
	return profile


@frappe.request_cache
def get_user_bank(user=None):
	"""
	Returns the bank_code (A2C Participating Bank) bound to the user.
	Uses User Permission where allow="A2C Participating Bank".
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

	frappe.get_all bypasses the permission_query_conditions hook
	(bank_scope_query), so any endpoint that uses it must apply this helper
	to stay isolated. This is the single source of truth for that scoping, exactly
	like bank_scope_query:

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
		if is_bank_unbound(user):
			return filters
		frappe.throw(_("No bank is assigned to this user."), BankNotOnboarded)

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
			if not bank and (require_bank or not is_bank_unbound()):
				# Someone who may register a bank but has not yet: point them at onboarding.
				if holds(frappe.session.user, "A2C Participating Bank", "create") and not is_platform_admin():
					frappe.throw(_("No bank is assigned to this user."), BankNotOnboarded)
				frappe.throw(_("Select a specific bank to perform this action."), frappe.PermissionError)

			return f(*args, bank=bank, **kwargs)

		return wrapper

	if func is not None:
		return decorator(func)
	return decorator


def bank_scope_query(user):
	"""
	Query hook for bank-scoped DocTypes.
	Returns the SQL condition for `tab{doctype}`.
	"""
	if not user:
		user = frappe.session.user

	bank = get_user_bank(user)

	if not bank:
		return "" if is_bank_unbound(user) else "1=0"

	# Important: In frappe query hooks, the condition shouldn't contain `tab{doctype}` hardcoded if it can be dynamic.
	# Sometimes we need to use a generic condition or just the fieldname.
	# Just `bank = 'value'` is usually sufficient if joined correctly, but safe way is with backticks.
	return f"`bank` = {frappe.db.escape(bank)}"


# "Self Service" marks an application a farmer raised through the B2C flow, as
# opposed to one a Development Agent raised in the CRM. Kept as one constant used
# by both the query hook and the single-doc hook below, so the two can't drift.
SELF_SERVICE = "Self Service"
AGENT_SOURCED_ONLY = f"ifnull(`application_source`, 'Agent') != '{SELF_SERVICE}'"


def loan_application_scope_query(user=None):
	if not user:
		user = frappe.session.user

	# Farmers are scoped by ownership, not by bank. Checked first: a farmer has no
	# A2C Participating Bank binding, so bank_scope_query would not narrow them at
	# all. No Draft gate here -- Draft is the farmer's own working stage (unlike a
	# bank user, for whom Draft is the Development Agent's private stage).
	if is_farmer(user):
		profile = get_user_farmer_profile(user)
		if not profile:
			return "1=0"
		# Scope on farmer_profile alone, not on `owner`. The profile is 1:1 with the
		# user, so it is already the object-level key -- and an application a
		# Development Agent raised *for* this farmer is owned by the agent. Adding
		# `owner` would hide the farmer's own agent-assisted applications from them.
		return f"`farmer_profile` = {frappe.db.escape(profile)}"

	base = bank_scope_query(user)

	if is_bank_unbound(user):
		if is_platform_admin(user):
			return base
		# Development Agents run the agent-operated CRM pipeline; self-service
		# applications a farmer raised directly are not theirs to work. Filtered on
		# an indexed column on the row itself -- never by materialising the set of
		# farmer users into a NOT IN, which grows with the user base and cannot use
		# an index.
		return f"({base}) and {AGENT_SOURCED_ONLY}" if base else AGENT_SOURCED_ONLY

	# Bank users (Bank Admin, Bank Agent) DO see self-service applications, but only
	# once the workflow moves them past the Active stage (which is farmer's private).
	status_gate = "`status` != 'Active'"
	return f"({base}) and {status_gate}" if base else status_gate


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
	"(select `name` from `tabA2C Participating Bank` where `status` = 'Active')"
)


def is_bank_active(bank) -> bool:
	"""True if `bank` names an A2C Participating Bank whose status is Active.

	Cached: this runs on every single-doc product read. Safe because a status
	change goes through doc.save or frappe.db.set_value, both of which clear the
	document cache (and again after commit or rollback); nothing in this app
	writes the bank's status with raw SQL.
	"""
	return bool(bank) and frappe.get_cached_value("A2C Participating Bank", bank, "status") == "Active"


def assert_bank_active(bank: str | None, message: str | None = None) -> None:
	"""Block a bank-side write for a bank that isn't Active (e.g. In Review/Suspended).

	Bank binding alone (enforced by @bank_scoped) only proves the user belongs to a
	bank, not that the bank is approved to trade. A None bank is an unbound admin,
	who is exempt. Raises BankNotActive (a PermissionError subclass), a 403 whose
	message says the bank is not approved yet.

	Args:
		bank: A2C Participating Bank id, or None for an unbound admin.
		message: translated text naming what the caller was trying to do; "{0}" in
			it becomes the bank's current status. Defaults to the product wording.
	"""
	if not bank:
		return
	status = frappe.db.get_value("A2C Participating Bank", bank, "status")
	if status != "Active":
		template = message or _(
			"Your bank is not active yet (currently {0}). Complete onboarding to manage products."
		)
		frappe.throw(template.format(_(status or "Unknown")), BankNotActive)


def is_marketplace_product(doc) -> bool:
	"""Single-doc twin of MARKETPLACE_PRODUCT_CONDITION -- keep the two in step."""
	return doc.get("status") == "Active" and is_bank_active(doc.get("bank"))


def loan_product_scope_query(user=None):
	"""permission_query_conditions for A2C Loan Product.

	Farmers and Development Agents browse the marketplace across every bank
	but only ever see Active products of Active banks -- Draft, Pending Approval,
	Rejected and Archived belong to the owning bank's catalog workspace, and a bank
	that is In Review or Suspended is not on the marketplace at all.
	Platform admins see all products across all banks and statuses.
	Everyone else keeps plain bank scoping.
	"""
	if not user:
		user = frappe.session.user

	if is_platform_admin(user):
		return ""

	if is_farmer(user) or is_development_agent(user):
		return MARKETPLACE_PRODUCT_CONDITION

	return bank_scope_query(user)


def farmer_own_profile_query(user=None):
	"""permission_query_conditions for A2C Farmer Profile."""
	if not user:
		user = frappe.session.user
	if not is_farmer(user):
		return ""
	profile = get_user_farmer_profile(user)
	return f"`name` = {frappe.db.escape(profile)}" if profile else "1=0"


def farmer_own_consent_query(user=None):
	"""permission_query_conditions for A2C Consent Request.

	Scoped on `owner` -- the user who called request_otp and opened the request.
	Deliberately NOT on the `farmer` field: that holds the *OpenG2P* farmer id
	returned by Fayda, not an A2C Farmer Profile name, so comparing it to a profile
	matches nothing and would silently fail open into "farmer sees no consents".
	"""
	if not user:
		user = frappe.session.user
	if not is_farmer(user):
		return ""
	return f"`owner` = {frappe.db.escape(user)}"


def bank_scope_doc(doc, user=None):
	"""
	has_permission doc hook.
	Returns True if allowed, False otherwise.
	"""
	if not user:
		user = frappe.session.user

	# Mirror of the query hooks above, for single-doc reads (get_doc, has_permission).
	# Farmers first: they have no bank, and are scoped by their own profile instead.
	if is_farmer(user):
		if doc.doctype == "A2C Loan Product":
			return is_marketplace_product(doc)
		if doc.doctype == "A2C Loan Application":
			profile = get_user_farmer_profile(user)
			allowed = bool(profile) and doc.get("farmer_profile") == profile
			if not allowed:
				frappe.logger("bank_scope").warning(
					f"Denied cross-farmer access: user={user} profile={profile} "
					f"{doc.doctype}={doc.name} doc_profile={doc.get('farmer_profile')}"
				)
			return allowed
		return False

	if is_bank_unbound(user):
		if is_platform_admin(user):
			return True
		# Mirror of AGENT_SOURCED_ONLY for single-doc reads: a Development Agent
		# does not work self-service applications.
		if doc.doctype == "A2C Loan Application":
			return (doc.get("application_source") or "Agent") != SELF_SERVICE
		# Development Agents browse products across banks, but only Active products
		# of Active banks.
		if doc.doctype == "A2C Loan Product":
			return is_marketplace_product(doc)
		return True

	bank = get_user_bank(user)
	allowed = bool(bank) and doc.bank == bank

	if allowed and doc.doctype == "A2C Loan Application":
		# Lifecycle gate: Bank users can't read applications until the workflow marks them visible.
		if doc.get("status") == "Active":
			frappe.logger("bank_scope").info(
				f"Denied hidden loan application to bank user: user={user} {doc.doctype}={doc.name}"
			)
			return False

	if not allowed:
		# Potentially high volume (probing), so use the file logger, not log_error:
		# cheap and won't bloat the Error Log / DB. Ship logs/ to your aggregator
		# in production to make this an audit trail.
		frappe.logger("bank_scope").warning(
			f"Denied cross-bank access: user={user} bank={bank} "
			f"{doc.doctype}={doc.name} doc_bank={doc.get('bank')}"
		)

	return allowed


def saved_product_own_query(user=None):
	"""permission_query_conditions for A2C Saved Product.

	Bookmarking is open to every role that browses the catalog -- farmers, bank
	users and development agents alike -- so row visibility is the only thing
	standing between one user's saved list and another's. Platform admins keep the
	unscoped view for support.
	"""
	if not user:
		user = frappe.session.user
	if is_platform_admin(user):
		return ""
	return f"`user` = {frappe.db.escape(user)}"


def saved_product_own_doc(doc, ptype=None, user=None):
	"""has_permission for A2C Saved Product -- the doc-level twin of the query above.

	permission_query_conditions only fires on list queries, so on its own it leaves
	`frappe.client.get("A2C Saved Product", "<name>")` open to anyone holding read
	DocPerm: the row would be another user's bookmark. Writes are already safe (the
	controller stamps `user` from the session), but reads and deletes by name need
	this to make "you only see what you saved" true outside the API layer too.
	"""
	# `create` is checked before validate() stamps `user`, so the row is still
	# blank here -- and the controller forces it to the session user anyway,
	# which makes creating into someone else's list impossible regardless.
	if ptype == "create":
		return True
	if not user:
		user = frappe.session.user
	if is_platform_admin(user):
		return True
	return doc.get("user") == user


def farmer_own_profile_doc(doc, ptype=None, user=None):
	if not user:
		user = frappe.session.user
	if is_platform_admin(user):
		return True
	if not is_farmer(user):
		return True  # Non-farmers (like bank agents) rely on base Role Permissions Manager
	profile = get_user_farmer_profile(user)
	return bool(profile) and doc.name == profile


def farmer_own_consent_doc(doc, ptype=None, user=None):
	if not user:
		user = frappe.session.user
	if is_platform_admin(user):
		return True
	if not is_farmer(user):
		return True
	return doc.owner == user


def lead_scope_query(user=None):
	"""Restrict A2C Lead list visibility: agents only see leads assigned to them; whoever
	manages leads (platform admins, helpdesks) sees all."""
	if not user:
		user = frappe.session.user
	if can_manage_all_leads(user):
		return ""
	return f"`tabA2C Lead`.`assigned_to` = {frappe.db.escape(user)}"


def lead_has_permission(doc, ptype=None, user=None):
	"""Gate A2C Lead access by assignment.

	- Whoever manages leads (platform admins, helpdesks) reaches any lead.
	- Agents (`A2C Development Agent`, `A2C Bank Agent`) reach only the leads assigned to
	  them. They hold no write on A2C Lead: the system moves a lead's status.
	"""
	if not user:
		user = frappe.session.user
	if can_manage_all_leads(user):
		return True
	if not doc:
		return True
	return doc.get("assigned_to") == user
