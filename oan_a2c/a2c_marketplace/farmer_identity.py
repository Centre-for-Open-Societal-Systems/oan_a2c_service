"""A farmer's own Fayda ID, and the check that a farmer acts only for themselves (A2C-563).

A signed-in farmer can only look up, raise consent for, and apply as the person
behind their own Fayda ID. That ID is kept on the User (`a2c_fayda_id`) and is
set by the first registry lookup that finds it. Farmers whose consent was
approved before this field existed are covered by their profile's ID, which came
from the registry record they consented with.

Development Agents act for farmers through a lead and are not limited by this.
"""

import frappe
from frappe import _

from oan_a2c.a2c_marketplace.permissions import NotOwnFaydaId

FAYDA_ID_FIELD = "a2c_fayda_id"

# One message for "someone else's ID" and "not in the registry", so the answer
# never tells a farmer whether another person exists.
NOT_OWN_FAYDA_ID_MESSAGE = "You can only apply for yourself."


def normalize_fayda_id(value) -> str:
	"""Compare Fayda IDs by their digits, so "FAN-1234 5678" equals "12345678".

	Same rule as the registry lookup (openg2p_client._fayda_digits). A value with
	no digits at all falls back to its trimmed text.
	"""
	text = str(value or "").strip()
	digits = "".join(ch for ch in text if ch.isdigit())
	return digits or text


def get_own_fayda_id(user=None) -> str | None:
	"""The Fayda ID recorded for `user`, or None if none is recorded yet."""
	user = user or frappe.session.user
	stored = frappe.db.get_value("User", user, FAYDA_ID_FIELD)
	if stored:
		return stored

	profile = frappe.db.get_value(
		"A2C Farmer Profile", {"user": user}, ["id_type", "id_number"], as_dict=True
	)
	if profile and profile.id_type == "uid" and profile.id_number:
		bind_fayda_id(profile.id_number, user)
		return profile.id_number
	return None


def bind_fayda_id(fayda_id, user=None) -> None:
	"""Record `fayda_id` as the user's own. Never overwrites one already recorded."""
	user = user or frappe.session.user
	if frappe.flags.read_only or frappe.db.get_value("User", user, FAYDA_ID_FIELD):
		return
	# db.set_value: the field is set_only_once, and a User save would run unrelated
	# validation (password policy, role checks) for what is a single column write.
	frappe.db.set_value("User", user, FAYDA_ID_FIELD, str(fayda_id).strip(), update_modified=False)


def is_same_fayda_id(a, b) -> bool:
	return bool(a) and bool(b) and normalize_fayda_id(a) == normalize_fayda_id(b)


def refuse_not_own_fayda_id():
	frappe.throw(_(NOT_OWN_FAYDA_ID_MESSAGE), NotOwnFaydaId)


def assert_own_fayda_id(fayda_id, user=None) -> None:
	"""Raise NotOwnFaydaId unless `fayda_id` is the user's recorded Fayda ID."""
	if not is_same_fayda_id(get_own_fayda_id(user), fayda_id):
		refuse_not_own_fayda_id()
