"""A farmer's own Fayda ID, and the check that a farmer acts only for themselves (A2C-563).

A signed-in farmer can only look up, raise consent for, and apply as the person
behind their own Fayda ID. That ID lives on the farmer's A2C Farmer Profile
(`fayda_id`), the same field the consent webhook fills.

A farmer who has not consented yet has no profile, so the first registry lookup
that finds their ID creates an empty one holding just the account and the ID.
The consent webhook later fills the rest of that same profile. Until then the
profile has no first name; that is what tells it apart from a filled one (see
is_filled_profile), so "has the farmer's data arrived" keeps meaning what it did.

A farmer is known by either of two IDs: the Fayda ID (`fayda_id`) or the registry's
Farmer ID (`farmer_id`, recognised by the settings `farmer_id_pattern`). A consent can
be raised on either one, so the checks here accept both.

The ID cannot be changed on the profile afterwards (A2C Farmer Profile.validate),
because farmers have write permission on their own profile.

Development Agents act for farmers through a lead and are not limited by this.
"""

import re

import frappe
from frappe import _

from oan_a2c.a2c_marketplace.permissions import (
	get_user_bank,
	get_user_farmer_profile,
	is_platform_admin,
	works_leads_only,
)

DEFAULT_NATIONAL_ID_PATTERN = r"^\d{12}(\d{4})?$"
DEFAULT_NATIONAL_ID_HINT = "a 12- or 16-digit number"
DEFAULT_FARMER_ID_PATTERN = r"^FR-\d{10}$"

# One message for "someone else's ID" and "not in the registry", so the answer
# never tells a farmer whether another person exists.
NOT_OWN_FAYDA_ID_MESSAGE = "You can only apply for yourself."

# Filter for profiles the consent webhook has filled (every fill sets first_name),
# i.e. not the empty profile a first lookup creates.
FILLED_PROFILE_FILTER = {"first_name": ["is", "set"]}


def is_farmer_id(value) -> bool:
	"""True when `value` is a registry Farmer ID, not a Fayda ID."""
	settings = frappe.get_cached_doc("A2C OpenG2P Settings")
	pattern = (settings.get("farmer_id_pattern") or "").strip() or DEFAULT_FARMER_ID_PATTERN
	return bool(re.fullmatch(pattern, str(value or "").strip()))


def subject_id_type_for(value) -> str:
	"""The consent subject type of `value`: FARMER_ID for a Farmer ID, else the Fayda
	type named in the settings (`subject_id_type`)."""
	if is_farmer_id(value):
		return "FARMER_ID"
	configured = frappe.get_cached_doc("A2C OpenG2P Settings").get("subject_id_type")
	# A site set up for Farmer IDs only still sends its Fayda IDs as such.
	return configured if configured and configured != "FARMER_ID" else "FAYDA_FAN"


def normalize_fayda_id(value) -> str:
	"""Compare Fayda IDs by their digits, so "FAN-1234 5678" equals "12345678".

	Same rule as the registry lookup (openg2p_client._fayda_digits). A Farmer ID is
	only trimmed, and so is a value with no digits at all.
	"""
	text = str(value or "").strip()
	if is_farmer_id(text):
		return text
	digits = "".join(ch for ch in text if ch.isdigit())
	return digits or text


def is_same_fayda_id(a, b) -> bool:
	return bool(a) and bool(b) and normalize_fayda_id(a) == normalize_fayda_id(b)


def is_own_id(value, user=None) -> bool:
	"""True when `value` is either ID recorded on the user's farmer profile."""
	row = frappe.db.get_value(
		"A2C Farmer Profile", {"user": user or frappe.session.user}, ["fayda_id", "farmer_id"], as_dict=True
	)
	return bool(row) and is_profile_id(value, row.fayda_id, row.farmer_id)


def is_profile_id(value, fayda_id, farmer_id) -> bool:
	"""True when `value` is the Fayda ID or the Farmer ID of a profile holding these."""
	if is_farmer_id(value) and is_same_fayda_id(value, farmer_id):
		return True
	return is_same_fayda_id(value, fayda_id)


def is_filled_profile(first_name) -> bool:
	"""False for the empty profile a first lookup creates, before consent fills it."""
	return bool(first_name)


def get_own_fayda_id(user=None) -> str | None:
	"""The Fayda ID on `user`'s farmer profile, or None if none is recorded yet."""
	user = user or frappe.session.user
	return frappe.db.get_value("A2C Farmer Profile", {"user": user}, "fayda_id") or None


def ensure_profile(user=None) -> str | None:
	"""The user's farmer profile, created empty if they have none yet.

	Called at sign-in, so every farmer has a profile -- and the User Permission that binds
	them to it -- before they make a request. Names are left blank for the consent webhook
	to fill, hence ignore_mandatory. ignore_permissions: farmers hold no create DocPerm.
	"""
	user = user or frappe.session.user
	profile = frappe.db.get_value("A2C Farmer Profile", {"user": user}, "name")
	if profile or frappe.flags.read_only:
		return profile
	# Savepoint: on Postgres a failed insert aborts the whole transaction.
	frappe.db.savepoint("a2c_ensure_profile")
	try:
		return (
			frappe.get_doc({"doctype": "A2C Farmer Profile", "user": user})
			.insert(ignore_permissions=True, ignore_mandatory=True)
			.name
		)
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		# A concurrent request created it first (`user` is unique).
		frappe.db.rollback(save_point="a2c_ensure_profile")
		return frappe.db.get_value("A2C Farmer Profile", {"user": user}, "name")


def bind_fayda_id(fayda_id, user=None) -> None:
	"""Record `fayda_id` as the user's own. Never overwrites one already recorded.

	Creates the farmer's (empty) profile if they have none yet.
	"""
	user = user or frappe.session.user
	if frappe.flags.read_only or get_own_fayda_id(user):
		return
	profile = ensure_profile(user)
	# db.set_value: an existing profile may predate required fields, and this is a
	# one-column write that must not run the rest of the profile's validation.
	frappe.db.set_value(
		"A2C Farmer Profile", profile, "fayda_id", str(fayda_id).strip(), update_modified=False
	)


def find_profiles_by_fayda_id(fayda_id) -> list[str]:
	"""Names of the farmer profiles holding `fayda_id`: a Fayda ID, compared by digits,
	or a Farmer ID."""
	needle = normalize_fayda_id(fayda_id)
	if not needle:
		return []
	rows = frappe.get_all(
		"A2C Farmer Profile",
		filters={"fayda_id": ("like", f"%{needle}%")},
		fields=["name", "fayda_id"],
	)
	names = [r.name for r in rows if is_same_fayda_id(r.fayda_id, needle)]
	if is_farmer_id(needle):
		numbered = frappe.get_all("A2C Farmer Profile", filters={"farmer_id": needle}, pluck="name")
		names += [name for name in numbered if name not in names]
	return names


def validate_fayda_id_format(fayda_id) -> str:
	"""Normalize and validate `fayda_id` against the configurable pattern in A2C OpenG2P Settings."""
	needle = normalize_fayda_id(fayda_id)
	if is_farmer_id(needle):
		return needle
	settings = frappe.get_cached_doc("A2C OpenG2P Settings")
	pattern = (settings.get("national_id_pattern") or "").strip() or DEFAULT_NATIONAL_ID_PATTERN
	hint = (settings.get("national_id_format_hint") or "").strip() or DEFAULT_NATIONAL_ID_HINT
	if not needle or not re.fullmatch(pattern, needle):
		frappe.throw(_("Enter a Farmer ID, or a Fayda ID that is {0}.").format(hint), frappe.ValidationError)
	return needle


def get_or_create_profile_for_fayda_id(fayda_id) -> str:
	"""The farmer profile for `fayda_id`, created empty if there is none.

	For an agent linking a farmer to a lead: unlike bind_fayda_id the profile has no
	account. The consent webhook later fills the same profile through the lead.
	Never links an already filled or user-bound profile before consent.
	"""
	needle = validate_fayda_id_format(fayda_id)

	# Lock matching rows to prevent concurrent duplicate creation.
	existing = frappe.get_all(
		"A2C Farmer Profile",
		filters={"fayda_id": needle},
		fields=["name", "user", "first_name"],
		for_update=True,
	)
	for row in existing:
		if not row.get("user") and not is_filled_profile(row.get("first_name")):
			return row["name"]

	return (
		frappe.get_doc(
			{
				"doctype": "A2C Farmer Profile",
				"fayda_id": needle,
				"farmer_id": needle if is_farmer_id(needle) else None,
			}
		)
		.insert(ignore_permissions=True, ignore_mandatory=True)
		.name
	)


def refuse_not_own_fayda_id():
	frappe.throw(_(NOT_OWN_FAYDA_ID_MESSAGE), frappe.PermissionError)


def assert_own_fayda_id(fayda_id, user=None) -> None:
	"""Raise PermissionError unless `fayda_id` is one of the user's recorded IDs."""
	if not is_own_id(fayda_id, user):
		refuse_not_own_fayda_id()


# ─── Masking (A2C-610) ────────────────────────────────────────────────────────
# A Development Agent never receives a farmer's full Fayda ID: every API reply to
# one carries it masked, last 4 digits visible. Bank users and the farmer are not
# affected.

FAYDA_MASK_CHAR = "•"
# Fixed width, so the mask does not give away how long the ID is.
FAYDA_MASK = FAYDA_MASK_CHAR * 8
FAYDA_VISIBLE_DIGITS = 4


def mask_fayda_id(value):
	"""`••••••••1234`: a fixed mask and the ID's last 4 digits.

	None and blank values come back unchanged, and so does a value that is already
	masked. An ID of 4 digits or fewer is masked whole, since its last 4 would be all
	of it.
	"""
	if value is None:
		return None
	text = str(value).strip()
	if not text or text.startswith(FAYDA_MASK_CHAR):
		return text
	digits = normalize_fayda_id(text)
	if len(digits) <= FAYDA_VISIBLE_DIGITS:
		return FAYDA_MASK
	return FAYDA_MASK + digits[-FAYDA_VISIBLE_DIGITS:]


def hides_fayda_id(user=None) -> bool:
	"""True when `user` (default: the caller) may only see masked Fayda IDs:
	Development Agents (no farmer profile, no bank binding, not platform admin)."""
	user = user or frappe.session.user
	if get_user_farmer_profile(user) or get_user_bank(user) or is_platform_admin(user):
		return False
	return works_leads_only(frappe.get_roles(user))


def redact_fayda_ids(data, fayda_ids):
	"""A copy of `data` (any JSON value) with every occurrence of `fayda_ids` masked.

	For the stored registry message (farmer_data), which carries the ID under keys
	this app does not control. A value matches when its digits equal an ID's digits,
	so "FAN-1234…" and an integer both count; a string that contains an ID among
	other text has that part masked.
	"""
	ids = {}
	for fayda_id in fayda_ids or ():
		text = str(fayda_id or "").strip()
		digits = "".join(ch for ch in text if ch.isdigit())
		# An ID with no digits, or too short to mask, cannot be matched safely.
		if len(digits) > FAYDA_VISIBLE_DIGITS:
			ids[digits] = text
	if not ids:
		return data
	return _redact(data, ids)


def _redact(value, ids: dict):
	if isinstance(value, dict):
		return {key: _redact(item, ids) for key, item in value.items()}
	if isinstance(value, list):
		return [_redact(item, ids) for item in value]
	if isinstance(value, bool) or not isinstance(value, str | int):
		return value
	text = str(value)
	# The ID inside other text: mask just that part, keep the rest.
	for digits, raw in ids.items():
		for form in (raw, digits):
			if form in text:
				text = text.replace(form, mask_fayda_id(digits))
	if text != str(value):
		return text
	# The ID written another way ("1234 5678 …", an integer): mask the whole value.
	if "".join(ch for ch in text if ch.isdigit()) in ids:
		return mask_fayda_id(text)
	return value
