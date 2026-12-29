"""Rebuild A2C Lead Workflow to add the system transition from non-terminal loan
statuses back to Verified (used when a loan application moves to another lead)."""

from oan_a2c.a2c_marketplace.lead_workflow import install_lead_workflow


def execute():
	install_lead_workflow()
