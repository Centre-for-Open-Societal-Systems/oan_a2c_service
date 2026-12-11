import inspect
import re
import unicodedata
from functools import wraps
from typing import Annotated, Literal

import frappe  # pyright: ignore[reportMissingImports]
from frappe import _  # pyright: ignore[reportMissingImports]
from frappe.utils import flt  # pyright: ignore[reportMissingImports]
from pydantic import AfterValidator, BaseModel, BeforeValidator
from werkzeug.wrappers import Response

from oan_a2c.a2c_marketplace.permissions import (  # pyright: ignore[reportMissingTypeStubs]
	is_bank_active,
)

_INCR_WITH_WINDOW = """
local count = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then
	redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


def _incr_counter(key: str, window: int) -> int:
	"""Count one rate-limit hit without `EXPIRE ... NX`, which Redis 6 rejects."""
	return int(frappe.cache.eval(_INCR_WITH_WINDOW, 1, frappe.cache.make_key(key), window))


def _patch_auth_service_rate_limit() -> None:
	"""Make oan_auth_service's rate limiter work on Redis 6.

	Builds of oan_auth_service before 2fdac36 count hits with `EXPIRE ... NX`, a Redis 7.0
	flag, so every rate-limited endpoint answers 500 on an older server. The fixed library
	defines `_INCR_WITH_WINDOW`; when it is present this does nothing. Drop it once every
	deployed image carries that fix.
	"""
	try:
		from oan_auth_service.api import utils as auth_utils  # pyright: ignore[reportMissingImports]
	except ImportError:
		return
	if not hasattr(auth_utils, "_INCR_WITH_WINDOW"):
		auth_utils.incr_counter = _incr_counter


_patch_auth_service_rate_limit()


def _patch_auth_service_idempotency() -> None:
	"""Make oan_auth_service's @idempotent work outside an HTTP request.

	In oan_auth_service, idempotent() accesses frappe.request directly, which raises
	RuntimeError: object is not bound when called outside a web request (tests, console, workers).
	Drop once oan_auth_service safely reads getattr(frappe.local, 'request', None).
	"""
	try:
		from oan_auth_service.api import (
			idempotency as auth_idempotency,  # pyright: ignore[reportMissingImports]
		)
	except ImportError:
		return

	orig_idempotent = auth_idempotency.idempotent

	def safe_idempotent(fn=None, *, required=False):
		dec = orig_idempotent(required=required)

		def decorator(target_fn):
			orig_wrapper = dec(target_fn)

			@wraps(target_fn)
			def wrapper(*args, **kwargs):
				if not getattr(frappe.local, "request", None):
					return target_fn(*args, **kwargs)
				return orig_wrapper(*args, **kwargs)

			return wrapper

		return decorator(fn) if fn else decorator

	auth_idempotency.idempotent = safe_idempotent


_patch_auth_service_idempotency()

try:
	from oan_auth_service.api.idempotency import idempotent  # pyright: ignore[reportMissingImports]
except ImportError:

	def idempotent(fn=None, *, required=False):
		return fn if fn else lambda f: f


class FieldValidationError(frappe.ValidationError):
	"""A ValidationError that names the request field it is about.

	oan_auth_service's handle_api_errors returns ``details`` in the 400 envelope --
	the same shape as a schema (pydantic) failure -- so a client can show the message
	under the input that caused it instead of a bare error.

	For several fields at once, pass ``errors`` ({field: message}); ``field`` and the
	message are then those of the first entry.
	"""

	def __init__(self, message: str | None = None, field: str | None = None, errors: dict | None = None):
		if errors:
			field, message = next(iter(errors.items()))
		super().__init__(message)
		self.field = field
		self.details = errors or {field: message}


def validate_password_complexity(value: str) -> str:
	"""Shared password rule: at least one letter, one digit and one symbol.

	Three schemas (registration, first-login, change-password) enforce the same
	rule; defining it once keeps the requirement — and the error strings the
	frontend shows — from drifting apart between them.
	"""
	if not any(c.isalpha() for c in value):
		raise ValueError("Password must contain at least one letter.")
	if not any(c.isdigit() for c in value):
		raise ValueError("Password must contain at least one number.")
	if not any(not c.isalnum() for c in value):
		raise ValueError("Password must contain at least one special character.")
	return value


PERSON_NAME_MIN_LENGTH = 2
PERSON_NAME_MAX_LENGTH = 100
PERSON_NAME_CHARACTERS_ERROR = (
	"Full Name can contain only letters, spaces, hyphens, apostrophes and full stops"
)
# Besides letters and combining marks. U+2019 is the typographic apostrophe phone keyboards insert.
_PERSON_NAME_PUNCTUATION = frozenset(" '\u2019.-")


def _is_letter_or_mark(char: str) -> bool:
	# Unicode categories L* (letters) and M* (combining marks): the regex \p{L}\p{M},
	# which Python's re module does not support. Covers Ge'ez (Amharic, Tigrinya) and
	# every other script, not only A-Z.
	return unicodedata.category(char)[0] in ("L", "M")


def validate_person_name(value: str) -> str:
	"""Shared rule for a person's full name (A2C-566); returns the trimmed name.

	Used by the profile edit, team-member invite and edit, and A2C self-registration,
	so a name one of them accepts is never refused by another. Mirrors the UI's
	src/lib/validation/personName.ts, messages included, so the text the API returns
	is the text the form shows: letters from any script and combining marks, spaces,
	hyphens, apostrophes (' and U+2019) and full stops; first character a letter; 2 to
	100 characters after trimming.
	"""
	name = value.strip()
	if not name:
		raise ValueError("Full Name is required")
	if len(name) < PERSON_NAME_MIN_LENGTH:
		raise ValueError(f"Full Name must be at least {PERSON_NAME_MIN_LENGTH} characters")
	if len(name) > PERSON_NAME_MAX_LENGTH:
		raise ValueError(f"Full Name must be at most {PERSON_NAME_MAX_LENGTH} characters")
	if not _is_letter_or_mark(name[0]) or not all(
		_is_letter_or_mark(c) or c in _PERSON_NAME_PUNCTUATION for c in name
	):
		raise ValueError(PERSON_NAME_CHARACTERS_ERROR)
	return name


def validate_request(schema: type[BaseModel]):
	"""Decorator to validate API inputs using a Pydantic schema.

	Parses, casts types, and validates the inputs.
	A failed schema raises PydanticValidationError, which oan_auth_service's
	handle_api_errors turns into the 400 envelope, so it must sit below that decorator.
	"""

	def decorator(func):
		@wraps(func)
		def wrapper(*args, **kwargs):
			sig = inspect.signature(func)
			bound = sig.bind_partial(*args, **kwargs)
			bound.apply_defaults()

			params = {}
			for k, v in bound.arguments.items():
				if k == "kwargs" and isinstance(v, dict):
					params.update(v)
				else:
					params[k] = v

			validated = schema(**params)

			# The native ** unpacking operator automatically maps to named parameters
			# or collects into **kwargs, depending on the decorated function's signature.
			validated_dict = validated.model_dump()
			return func(**validated_dict)

		wrapper._request_schema = schema
		wrapper.__pydantic_schema__ = schema
		return wrapper

	return decorator


def require_role(roles: list[str]):
	"""Decorator that enforces the caller holds at least one of `roles`. Must sit below @handle_api_errors."""

	def decorator(fn):
		@wraps(fn)
		def wrapper(*args, **kwargs):
			user_doc = frappe.get_doc("User", frappe.session.user)
			if not any(d.role in roles for d in user_doc.roles):
				roles_str = ", ".join(roles)
				frappe.throw(_("Only {0} can perform this action.").format(roles_str), frappe.PermissionError)
			return fn(*args, **kwargs)

		return wrapper

	return decorator


def _workflow_cache_key(doctype: str, modified: str | None = None) -> str:
	suffix = modified or "current"
	return f"oan_a2c:workflow:{doctype}:{suffix}"


def get_workflow_definition(doctype: str) -> dict | None:
	"""Return the active Workflow definition for `doctype`, cached by modified timestamp."""
	workflow_meta = frappe.db.get_value(
		"Workflow", {"document_type": doctype, "is_active": 1}, ["name", "modified"], as_dict=True
	)
	if not workflow_meta:
		return None

	cache_key = _workflow_cache_key(doctype, workflow_meta.modified)
	cached = frappe.cache().get_value(cache_key)
	if cached:
		return cached

	workflow = frappe.get_doc("Workflow", workflow_meta.name)
	data = {
		"name": workflow.name,
		"modified": workflow.modified,
		"states": [row.as_dict() for row in workflow.states],
		"transitions": [row.as_dict() for row in workflow.transitions],
	}
	frappe.cache().set_value(cache_key, data)
	return data


def get_workflow_state_names(doctype: str) -> tuple[str, ...]:
	workflow = get_workflow_definition(doctype)
	if not workflow:
		return ()
	return tuple(row["state"] for row in workflow["states"] if row.get("state"))


def get_workflow_initial_state(doctype: str) -> str | None:
	workflow = get_workflow_definition(doctype)
	if not workflow or not workflow["states"]:
		return None
	return workflow["states"][0].get("state")


def workflow_state_is_initial(doctype: str, state: str | None) -> bool:
	return bool(state) and state == get_workflow_initial_state(doctype)


def resolve_workflow_transition(doc, target_status: str, roles: list[str] | None = None) -> dict:
	"""Resolve a workflow transition for `doc` toward `target_status`.

	Returns a dict with:
	  - exists: any transition rows match current state + target state
	  - allowed: a matching row exists for one of `roles`
	  - action: the workflow action to apply when allowed
	  - transitions: all matching rows
	  - allowed_transitions: matching rows allowed for the caller
	"""
	current = doc.get("workflow_state") or doc.get("status")
	workflow = get_workflow_definition(doc.doctype)
	if not workflow:
		return {
			"exists": False,
			"allowed": False,
			"action": None,
			"transitions": [],
			"allowed_transitions": [],
		}

	matching = [
		row
		for row in workflow["transitions"]
		if row.get("state") == current and row.get("next_state") == target_status
	]
	if not matching:
		return {
			"exists": False,
			"allowed": False,
			"action": None,
			"transitions": [],
			"allowed_transitions": [],
		}

	if roles is None:
		roles = frappe.get_roles()
	role_set = set(roles)
	allowed = [row for row in matching if row.get("allowed") in role_set]
	return {
		"exists": True,
		"allowed": bool(allowed),
		"action": allowed[0].get("action") if allowed else None,
		"transitions": matching,
		"allowed_transitions": allowed,
	}


def match_allowed_tokens(text: str, allowed: set | list | tuple, strict: bool = True) -> list[str] | None:
	"""Split comma-separated `text`, keeping `allowed` values that contain commas intact.

	Matching is greedy longest-first, so when both "a" and "a,b" are allowed, the
	input "a,b" reads as the single value "a,b" rather than two.

	`strict=True` returns None the moment a token isn't an allowed value, letting
	the caller fall back to a plain split and raise its own error. `strict=False`
	instead consumes up to the next comma as a literal token, so unknown values
	pass through to be matched (or not) downstream.
	"""
	if not text:
		return []
	allowed_sorted = sorted({str(a).strip() for a in allowed if str(a).strip()}, key=len, reverse=True)
	tokens = []
	remaining = text.strip()
	while remaining:
		for item_str in allowed_sorted:
			if remaining == item_str:
				tokens.append(item_str)
				remaining = ""
				break
			if remaining.startswith(item_str):
				rest = remaining[len(item_str) :].lstrip()
				if rest.startswith(","):
					tokens.append(item_str)
					remaining = rest[1:].lstrip()
					break
		else:
			# nothing allowed matched at this position
			if strict:
				return None
			token, _sep, remaining = remaining.partition(",")
			token = token.strip()
			if token:
				tokens.append(token)
			remaining = remaining.lstrip()
	return tokens


def parse_multi_value(value, allowed=None):
	"""Split a single value or comma-separated string into a de-duplicated list.

	- Accepts a string ("a,b"), a list/tuple, or None.
	- When `allowed` is provided (a collection), values not in it raise a ValidationError.
	- When `allowed` is None, all non-empty values are kept (use for free-text fields).
	- Order is preserved; duplicates are removed.
	"""
	if value is None:
		return []
	if isinstance(value, (list, tuple, set)):
		requested = [str(v).strip() for v in value]
	else:
		v_str = str(value).strip()
		if not v_str:
			return []
		if v_str.startswith("[") and v_str.endswith("]"):
			try:
				parsed = frappe.parse_json(v_str)
				requested = [str(v).strip() for v in parsed] if isinstance(parsed, list) else [v_str]
			except Exception:
				requested = [v.strip() for v in v_str.split(",")]
		elif allowed is not None and v_str in allowed:
			requested = [v_str]
		elif allowed is not None:
			matched_tokens = match_allowed_tokens(v_str, allowed)
			if matched_tokens is not None:
				requested = matched_tokens
			else:
				requested = [v.strip() for v in v_str.split(",")]
		else:
			requested = [v.strip() for v in v_str.split(",")]
	seen = set()
	result = []
	for v in requested:
		if not v or v in seen:
			continue
		if allowed is not None and v not in allowed:
			allowed_list = ", ".join(str(a) for a in allowed)
			frappe.throw(
				_("Invalid value '{0}'. Allowed values: {1}").format(v, allowed_list), frappe.ValidationError
			)
		seen.add(v)
		result.append(v)
	return result


def to_tz_aware_iso(dt):
	"""Convert a naive Frappe datetime to a timezone-aware ISO 8601 string in the system timezone."""
	if not dt:
		return None
	import pytz
	from frappe.utils import get_datetime, get_system_timezone

	dt_obj = get_datetime(dt)
	system_tz = pytz.timezone(get_system_timezone())
	return system_tz.localize(dt_obj).isoformat()


def from_tz_aware_iso(value):
	"""Inverse of to_tz_aware_iso: parse an ISO 8601 string (tz-aware or naive)
	into a naive datetime in the system timezone.

	Frappe Datetime fields map to MariaDB `datetime` columns, which reject
	tz-aware ISO strings like '2026-08-04T11:05:27+05:30' (the 'T' separator and
	offset are invalid). Use this before writing an ISO timestamp produced by
	to_tz_aware_iso (e.g. a webhook `published_at`) into a Datetime field.
	"""
	if not value:
		return None

	import pytz
	from frappe.utils import get_datetime, get_system_timezone

	if isinstance(value, str):
		from datetime import datetime

		try:
			dt_obj = datetime.fromisoformat(value)
		except ValueError:
			# Fall back to Frappe's tolerant parser for non-ISO inputs.
			return get_datetime(value)
	else:
		dt_obj = value

	if dt_obj.tzinfo is not None:
		system_tz = pytz.timezone(get_system_timezone())
		dt_obj = dt_obj.astimezone(system_tz).replace(tzinfo=None)
	return dt_obj


def validate_date_string(v):
	"""Validate that a string represents a valid date or datetime."""
	if v:
		try:
			import datetime

			try:
				datetime.date.fromisoformat(v)
			except ValueError:
				datetime.datetime.fromisoformat(v)
		except ValueError:
			raise ValueError("Invalid date format. Expected YYYY-MM-DD or ISO 8601 string.")
	return v


def validate_email_string(v):
	"""Validate that a string represents a valid email address."""
	if v:
		from frappe.utils import validate_email_address

		if not validate_email_address(v):
			raise ValueError("Invalid email address format")
	return v


def validate_user_email_string(v):
	"""Validate an email that names a User and return it as Frappe stores it.

	`User.autoname` stores the name as `email.strip().lower()`. Postgres compares names
	case-sensitively, so a lookup with the address as typed (`VibhuT@x.in`) misses the
	user created as `vibhut@x.in`. Normalising here keeps every later lookup, and the
	comparison with `frappe.session.user`, on the stored name.
	"""
	v = validate_email_string(v)
	return v.strip().lower() if v else v


def validate_phone_string(v):
	"""Validate a phone number with oan_auth_service's `validate_mobile`.

	One rule across login, sign-up and every a2c schema: an international mobile
	number (`+251912345678`), checked by libphonenumber and returned as E.164.
	Passes through None/empty so it composes with optional fields; required-ness
	is enforced by the RequiredPhone variant.

	`validate_mobile` signals failure with `frappe.throw`, which also queues a
	message for the response. Pydantic validators must raise ValueError, so catch
	it and drop the queued message.
	"""
	if v is None or v == "":
		return v

	from oan_auth_service.api.utils import validate_mobile

	try:
		return validate_mobile(v)
	except frappe.ValidationError as e:
		if frappe.local.message_log:
			frappe.local.message_log.pop()
		msg = str(e)
		if ": " in msg and any(ch.isdigit() for ch in msg.split(": ")[-1]):
			msg = msg.rsplit(": ", 1)[0]
		raise ValueError(msg) from None


def validate_required_phone_string(v):
	"""Like validate_phone_string but rejects a missing/empty value.

	Use for phone fields that are mandatory (e.g. lead / onboarding create),
	so the same format rule applies and absence is a validation error, not a pass.
	"""
	if v is None or str(v).strip() == "":
		raise ValueError("Phone number is required.")
	return validate_phone_string(v)


# The values the profile screen's gender list offers. Shared by the profile update and
# the team invite (A2C-565) so the two accept the same set.
GenderValue = Literal[
	"Male",
	"Female",
	"Other",
	"Transgender",
	"Genderqueer",
	"Non-Conforming",
	"Prefer not to say",
]


SafeDate = Annotated[str | None, BeforeValidator(validate_date_string)]
SafeEmail = Annotated[str | None, BeforeValidator(validate_email_string)]
UserEmail = Annotated[str, BeforeValidator(validate_user_email_string)]
SafePhone = Annotated[str | None, BeforeValidator(validate_phone_string)]
RequiredPhone = Annotated[str, BeforeValidator(validate_required_phone_string)]
# After, not Before: the rule runs only on a string, so `PersonName | None` still takes None.
PersonName = Annotated[str, AfterValidator(validate_person_name)]


def assert_amount_within_product_range(amount, min_amount=None, max_amount=None):
	"""Reject a loan amount the chosen product cannot actually offer.

	The bound is per-product, so no request schema can express it -- a global
	`le=` only says what the platform permits, not what this bank offers. Shared by
	every path that attaches an amount to a product (the Development Agent's
	create_loan_application and the farmer's self-service create_application) so the
	two cannot drift.

	Args:
		amount: the requested/credit-information amount, already cast to a number.
		min_amount: product floor; falsy (None/0) means no floor.
		max_amount: product ceiling; falsy (None/0) means no ceiling.

	Raises:
		frappe.ValidationError: when the amount falls outside the product's range.
	"""
	amount = flt(amount)
	if max_amount and amount > flt(max_amount):
		frappe.throw(
			_("Requested amount exceeds the maximum of {0} for this product.").format(flt(max_amount)),
			frappe.ValidationError,
		)
	if min_amount and amount < flt(min_amount):
		frappe.throw(
			_("Requested amount is below the minimum of {0} for this product.").format(flt(min_amount)),
			frappe.ValidationError,
		)


def assert_product_selectable(loan_product, status, bank):
	"""Reject a loan product that cannot be chosen now: the write-side twin of the
	catalog rule in permissions.MARKETPLACE_PRODUCT_CONDITION.

	The one place that answers "is this product selectable" for the paths where a
	product is chosen: add_lead_credit_info, the A2C Credit Information doctype and
	the farmer's create_application.

	Args:
		loan_product: A2C Loan Product id.
		status: the product's status.
		bank: the product's bank.

	Raises:
		frappe.ValidationError: when the product or its bank is not Active.
	"""
	assert_product_active(loan_product, status)
	assert_product_bank_active(loan_product, bank=bank)


def assert_product_active(loan_product, status):
	"""Reject a loan product whose own status is not Active.

	The status is left out of the message on purpose: a farmer can name a product
	they cannot see, and Pending Approval / Rejected are the bank's business.
	"""
	if status != "Active":
		frappe.throw(_("Loan Product {0} is not active.").format(loan_product), frappe.ValidationError)


def assert_product_bank_active(loan_product, bank=None):
	"""Reject a loan product whose bank is not Active (In Review or Suspended).

	The catalog already hides these products, but the id can still be sent
	directly, or have been picked before the bank was suspended -- which is why
	create_loan_application checks this on its own: the product was chosen earlier.

	Args:
		loan_product: A2C Loan Product id.
		bank: the product's bank, when the caller already has it.

	Raises:
		frappe.ValidationError: when the bank is missing or not Active.
	"""
	if bank is None:
		bank = frappe.db.get_value("A2C Loan Product", loan_product, "bank")
	if not is_bank_active(bank):
		frappe.throw(
			_("This bank is not active, so its loan products cannot be selected."),
			frappe.ValidationError,
		)


def success_response(data=None, message="Success", meta=None, pagination=None):
	"""
	Developer-facing payload builder. Decoupled from the final JSON envelope.
	Provides IDE autocomplete and contract enforcement for API endpoints.
	"""
	return {
		"data": data,
		"message": message,
		"meta": meta,
		"pagination": pagination,
	}


def file_download_response(file_doc, inline: bool = False) -> Response:
	"""Stream a File doc back as a raw HTTP response.

	The `oan_auth_service` route wrapper only passes a werkzeug `Response` through
	untouched; Frappe's `response.type = "download"` is ignored and the body becomes
	the JSON `null`.
	"""
	import mimetypes
	from urllib.parse import quote

	filename = file_doc.file_name or "download"
	# Raw bytes: pass empty encodings to bypass text decoding in File.get_content(),
	# which corrupts binary files once re-encoded for the response.
	content = file_doc.get_content(encodings=())
	if isinstance(content, str):
		content = content.encode()
	disposition = "inline" if inline else "attachment"
	# The plain `filename=` is for clients that ignore the RFC 5987 `filename*=` form.
	ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)
	response = Response(
		content,
		content_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
		headers={
			"Content-Disposition": f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
		},
	)
	# The route wrapper adds this to the responses it builds, not to one returned as is.
	if req_id := getattr(frappe.local, "request_id", None):
		response.headers["X-Request-Id"] = req_id
	return response


def check_status_transition(doc, target_status):
	"""Refuse a workflow move of `doc` to `target_status` that would fail, writing nothing.

	Raises frappe.ValidationError if no transition leads there from the current state
	(mirroring the old imperative "status is locked" / "invalid status" errors),
	frappe.PermissionError if the caller's roles may not take it, and the doctype's own
	prerequisite errors. Returns the workflow action, or None if `doc` is already in
	`target_status`.
	"""
	current = doc.get("workflow_state") or doc.get("status")
	if current == target_status:
		return None

	transition = resolve_workflow_transition(doc, target_status, roles=frappe.get_roles())
	if not transition["exists"]:
		frappe.throw(
			_("Cannot change status from '{0}' to '{1}'.").format(current, target_status),
			frappe.ValidationError,
		)
	if not transition["allowed"]:
		frappe.throw(
			_("You are not allowed to change status from '{0}' to '{1}'.").format(current, target_status),
			frappe.PermissionError,
		)

	# The workflow engine (apply_workflow) and the db_set mirror in
	# apply_status_transition both BYPASS Document.before_save, so the doctype's own verification gate never
	# runs on this path. Enforce the business prerequisites here, before the
	# transition, so a lead cannot become Verified without credit info + an
	# approved consent regardless of workflow/role permissions.
	if doc.doctype == "A2C Lead" and target_status == "Verified":
		doc._enforce_verification_prerequisites()

	if doc.doctype == "A2C Loan Application" and target_status == "In Transition":
		doc._enforce_submission_prerequisites()

	return transition["action"]


def apply_status_transition(doc, target_status):
	"""
	Move `doc` to `target_status` through its workflow.

	check_status_transition resolves the workflow action for (current_state ->
	target_status) and refuses an illegal or unauthorised one; apply_workflow then
	applies it. No-op if already in the target state.
	"""
	from frappe.model.workflow import apply_workflow

	action = check_status_transition(doc, target_status)
	if action is None:
		return doc

	doc.flags.in_workflow_transition = True
	try:
		doc = apply_workflow(doc, action)
	finally:
		doc.flags.in_workflow_transition = False

	# apply_workflow moves `workflow_state` but not the separate `status` Select field that the
	# rest of the app (lists, summaries, filters) reads. Mirror the new state onto `status` so
	# the two stay in lockstep. update_modified is left default so the change is timestamped.
	if doc.get("status") != doc.workflow_state:
		doc.db_set("status", doc.workflow_state)

	if doc.doctype == "A2C Loan Application":
		from oan_a2c.a2c_marketplace.stages import TERMINAL_ARCHETYPES

		if doc.workflow_state in TERMINAL_ARCHETYPES:
			sync_lead_with_loan(doc)

	return doc


# Lead moves the system makes when an agent-sourced loan reaches a final state, keyed by
# the loan outcome (successful or not, per the stage archetype mapping), then by the lead's
# current state. A loan can only be created from a Verified or Processed lead, and a
# Granted lead must pass through Processed first.
_LEAD_SYNC_PATHS = {
	True: {"Verified": ("Processed", "Granted"), "Processed": ("Granted",)},
	False: {"Verified": ("Rejected",), "Processed": ("Rejected",)},
}


def sync_lead_with_loan(loan_doc):
	"""Grant or reject the lead behind a loan that just reached a terminal stage.

	Whichever stage label the bank uses, its archetype decides the outcome: a successful
	terminal archetype grants the lead, any other terminal archetype rejects it.

	The bank decides on the loan, so the lead follows it instead of waiting for a second
	manual call. The lead workflow gates these actions on roles the caller may not hold
	(Mark Processed is a Development Agent action, Grant a Bank Agent one), so the moves run
	as Administrator; the loan transition has already authorised the decision.

	Best-effort: a lead that cannot follow (Dormant, already final, a missing record) is
	logged and left alone, and never fails the loan decision itself.
	"""
	lead_id = loan_doc.get("lead_id")
	if not lead_id:
		return

	from oan_a2c.a2c_marketplace.stages import SUCCESSFUL_ARCHETYPES

	loan_state = loan_doc.workflow_state
	lead_row = frappe.db.get_value("A2C Lead", lead_id, ["workflow_state", "status"], as_dict=True)
	if not lead_row:
		return
	lead_state = lead_row.workflow_state or lead_row.status
	steps = _LEAD_SYNC_PATHS[loan_state in SUCCESSFUL_ARCHETYPES].get(lead_state)
	if not steps:
		return

	actor = frappe.session.user
	form_dict = frappe.local.form_dict
	frappe.db.savepoint("lead_sync")
	try:
		frappe.set_user("Administrator")  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
		lead = frappe.get_doc("A2C Lead", lead_id)
		for target in steps:
			lead = apply_status_transition(lead, target)
	except Exception:
		frappe.db.rollback(save_point="lead_sync")
		frappe.log_error(
			title=f"Lead sync failed | {lead_id}",
			message=f"Loan {loan_doc.name} is {loan_state}; lead {lead_id} stayed {lead_state}.\n"
			+ frappe.get_traceback(),
		)
		return
	finally:
		frappe.set_user(actor)  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
		frappe.local.form_dict = form_dict

	audit_event = frappe.new_doc("A2C Lead Audit Event")
	audit_event.lead = lead_id
	audit_event.event_type = "Status Changed"
	audit_event.event_title = "Status Updated"
	description = _("Changed to {0}").format(steps[-1])
	description += f"\nReason: loan application {loan_doc.name} is {loan_doc.stage_label or loan_state}"
	description += f"\nUpdated by: {actor}"
	audit_event.event_description = description
	audit_event.insert(ignore_permissions=True)


def notify_lead_event(lead_id, subject, message=None, notification_type="Alert"):
	"""Create a persistent Notification Log for a lead-related webhook event.

	Targets the lead's assigned agent (falls back to no-op if unassigned) so the
	event shows up in the recipient's notification bell. This both persists to the
	DB and pushes realtime via Frappe's Notification Log, so the bell updates live
	and survives a reload.

	Best-effort: never raises, so an inbound webhook is not failed just because a
	notification could not be created.
	"""
	try:
		if not lead_id:
			return
		for_user = frappe.db.get_value("A2C Lead", lead_id, "assigned_to")
		if not for_user:
			# No assigned agent to notify; nothing to do.
			return
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": for_user,
				"type": notification_type,
				"subject": subject,
				"email_content": message or subject,
				"document_type": "A2C Lead",
				"document_name": lead_id,
			}
		).insert(ignore_permissions=True)
	except Exception:
		# Notifications are non-critical; log and move on.
		frappe.logger().warning(f"Could not create Notification Log for lead {lead_id}")
