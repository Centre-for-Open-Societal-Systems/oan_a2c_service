"""Rewrite the internal account ids saved in history text ("Updated by: <hash>@iam.internal")."""

import re

import frappe

from oan_a2c.api.auth import _SYNTHETIC_USER_DOMAINS, resolve_user_emails

_INTERNAL_ID = re.compile(
	r"[\w.+-]+(?:" + "|".join(re.escape(domain) for domain in _SYNTHETIC_USER_DOMAINS) + ")"
)
_DOCTYPES = (
	"A2C Lead Audit Event",
	"A2C Loan Application Audit Event",
	"A2C Loan Product Audit Event",
)


def execute():
	for doctype in _DOCTYPES:
		events = frappe.get_all(  # bank-scope-exempt: a migration rewrites every bank's history
			doctype,
			or_filters=[["event_description", "like", f"%{domain}%"] for domain in _SYNTHETIC_USER_DOMAINS],
			fields=["name", "event_description"],
		)
		for event in events:
			labels = resolve_user_emails(_INTERNAL_ID.findall(event.event_description))
			description = _INTERNAL_ID.sub(lambda m: labels.get(m[0], m[0]), event.event_description)
			if description != event.event_description:
				frappe.db.set_value(
					doctype, event.name, "event_description", description, update_modified=False
				)
