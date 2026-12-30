"""The A2C Lead status vocabulary.

Nobody types a lead's status except a helpdesk rejecting it. The system moves it:

  Active -> Verified (the farmer's consent is approved and its data fetched)
         -> Assigned to ... (the lead has an agent: a helpdesk assigns it, or the agent
            who created it already holds it)
         -> Loan <state> (the state of its loan application, as the loan moves; one per
            A2C Loan Application Workflow state after the draft, so a state added there
            appears here too)
  any state before a loan -> Rejected (whoever holds `reject`)
  Active -> Duplicate (during verification, if the farmer already has an open lead
            without a loan application)

The funnel states are constants; the loan states are read from the loan workflow, so they
are functions.
"""

from oan_a2c.a2c_marketplace.loan_workflow import pipeline_states, terminal_states

ACTIVE = "Active"
ASSIGNED_BANK_AGENT = "Assigned to Bank Agent"
ASSIGNED_DEVELOPMENT_AGENT = "Assigned to Development Agent"
VERIFIED = "Verified"
REJECTED = "Rejected"
DUPLICATE = "Duplicate"

FUNNEL_STATUSES = (
	ACTIVE,
	ASSIGNED_BANK_AGENT,
	ASSIGNED_DEVELOPMENT_AGENT,
	VERIFIED,
	REJECTED,
	DUPLICATE,
)
ASSIGNED_STATUSES = (ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT)
# Verified, with or without an agent: consent is settled and no loan has started.
VERIFIED_STATUSES = (VERIFIED, *ASSIGNED_STATUSES)

LOAN_STATUS_PREFIX = "Loan "


def lead_status_for_loan(loan_state: str) -> str:
	"""The lead status that follows a loan application at `loan_state`."""
	return f"{LOAN_STATUS_PREFIX}{loan_state}"


def loan_statuses() -> tuple[str, ...]:
	return tuple(lead_status_for_loan(state) for state in pipeline_states())


def lead_statuses() -> tuple[str, ...]:
	return (*FUNNEL_STATUSES, *loan_statuses())


def locked_statuses() -> tuple[str, ...]:
	"""Closed or on a loan: the lead is out of the funnel (its phone number is free for a new
	lead, and nothing more is added to it)."""
	return (REJECTED, DUPLICATE, *loan_statuses())


def terminal_lead_statuses() -> tuple[str, ...]:
	"""Rejected, Duplicate, or on a terminal loan state (e.g. Loan Disbursed, Loan Rejected).

	Schedule Visit, Credit Information, and Consent remain allowed until the lead
	reaches one of these statuses.
	"""
	return (REJECTED, DUPLICATE, *(lead_status_for_loan(state) for state in terminal_states()))


def consent_locked_statuses() -> tuple[str, ...]:
	"""Deprecated alias kept for backwards compatibility; use terminal_lead_statuses()."""
	return terminal_lead_statuses()
