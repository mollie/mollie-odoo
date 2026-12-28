# -*- coding: utf-8 -*-

from odoo import fields, models


class MollieSyncWizard(models.TransientModel):
    _name = 'mollie.sync.wizard'
    _description = 'Mollie Sync Wizard'

    provider_id = fields.Many2one('payment.provider', required=True)
    override_metadata = fields.Boolean(
        default=False,
        string='Override Metadata',
        help="Also replace the names and icons of the existing payment methods with Mollie's.",
    )

    def action_confirm(self):
        self.ensure_one()
        self.env['payment.method'].with_context(override_metadata=self.override_metadata)._sync_mollie_methods(self.provider_id)
