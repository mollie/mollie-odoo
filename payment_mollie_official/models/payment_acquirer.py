# -*- coding: utf-8 -*-

import logging

from werkzeug import urls
from odoo.http import request
from odoo import fields, models, service
from odoo.exceptions import ValidationError
from odoo.addons.payment_mollie_official import const
from odoo.addons.payment import utils as payment_utils
from odoo.tools.translate import LazyTranslate
from odoo.addons.payment.const import CURRENCY_MINOR_UNITS, REPORT_REASONS_MAPPING
from odoo.addons.payment.controllers.portal import PaymentPortal

_logger = logging.getLogger(__name__)

_lt = LazyTranslate(__name__, default_lang='en_US')
REPORT_REASONS_MAPPING.update({'incompatible_by_mollie': _lt("incompatible by mollie")})


class PaymentProviderMollie(models.Model):
    _inherit = 'payment.provider'

    # removed required_if_provider becasue we do not want to add production key during testing
    mollie_api_key = fields.Char(required_if_provider=False, groups="base.group_system")
    mollie_api_key_test = fields.Char(string="Test API key", groups="base.group_system")
    mollie_profile_id = fields.Char("Mollie Profile ID", groups="base.group_system")

    mollie_use_components = fields.Boolean(string='Mollie Components', default=True)
    mollie_rounding_adjustment = fields.Boolean(string="Rounding Adjustment")
    rounding_line_description = fields.Char(string="Rounding Line Description", translate=True)

    def _find_available_providers(self, company_id, partner_id, amount, **kwargs):
        """ Override of `payment` to hand the amount to `_find_available_payment_methods`,
        which core calls on the returned providers without it. """
        providers = super()._find_available_providers(company_id, partner_id, amount, **kwargs)
        return providers.with_context(mollie_amount=amount)

    def _find_available_payment_methods(
        self, partner_id, *, currency_id=None, force_tokenization=False, report=None, **kwargs
    ):
        """ Override of `payment` to hide the Mollie methods that Mollie would refuse.

        Each Mollie provider is asked, with its own API key and so for its own profile, which
        methods are enabled for this amount, currency, billing country and sequence type.
        See https://docs.mollie.com/reference/list-methods.
        """
        payment_methods = super()._find_available_payment_methods(
            partner_id, currency_id=currency_id, force_tokenization=force_tokenization,
            report=report, **kwargs
        )
        super_mollie_pms = payment_methods.filtered(lambda pm: pm.provider_id.code == 'mollie')

        if not super_mollie_pms:
            return payment_methods

        params = {'includeWallets': 'applepay'}
        http_params = request.params if request else {}

        allowed_mollie_pms = super_mollie_pms
        currency = self.env['res.currency'].browse(currency_id) or self.env.company.currency_id
        amount = self.env.context['mollie_amount']  # Set by `_find_available_providers`.

        billing_partner = self.env['res.partner'].browse(partner_id)    # default later updated by order or invoice if present

        order = invoice = is_subscription = voucher_categories = False

        # Sale order
        if order_id := PaymentPortal._cast_as_int(kwargs.get('sale_order_id')):
            order = self.env['sale.order'].sudo().browse(order_id).exists()
        if order:
            billing_partner = order.partner_invoice_id
            # Same test as `payment.transaction._mollie_is_subscription`.
            is_subscription = order._fields.get('is_subscription') and (
                order.is_subscription or order.subscription_id.is_subscription
            )

            voucher_categories = order.order_line.product_id.product_tmpl_id._get_mollie_voucher_category()

        # Invoice: in kwargs for payment links, in the route for the invoice page
        if invoice_id := PaymentPortal._cast_as_int(kwargs.get('invoice_id') or http_params.get('invoice_id')):
            invoice = self.env['account.move'].sudo().browse(invoice_id).exists()
        if invoice:
            billing_partner = invoice.partner_id
            is_subscription = invoice.line_ids._fields.get('subscription_id') and invoice.line_ids.subscription_id

            # The invoice page passes the invoice total, not the amount being paid.
            amount = PaymentPortal._cast_as_float(http_params.get('amount')) or invoice.amount_residual

        # Amount, with the currency's ISO decimals (none for JPY)
        decimals = CURRENCY_MINOR_UNITS.get(currency.name, currency.decimal_places)
        params['amount'] = {'value': f'{amount:.{decimals}f}', 'currency': currency.name}

        # Partial payment: the transaction only sends the real lines (needed by pay-later methods) for the full amount
        document = order or invoice
        if document and currency.compare_amounts(amount, document.amount_total):
            allowed_mollie_pms = allowed_mollie_pms.filtered(
                lambda pm: pm.code not in const.NON_PARTIAL_PAYMENT_METHODS
            )

        # Address details
        if billing_partner.country_id:
            params['billingCountry'] = billing_partner.country_id.code

        # Saved payment methods
        if force_tokenization:
            if is_subscription:
                params['sequenceType'] = 'first'  # Sync flags may be stale; Mollie checks the profile live.
            else:
                # Outside subscriptions, cards are saved with `storeCredentials`,
                # which needs a Mollie Components card token.
                allowed_mollie_pms = allowed_mollie_pms.filtered(
                    lambda pm: pm.code == 'card' and pm.provider_id.mollie_use_components
                )

        # Vouchers
        if voucher_categories:
            params['orderLineCategories'] = ','.join(voucher_categories)
        else:
            allowed_mollie_pms = allowed_mollie_pms.filtered(lambda pm: pm.code != 'voucher')

        # Ask Mollie, per provider (each has its own API key)
        available_pms = self.env['payment.method']
        mollie_issuers = {}
        for provider, provider_pms in allowed_mollie_pms.grouped('provider_id').items():
            try:
                enabled_methods = provider._api_mollie_get_active_payment_methods(extra_params=params)
            except ValidationError as error:  # Mollie is down or the key is wrong: paying would fail too.
                _logger.warning("Mollie: hiding the methods of provider %s: %s", provider.id, error)
                continue
            for pm in provider_pms.filtered(lambda pm: pm.code in enabled_methods):
                available_pms |= pm
                issuer_codes = [issuer['id'] for issuer in enabled_methods[pm.code].get('issuers') or []]
                if issuer_codes:
                    mollie_issuers[pm.id] = pm.brand_ids.filtered(
                        lambda brand: brand.active and brand.code in issuer_codes
                    ).ids

        unavailable_pms = super_mollie_pms - available_pms
        payment_utils.add_to_report(
            report, unavailable_pms, available=False, reason=REPORT_REASONS_MAPPING['incompatible_by_mollie'],
        )
        return (payment_methods - unavailable_pms).with_context(mollie_issuers=mollie_issuers)

    # ----------------
    # PAYMENT FEATURES
    # ----------------

    def _compute_feature_support_fields(self):
        """ Override of `payment` to enable additional features. """
        super()._compute_feature_support_fields()
        # support tokenization is enabled by default in payment_mollie module.
        self.filtered(lambda p: p.code == 'mollie').update({
            'support_refund': 'partial',
            'support_manual_capture': 'partial',
        })

    # --------------
    # ACTION METHODS
    # --------------

    def action_sync_mollie(self):
        """ This method will sync mollie methods and translations via API """
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Sync Mollie Payment Methods',
            'res_model': 'mollie.sync.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_provider_id': self.id,
            }
        }

    # -----------
    # API methods
    # -----------

    def _api_mollie_get_active_payment_methods(self, extra_params=None, all_methods=None):
        """ Get method data from the mollie. It will return the methods
        that are enabled in the Mollie.
        :param dict extra_params: Optional parameters which are passed to mollie during API call
        :return: details of enabled methods
        :rtype: dict
        """
        result = {}
        extra_params = extra_params or {}
        endpoint = '/methods/all' if all_methods else '/methods'
        params = {'include': 'issuers', **extra_params}

        methods_response = self._send_api_request('GET', endpoint, params=params)
        if methods_response and methods_response.get('count'):
            for method in methods_response['_embedded']['methods']:
                # Map Mollie method IDs to Odoo payment method codes (e.g. 'creditcard' -> 'card').
                odoo_code = const.MOLLIE_TO_ODOO_METHODS_MAPPING.get(method['id'], method['id'])
                result[odoo_code] = method
        return result

    def _api_mollie_get_payment_data(self, transaction_reference, force_payment=False):
        """ Fetch Mollie payment or legacy order data for a transaction reference.

        Supports both Payments API (`tr_...`) and deprecated Orders API (`ord_...`)
        references. When `force_payment` is True and an order record is returned,
        fetches its underlying payment record instead.

        :param str transaction_reference: Mollie payment (`tr_...`) or order (`ord_...`) reference
        :param bool force_payment: Whether to resolve an order to its underlying payment record
        :return: Mollie payment or order payload (empty dict if reference is missing)
        :rtype: dict
        """
        if not transaction_reference:
            return {}

        mollie_data = {}

        # Order API deprecated remove the order support in future version
        if transaction_reference.startswith('ord_'):
            mollie_data = self._send_api_request('GET', f'/orders/{transaction_reference}', params={'embed': 'payments'})
        if transaction_reference.startswith('tr_'):    # This is not used
            mollie_data = self._send_api_request('GET', f'/payments/{transaction_reference}')
        if not force_payment:
            return mollie_data

        if mollie_data['resource'] == 'order':
            payments = mollie_data.get('_embedded', {}).get('payments', [])
            if payments:
                # No need to handle multiple payment for same order as we create new order for each failed transaction
                payment_id = payments[0]['id']
                mollie_data = self._send_api_request('GET', f'/payments/{payment_id}')
        return mollie_data

    def _api_mollie_create_customer_id(self, partner):
        """ Create a customer record in Mollie for the given partner.

        :param recordset partner: `res.partner` record to register as a Mollie customer
        :return: Mollie customer response payload (including `id`)
        :rtype: dict
        """
        customer_data = {'name': partner.name, 'metadata': {'odoo_user_id': self.env.user.id}}
        if partner.email:
            customer_data['email'] = partner.email
        return self._send_api_request('POST', '/customers', json=customer_data)

    def _api_mollie_refund(self, amount, currency, payment_reference):
        """ Create a refund on Mollie for the given payment.

        :param float amount: Amount to refund
        :param str currency: ISO 4217 currency code (e.g. 'EUR')
        :param str payment_reference: Mollie payment ID to refund (e.g. 'tr_...')
        :return: Mollie refund response payload
        :rtype: dict
        """
        refund_data = {'amount': {'value': "%.2f" % amount, 'currency': currency}}
        return self._send_api_request('POST', f'/payments/{payment_reference}/refunds', json=refund_data)

    def _api_mollie_sync_refund(self, payment_reference):
        """ Get data for the refund from mollie.
        :param str payment_reference: refund payment reference
        :return: details of refund record
        :rtype: dict
        """
        return self._send_api_request('GET', f'/payments/{payment_reference}/refunds')

    def _api_get_customer_data(self, customer_id):
        """ Create the customer id for currunt user inside the mollie.
        :param str customer_id: customer_id in mollie
        :rtype: dict
        """
        return self._send_api_request('GET', f'/customers/{customer_id}')

    def _api_mollie_get_capture_data(self, payment_reference):
        """ Fetch capture records based `payment_reference`. It is used
        to verify child transaction's state after capture the payment.
        :param str payment_reference: payment reference
        :return: details of capture records
        :rtype: dict
        """
        return self._send_api_request('GET', f'/payments/{payment_reference}/captures')

    def _api_mollie_sync_capture(self, payment_reference, capture_data):
        """ Capture amount from mollie
        :param str payment_reference: order record reference
        :param dict capture_data: captured amount data
        :rtype: dict
        """
        return self._send_api_request('POST', f'/payments/{payment_reference}/captures', json=capture_data)

    def _api_mollie_void_remaining_payment(self, payment_reference):
        """ Void remaining amount from mollie
        :param str payment_reference: order record reference
        :rtype: bool
        """
        return self._send_api_request('POST', f'/payments/{payment_reference}/release-authorization')

    # -------------------------
    # Helper methods for mollie
    # -------------------------

    def _send_api_request(
        self, method, endpoint, *, params=None, data=None, json=None, reference=None, **kwargs
    ):
        """ Inherited method to populate query strings. """
        if self.code == 'mollie' and params:
            params = self._mollie_generate_querystring(params)
        return super()._send_api_request(method, endpoint, params=params, data=data, json=json, reference=reference, **kwargs)

    def _mollie_generate_querystring(self, params):
        """ Mollie uses dictionaries in querystrings with square brackets like this
        https://api.mollie.com/v2/methods?amount[value]=125.91&amount[currency]=EUR
        :param dict params: parameters which needs to be converted in mollie format
        :return: querystring in mollie's format
        :rtype: string
        """
        if not params:
            return None
        parts = []
        for param, value in sorted(params.items()):
            if not isinstance(value, dict):
                parts.append(urls.url_encode({param: value}))
            else:
                # encode dictionary with square brackets
                for key, sub_value in sorted(value.items()):
                    composed = f"{param}[{key}]"
                    parts.append(urls.url_encode({composed: sub_value}))
        if parts:
            return "&".join(parts)

    def _get_all_mollie_methods_codes(self):
        """ Return list of method codes for mollie.
        :return: list of method codes
        :rtype: list
        """
        return self.search([('code', '=', 'mollie')]).mapped('payment_method_ids.code')

    def _mollie_get_customer_id(self, partner):
        """ Get or create a Mollie customer ID for the given partner.

        Checks existing payment.token records from Mollie for the partner to
        retrieve a customer ID. Validates it via API and creates a new one if
        no valid ID is found.

        :param recordset partner: res.partner record
        :return: Mollie customer ID or False
        :rtype: str or False
        """
        self.ensure_one()
        existing_token = self.env['payment.token'].sudo().search([
            ('partner_id', '=', partner.id),
            ('provider_id', '=', self.id),
            ('company_id', '=', self.company_id.id),
            ('mollie_customer_id', '!=', False),
        ], limit=1, order='create_date desc')

        if existing_token and self._mollie_validate_customer_id(existing_token.mollie_customer_id):
            return existing_token.mollie_customer_id

        customer_data = self._api_mollie_create_customer_id(partner)
        if customer_data and customer_data.get('id'):
            return customer_data['id']
        return False

    def _mollie_validate_customer_id(self, customer_id):
        """ Check via Mollie's API whether a stored customer ID is still valid.

        Valid Mollie customer payloads do not contain a `status` key, whereas
        deleted or unknown customers either raise a `ValidationError` from
        `_send_api_request` or include an HTTP `status`.

        :param str customer_id: Mollie customer ID (`cst_...`) to verify
        :return: True if the customer exists and is usable, False otherwise
        :rtype: bool
        """
        self.ensure_one()
        if not customer_id:
            return False
        try:
            customer_data = self._api_get_customer_data(customer_id)
        except ValidationError as error:
            _logger.warning("Mollie: failed to validate customer %s: %s", customer_id, error)
            return False
        return bool(customer_data and not customer_data.get('status'))

    # === REQUEST HELPERS === #

    def _build_request_headers(self, *args, **kwargs):
        """ Inherited the request header to populate mollie api key. """
        headers = super()._build_request_headers(*args, **kwargs)
        if self.code != 'mollie':
            return headers

        if not self.is_live:
            headers['Authorization'] = f'Bearer {self.mollie_api_key_test}'

        # User agent strings used by mollie to find issues in integration
        odoo_version = service.common.exp_version()['server_version']
        mollie_extended_app_version = self.env.ref('base.module_payment_mollie_official').installed_version
        headers['User-Agent'] = f'Odoo/{odoo_version} MollieOdoo/{mollie_extended_app_version}'
        return headers

    def _parse_response_content(self, response, **kwargs):
        """Override of `payment` to parse the response content."""
        if self.code == 'mollie' and response.status_code in [202, 204]:
            return True
        return super()._parse_response_content(response, **kwargs)