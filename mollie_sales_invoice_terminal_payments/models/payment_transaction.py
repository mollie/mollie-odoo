# -*- coding: utf-8 -*-

from odoo import models, fields
from werkzeug import urls

from odoo.addons.payment.const import CURRENCY_MINOR_UNITS
from odoo.addons.payment_mollie import const
from odoo.addons.payment_mollie.controllers.main import MollieController


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    terminal_id = fields.Many2one('mollie.payments.terminal')

    def _mollie_terminal_api_make_payment_request(self):
        payload = self._mollie_terminal_prepare_payment_payload()
        payment_data = self._send_api_request('POST', '/payments', json=payload)

        self.provider_reference = payment_data.get('id')
        return payment_data

    def _mollie_terminal_prepare_payment_payload(self):
        base_url = self.provider_id.get_base_url()
        webhook_url = urls.url_join(base_url, MollieController._webhook_url)
        decimal_places = CURRENCY_MINOR_UNITS.get(
            self.currency_id.name, self.currency_id.decimal_places
        )
        metadata = {'transaction_id': self.id}

        if self.sale_order_ids:
            metadata['order_id'] = self.sale_order_ids.ids
        elif self.invoice_ids:
            metadata['invoice_id'] = self.invoice_ids.ids

        return {
            'description': self.reference,
            'amount': {
                'currency': self.currency_id.name,
                'value': f"{self.amount:.{decimal_places}f}",
            },
            'method': [const.PAYMENT_METHODS_MAPPING.get(
                self.payment_method_code, self.payment_method_code
            )],
            'terminalId': self.terminal_id.terminal_id,
            'webhookUrl': f'{webhook_url}?ref={self.reference}',
            'metadata': metadata,
        }

    def _process(self, provider_code, payment_data):
        tx = super()._process(provider_code, payment_data)

        # We post process immediately for terminal payments
        tx.filtered(
            lambda t: t.provider_code == 'mollie'
            and t.terminal_id
            and t.payment_method_code == 'pointofsale'
            and t.state == 'done'
            and not t.is_post_processed
        )._post_process()
        return tx
