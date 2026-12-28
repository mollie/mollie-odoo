# -*- coding: utf-8 -*-

from odoo import http
from odoo.http import request

from odoo.addons.payment.controllers.payment_status import PaymentStatus
from odoo.addons.payment.controllers.portal import PaymentPortal


class MolliePaymentPortal(PaymentPortal):

    @staticmethod
    def _validate_transaction_kwargs(kwargs, additional_allowed_keys=()):
        if kwargs.get('provider_id'):
            provider_id = request.env['payment.provider'].sudo().browse(int(kwargs['provider_id']))
            if provider_id.code == 'mollie':
                if isinstance(additional_allowed_keys, tuple):
                    additional_allowed_keys += ('mollie_card_token', 'mollie_payment_issuer')
                if isinstance(additional_allowed_keys, set):
                    additional_allowed_keys.update(['mollie_card_token', 'mollie_payment_issuer'])
        super(MolliePaymentPortal, MolliePaymentPortal)._validate_transaction_kwargs(kwargs, additional_allowed_keys=additional_allowed_keys)

    def _create_transaction(
        self, provider_id, payment_method_id, token_id, amount, currency_id, partner_id, flow,
        tokenization_requested, landing_route, reference_prefix=None, is_validation=False,
        custom_create_values=None, **kwargs
    ):
        mollie_custom_create_values = {
            "mollie_card_token": kwargs.pop("mollie_card_token", None),
            "mollie_payment_issuer": kwargs.pop("mollie_payment_issuer", None),
        }
        custom_create_values = custom_create_values or {}
        custom_create_values.update(mollie_custom_create_values)
        return super()._create_transaction(
            provider_id, payment_method_id, token_id, amount, currency_id, partner_id, flow,
            tokenization_requested, landing_route, reference_prefix=reference_prefix, is_validation=is_validation,
            custom_create_values=custom_create_values, **kwargs
        )


class MollieQrController(PaymentStatus):
    """Status polling for the Mollie QR checkout dialog."""

    @http.route('/payment/mollie/qr/status', type='jsonrpc', auth='public')
    def mollie_qr_status(self):
        """Return the status of the session-monitored payment transaction.

        :return: Status values used by the QR dialog to decide when to redirect
        :rtype: dict
        """
        monitored_tx = self._get_monitored_transaction()
        if monitored_tx.payment_data_ids:
            request.env['payment.transaction']._run_processing()
        return {
            'provider_code': monitored_tx.provider_code,
            'state': monitored_tx.state,
            'landing_route': monitored_tx.landing_route,
        }
