"""Rebuild A2C Lead Workflow to add the Duplicate state and the system transition
from Active to Duplicate (used when verifying a lead whose farmer already has an
open lead without a loan application)."""

from oan_a2c.a2c_marketplace.lead_workflow import install_lead_workflow


def execute():
	install_lead_workflow()
