"""The A2C Lead status vocabulary.

Nobody types a lead's status except a helpdesk rejecting it. The system moves it:

  Active -> Verified (the farmer's consent is approved and its data fetched)
         -> Assigned - to ... (the lead has an agent: a helpdesk assigns it, or the agent
            who created it already holds it)
         -> Loan Application In Review / Loan Disbursed / Loan Rejected (the loan's
            archetype state, as a bank or Development Agent moves the loan)
  any state before a loan -> Rejected (a helpdesk)
"""

ACTIVE = "Active"
ASSIGNED_BANK_AGENT = "Assigned - to Bank Agent"
ASSIGNED_DEVELOPMENT_AGENT = "Assigned - to Development Agent"
VERIFIED = "Verified"
REJECTED = "Rejected"
LOAN_IN_REVIEW = "Loan Application In Review"
LOAN_APPROVED = "Loan Approved"
LOAN_REJECTED = "Loan Rejected"
LOAN_DISBURSED = "Loan Disbursed"

LEAD_STATUSES = (
	ACTIVE,
	ASSIGNED_BANK_AGENT,
	ASSIGNED_DEVELOPMENT_AGENT,
	VERIFIED,
	REJECTED,
	LOAN_IN_REVIEW,
	LOAN_APPROVED,
	LOAN_REJECTED,
	LOAN_DISBURSED,
)

ASSIGNED_STATUSES = (ASSIGNED_BANK_AGENT, ASSIGNED_DEVELOPMENT_AGENT)
# Verified, with or without an agent: consent is settled and no loan has started.
VERIFIED_STATUSES = (VERIFIED, *ASSIGNED_STATUSES)
LOAN_STATUSES = (LOAN_IN_REVIEW, LOAN_APPROVED, LOAN_REJECTED, LOAN_DISBURSED)
# Closed or on a loan: the lead is out of the funnel (its phone number is free for a new
# lead, and nothing more is added to it).
LOCKED_STATUSES = (REJECTED, *LOAN_STATUSES)
# From verification onward the lead's inputs are settled: no new consent request may be
# added to it (A2C-561).
VERIFIED_OR_LATER_STATUSES = (*VERIFIED_STATUSES, *LOCKED_STATUSES)

# The lead status that follows a loan application reaching an archetype state. Nothing
# maps to Loan Approved: no archetype means it.
LEAD_STATUS_BY_LOAN_STATE = {
	"In Transition": LOAN_IN_REVIEW,
	"Completed": LOAN_DISBURSED,
	"Rejected": LOAN_REJECTED,
}
