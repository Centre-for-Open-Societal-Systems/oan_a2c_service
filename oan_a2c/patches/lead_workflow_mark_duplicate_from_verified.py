"""Rebuild A2C Lead Workflow to allow helpdesk roles to mark verified leads as Duplicate."""

from oan_a2c.a2c_marketplace.lead_workflow import install_lead_workflow


def execute():
	install_lead_workflow()
