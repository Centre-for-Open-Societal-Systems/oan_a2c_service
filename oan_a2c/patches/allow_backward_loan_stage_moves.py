"""Rebuild A2C Loan Application and Lead workflows so Submitted, In Review and Approved
can move between one another in any direction while Disbursed and Rejected stay final."""

from oan_a2c.a2c_marketplace.lead_workflow import install_lead_workflow
from oan_a2c.a2c_marketplace.loan_workflow import install_loan_workflow


def execute():
	install_loan_workflow()
	install_lead_workflow()
