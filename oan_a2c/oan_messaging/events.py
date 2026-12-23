"""Credit (A2C) farmer SMS: events and texts.

A2C owns which events reach the farmer; the texts are Notification records. Sending (outbox, keys,
dispatch, status) belongs to ``oan_messaging_service``; see ``notify.py``.

======================  ===================================================================
Event                   Raised by
======================  ===================================================================
application_submitted   ``api/v1/farmer/applications.py`` ``submit_application``
stage_changed           ``api/v1/loan_applications.py`` ``update_loan_status`` (an undecided state)
application_approved    same, when the stage label (or the state, with no stage) is "Approved"
application_rejected    same, to a terminal state styled Danger (Rejected)
loan_disbursed          same, to a terminal state styled Success **only** when the stage label
                        (or the state) is "Disbursed"
application_completed   same, to a terminal Success state under any other label: a neutral
                        notice, because a bank may close before paying out
visit_scheduled         A2C Visit Schedule inserted with status Scheduled
visit_cancelled         A2C Visit Schedule status changed to Cancelled
lead_assigned           A2C Lead's ``assigned_to`` set, with no upcoming visit; to the agent
lead_assigned_visit     same with an upcoming visit, or a visit scheduled on an assigned lead;
                        to the agent. A visit on an unassigned lead sends the agent nothing
======================  ===================================================================

The wording is a core Notification per event, seeded by ``setup/notifications.py`` and
editable on the desk; see there for the rules every text follows.
"""

from __future__ import annotations

from datetime import datetime, timedelta

#: OAN accepts an expiry at most 7 days ahead; stay a little inside it.
MAX_EXPIRY_HORIZON = timedelta(days=7)
EXPIRY_SAFETY_MARGIN = timedelta(minutes=5)


def event_for_transition(new_status: str, stage_label: str | None) -> str | None:
	"""Map an application status or stage change to a farmer event (``None``: no SMS).

	``new_status`` is the application's loan workflow state after the transition;
	``stage_label`` is the bank-defined stage. What the state means is read off the
	workflow (loan_workflow.py); "Approved" and "Disbursed" are matched by the stage label,
	or by the state's name when the bank has no stage for it.
	"""
	from oan_a2c.a2c_marketplace.loan_workflow import pending_states, rejected_states, successful_states

	label = (stage_label or new_status or "").strip().lower()
	if new_status in rejected_states():
		return "application_rejected"
	if new_status in successful_states():
		return "loan_disbursed" if label == "disbursed" else "application_completed"
	if new_status in pending_states():
		return "application_approved" if label == "approved" else "stage_changed"
	return None


def visit_deadline(visit_starts_at: datetime, now: datetime) -> datetime | None:
	"""A visit message is useless after the visit starts. Capped inside OAN's expiry
	horizon; ``None`` when the visit has already started."""
	deadline = min(visit_starts_at, now + MAX_EXPIRY_HORIZON - EXPIRY_SAFETY_MARGIN)
	return deadline if deadline > now else None
