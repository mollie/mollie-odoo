# -*- coding: utf-8 -*-

import pprint
import logging
import phonenumbers
from werkzeug import urls

from odoo.addons.payment_mollie_official import const
from odoo.exceptions import ValidationError, UserError

from odoo import _, api, fields, models, tools

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    mollie_payment_issuer = fields.Char()
    mollie_card_token = fields.Char()
    mollie_reminder_payment_id = fields.Many2one('account.payment', string="Mollie Reminder Payment", readonly=True)
    mollie_origin_payment_reference = fields.Char()

    def _apply_updates(self, payment_data):
        """Override of `payment` to update the transaction based on the payment data."""
        if self.provider_code != 'mollie':
            return super()._apply_updates(payment_data)

        payment_links = payment_data.get('_links', {})
        payment_reference = payment_data['id']

        if payment_links.get('refunds'):
            self._process_refund_transactions_status(payment_reference)

        if self.state == 'done':
            return

        payment_status = payment_data.get('status')

        if payment_links.get('captures') and payment_data.get('amountCaptured') and float(payment_data['amountCaptured']['value']) > 0.0:
            self._process_capture_transactions_status(payment_reference, payment_status)
            if payment_status != 'paid' or payment_status == 'paid' and self.state == 'done':
                return

        return super()._apply_updates(payment_data)

    def _extract_token_values(self, payment_data):
        """Override of `payment` to extract the token values from the payment data."""
        if self.provider_code != 'mollie':
            return super()._extract_token_values(payment_data)

        token_values = super()._extract_token_values(payment_data)
        if not token_values:
            return token_values
        token_values['mollie_is_oneoff_token'] = payment_data.get('sequenceType') != 'first'
        return token_values

    def _get_specific_rendering_values(self, processing_values):
        """ Override of payment to return Mollie-specific rendering values.

        Note: self.ensure_one() from `_get_processing_values`

        :param dict processing_values: The generic and specific processing values of the transaction
        :return: The dict of provider-specific rendering values
        :rtype: dict
        """
        if self.provider_code != 'mollie':
            return super()._get_specific_rendering_values(processing_values)

        payload = self._mollie_prepare_payment_request_payload()

        params = {}
        if self.payment_method_id.mollie_enable_qr_payment:
            params['include'] = 'details.qrCode'

        try:
            payment_data = self._send_api_request('POST', '/payments', json=payload, params=params)
        except ValidationError as error:
            self._set_error(str(error))
            return {}

        # The provider reference is set now to allow fetching the payment status after redirection
        self.provider_reference = payment_data.get('id')

        # if checkout links are not present means payment has been done via card token
        # and there is no need to checkout on mollie
        if payment_data.get("_links", {}).get("checkout"):
            mollie_checkout_url = payment_data["_links"]["checkout"]["href"]
            url_params = urls.url_parse(mollie_checkout_url).decode_query()
            qr_src = payment_data.get('details', {}).get('qrCode', {}).get('src')
            return {'api_url': mollie_checkout_url, 'http_method': 'get', 'url_params': url_params, 'qr_src': qr_src}
        else:
            mollie_redirect_url = payment_data.get('redirectUrl')
            return {
                'api_url': mollie_redirect_url,
                "http_method": "get",
                'url_params': urls.url_parse(mollie_redirect_url).decode_query(),
            }

    def _get_specific_processing_values(self, processing_values):
        """ Override of `payment` to switch one-off token payments to the redirect flow.

        One-off tokens need the customer's approval on Mollie. With the operation switched,
        `_get_processing_values` renders the redirect form as for any redirect payment.

        Note: self.ensure_one() from `_get_processing_values`
        """
        if (
            self.provider_code == 'mollie'
            and self.operation == 'online_token'
            and self.token_id.mollie_is_oneoff_token
        ):
            self.operation = 'online_redirect'
        return super()._get_specific_processing_values(processing_values)

    def _send_payment_request(self):
        """Override of `payment` to send a payment request to Mollie."""
        if self.provider_code != 'mollie':
            return super()._send_payment_request()

        if self.token_id.mollie_is_oneoff_token:
            if self.operation == 'offline':
                raise ValidationError(self.env._("This saved card requires the customer's approval and cannot be charged automatically."))
            return  # Paid through the redirect flow, see `_get_specific_processing_values`.

        return super()._send_payment_request()

    def _send_refund_request(self):
        """ Override of payment to send a refund request to Mollie. """
        if self.provider_code != 'mollie':
            return super()._send_refund_request()

        refund_data = self.provider_id._api_mollie_refund(abs(self.amount), self.currency_id.name, self.source_transaction_id.provider_reference)
        if not refund_data:
            return

        payment_data = self.provider_id._api_mollie_get_payment_data(self.source_transaction_id.provider_reference, force_payment=True)
        self.with_context(payment_safe_write=True).provider_reference = refund_data.get('id')
        self.source_transaction_id._record(payment_data)

    def _send_capture_request(self):
        """ Override of `payment` to send a capture request to Mollie. """
        if self.provider_code != 'mollie':
            return super()._send_capture_request()

        # Make the capture request to Mollie
        capture_values = {
            'amount': {
                'currency': self.currency_id.name,
                'value': "%.2f" % self.amount
            },
        }

        if self.source_transaction_id.amount != self.amount:
            # For payment methods that require full amount capture only, raise error for partial captures
            if self.payment_method_code not in const.MULTI_CAPTURE_METHODS:
                raise UserError(self.env._('%s does not support partial captures. Please capture the full amount.'%(self.payment_method_id.name)))

        capture_data = self.provider_id._api_mollie_sync_capture(self.source_transaction_id.provider_reference, capture_values)
        if not capture_data:
            return
        _logger.info(
            "capture request response for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(capture_data)
        )

        payment_data = self.provider_id._api_mollie_get_payment_data(self.source_transaction_id.provider_reference, force_payment=True)
        self.with_context(payment_safe_write=True).provider_reference = capture_data.get('id')
        self.source_transaction_id._record(payment_data)

    def _send_void_request(self):
        """ transaction to void the payment
        cancel remaining quantity
        check context mollie_amount: to check amount_to_void was calculated with mollie or not
        :param float amount_to_void: The amount to be voided.
        :return: The created void child transaction, if any.
        :rtype: payment.transaction
        """
        if self.provider_code != 'mollie':
            return super()._send_void_request()

        payment_data = self.provider_id._api_mollie_void_remaining_payment(self.source_transaction_id.provider_reference)
        _logger.info(
            "void request response for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(payment_data)
        )
        if not payment_data:
            return
        self.with_context(payment_safe_write=True)._set_canceled()

    def _create_child_transaction(self, amount, is_refund=False, **custom_create_values):
        """ Inherit this method to create a refund transaction linked to the source payment transaction
            when the refund is processed from a captured transaction. """
        if self.provider_id.code == 'mollie' and is_refund and self.provider_reference.startswith('cpt_'):
            return self.source_transaction_id._create_child_transaction(amount, is_refund, **custom_create_values)
        return super()._create_child_transaction(amount, is_refund, **custom_create_values)

    def _create_payment(self, **extra_create_values):
        """Override to apply per-method journals and split voucher remainder payments."""
        if self.provider_code != 'mollie':
            return super()._create_payment(**extra_create_values)

        mollie_method = self.payment_method_id
        if mollie_method and mollie_method.journal_id:
            payment_method_line = mollie_method.journal_id.inbound_payment_method_line_ids.filtered(
                lambda l: l.code == mollie_method.journal_method_code
            )
            extra_create_values['journal_id'] = mollie_method.journal_id.id
            if payment_method_line:
                extra_create_values['payment_method_line_id'] = payment_method_line.id

        # Handle special cases for vouchers
        if mollie_method.code == 'voucher' and self.operation != 'refund':
            self._mollie_handle_voucher_remainder_payment(extra_create_values)

        return super()._create_payment(**extra_create_values)

    def _mollie_handle_voucher_remainder_payment(self, extra_create_values):
        """Create and post a split remainder payment when voucher and remainder journals differ."""
        mollie_payment = self.provider_id._api_mollie_get_payment_data(self.provider_reference, force_payment=True)
        # When payment is done via order API
        if mollie_payment.get('resource') == 'order' and mollie_payment.get('_embedded'):
            payment_list = mollie_payment['_embedded'].get('payments', [])
            if len(payment_list):
                mollie_payment = payment_list[0]
        details = mollie_payment.get('details') or {}
        remainder_method_code = details.get('remainderMethod')
        if not remainder_method_code:
            return

        primary_journal = self.payment_method_id.journal_id or self.provider_id.journal_id
        remainder_method = self.provider_id._get_pm_from_code(remainder_method_code, mapping=const.PAYMENT_METHODS_MAPPING)
        remainder_journal = remainder_method.journal_id or self.provider_id.journal_id
        if primary_journal == remainder_journal:
            return

        vouchers = details.get('vouchers') or []
        voucher_amount = sum(float(voucher['amount']['value']) for voucher in vouchers)
        remainder_amount = float((details.get('remainderAmount') or {}).get('value', 0.0))

        remainder_values = {
            **extra_create_values,
            'amount': abs(self.currency_id.round(remainder_amount)),
            'journal_id': remainder_journal.id,
        }
        # Avoid inheriting a voucher-specific payment_method_line_id from extra_create_values.
        remainder_values.pop('payment_method_line_id', None)
        if remainder_method.journal_id:
            remainder_line = remainder_method.journal_id.inbound_payment_method_line_ids.filtered(
                lambda pm_line: pm_line.code == remainder_method.journal_method_code
            )
            if remainder_line:
                remainder_values['payment_method_line_id'] = remainder_line.id

        extra_create_values['amount'] = abs(self.currency_id.round(voucher_amount))
        self.mollie_reminder_payment_id = super()._create_payment(**remainder_values)

    def _get_received_message(self):
        """ Overridden method to add reminder payment data."""
        self.ensure_one()

        message = super()._get_received_message()
        if message and self.state == 'done' and self.mollie_reminder_payment_id:
            message += self.env._(
                "\nThe payment remaining amount is posted: %s",
                self.mollie_reminder_payment_id._get_html_link()
            )
        return message

    def _mollie_is_subscription(self):
        """ Return whether the transaction pays a subscription order or a subscription invoice.

        :return: True if a subscription is paid, False otherwise (or if `sale_subscription` is not installed)
        :rtype: bool
        """
        if 'subscription_id' not in self.env['account.move.line']._fields:
            return False
        return bool(
            self.sale_order_ids.filtered(lambda so: so.is_subscription or so.subscription_id.is_subscription)
            or self.invoice_ids.line_ids.subscription_id
        )

    def _mollie_prepare_payment_request_payload(self):
        """ Create the payload for the payment request based on the transaction values.

        :return: The request payload
        :rtype: dict
        """
        payment_data = super()._mollie_prepare_payment_request_payload()
        provider = self.provider_id
        payment_data.update({
            'method': const.PAYMENT_METHODS_MAPPING.get(
                self.payment_method_code, self.payment_method_code
            ),
            'metadata': {
                'transaction_id': self.id,
                'reference': self.reference,
            },
        })
        if provider.capture_manually and payment_data.get('method') in const.CAPTURE_METHODS:
            payment_data['captureMode'] = 'manual'

        if self.invoice_ids:
            invoice = self.invoice_ids[0]
            invoice_total = invoice.amount_total
            lines = []
            if self.amount == invoice_total:
                lines = self._mollie_get_invoice_lines(invoice)

            payment_data.update({
                'lines': lines or payment_data.get('lines')
            })

        if self.sale_order_ids:
            order = self.sale_order_ids[0]
            order_total = order.amount_total
            lines = []

            if self.amount == order_total:
                lines = self._mollie_get_order_lines(order)

            payment_data.update({
                'lines': lines or payment_data.get('lines')
            })

        self._mollie_apply_billing_address(payment_data)

        # Mollie rejects some local ips/URLs
        # https://help.mollie.com/hc/en-us/articles/213470409
        webhook_url = payment_data['webhookUrl']
        if webhook_url and ("://localhost" in webhook_url or "://192.168." in webhook_url or "://127." in webhook_url):
            del payment_data['webhookUrl']

        method_specific_parameters = {}
        # Add if transaction has cardToken
        if self.mollie_card_token:
            method_specific_parameters['cardToken'] = self.mollie_card_token

        # Add if transaction has save card option
        if self.tokenize and self.payment_method_code in const.MANDATE_METHODS:
            # Subscriptions need a mandate for automatic charges; other orders only store the card.
            is_subscription = self._mollie_is_subscription()
            method_specific_parameters.update({
                "sequenceType": "first" if is_subscription else "oneoff",
            })
            if not is_subscription:
                method_specific_parameters['storeCredentials'] = True

            if payment_data.get('captureMode') == 'manual':
                del payment_data['captureMode']

        # Add if transaction has issuer
        if self.mollie_payment_issuer:
            method_specific_parameters['issuer'] = self.mollie_payment_issuer

        payment_data.update(method_specific_parameters)

        if self.token_id:
            # customerId & mandateId are already set in the payment data, so we don't need to set it again.
            sequence_type = 'oneoff' if self.token_id.mollie_is_oneoff_token else 'recurring'
            payment_data.update({
                "sequenceType": sequence_type,
            })
            payment_data.pop("method")

        return payment_data

    def _mollie_create_customer(self):
        """ Get a Mollie customer ID.

        :return: The Mollie customer ID
        :rtype: str
        """
        self.ensure_one()
        if self.payment_method_code not in const.MANDATE_METHODS:
            return False

        return self.provider_id._mollie_get_customer_id(self.partner_id)

    def _mollie_get_order_lines(self, order):
        """ This method prepares order line data for order api

        :param order: sale.order record based on this payload will be genrated
        :return: order line data for order api
        :rtype: dict
        """
        lines = []
        lines_amount_total = 0.0
        for line in order.order_line.filtered(lambda l: not l.display_type):  # ignore notes and section lines
            if line.price_total == 0:
                continue
            line_type = 'physical'

            # Mollie does not support negative quantities, but it supports negative prices as discount lines.
            # So we convert everything to positive and change the sign of unit price if needed.
            unit_price = abs(line.price_reduce_taxinc)
            quantity = int(abs(line.product_uom_qty))

            # Mollie does not support float quantities. So we send 1 instead of float quantity. Total as unit price.
            if not line.product_uom_qty.is_integer():
                quantity = 1
                unit_price = abs(line.price_total)

            # Mollie does not support negative quantities. So we always send qty as positive, price as negative and set type as discount
            if line.price_total < 0:
                line_type = 'discount'
                unit_price = -abs(unit_price)
            lines_amount_total += line.price_total
            line_data = {
                'description': line.name or line.label,
                'type': line_type,
                'quantity': quantity,
                'unitPrice': {
                    'currency': line.currency_id.name,
                    'value': "%.2f" % unit_price,
                },
                'totalAmount': {
                    'currency': line.currency_id.name,
                    'value': "%.2f" % line.price_total,
                },
            }
            if line.product_id.type == 'service' and line_type != 'discount':
                line_data['type'] = 'digital'  # We are considering service product as digital as we don't do shipping for it.

            if 'is_delivery' in line._fields and line.is_delivery and line_type != 'discount':
                line_data['type'] = 'shipping_fee'

            if line.product_id and 'website_url' in line.product_id._fields:
                base_url = self.get_base_url()
                line_data['productUrl'] = urls.url_join(base_url, line.product_id.website_url)

            if self.payment_method_id.code == 'voucher':
                category = line.product_id.product_tmpl_id._get_mollie_voucher_category()
                if category:
                    line_data.update({
                        'categories': category
                    })
            lines.append(line_data)
        if self.provider_id.mollie_rounding_adjustment:
            self._prepare_rounding_adjustment_line(order, lines, lines_amount_total)
        return lines

    def _mollie_get_invoice_lines(self, invoice):
        """
        Format invoice lines for Mollie's order API.

        :param invoice: account.move record
        :return: List of dicts representing Mollie-compatible invoice lines
        """
        lines = []
        lines_amount_total = 0.00
        for line in invoice.invoice_line_ids.filtered(lambda l: l.display_type not in ['line_section', 'line_note']):
            if line.price_total == 0:
                continue
            line_type = 'physical'


            # Mollie does not support negative quantities, but it supports negative prices as discount lines.
            # So we convert everything to positive and change the sign of unit price if needed.
            quantity = int(abs(line.quantity)) or 1
            unit_price = abs(line.price_total / quantity)

            # Mollie does not support float quantities. So we send 1 instead of float quantity. Total as unit price.
            if not line.quantity.is_integer():
                quantity = 1
                unit_price = abs(line.price_total)

            # Mollie does not support negative quantities. So we always send qty as positive, price as negative and set type as discount
            if line.price_total < 0:
                line_type = 'discount'
                unit_price = -abs(unit_price)
            lines_amount_total += line.price_total
            line_data = {
                'description': line.name or line.label,
                'type': line_type,
                'quantity': quantity,
                'unitPrice': {
                    'currency': line.currency_id.name,
                    'value': f"{unit_price:.2f}",
                },
                'totalAmount': {
                    'currency': line.currency_id.name,
                    'value': f"{line.price_total:.2f}",
                }
            }
            quantity_unit = line.product_uom_id.name or 'pcs'
            if len(quantity_unit) <= 10:
                line_data['quantityUnit'] = quantity_unit

            if line.product_id and 'website_url' in line.product_id._fields:
                base_url = self.get_base_url()
                line_data['productUrl'] = urls.url_join(base_url, line.product_id.website_url)

            lines.append(line_data)
        if self.provider_id.mollie_rounding_adjustment:
            self._prepare_rounding_adjustment_line(invoice, lines, lines_amount_total)
        return lines

    def _prepare_rounding_adjustment_line(self, record, lines, lines_amount_total):
        lines_amount_total = record.currency_id.round(lines_amount_total)
        rounding_difference = record.currency_id.round(self.amount - lines_amount_total)
        if rounding_difference != 0:
            rounding_line_type = 'digital' if rounding_difference > 0 else 'discount'
            line_data = {
                'description': self.provider_id.rounding_line_description or self.env._("Rounding Adjustment"),
                'type': rounding_line_type,
                'quantity': 1,
                'unitPrice': {
                    'currency': record.currency_id.name,
                    'value': "%.2f" % rounding_difference,
                },
                'totalAmount': {
                    'currency': record.currency_id.name,
                    'value': "%.2f" % rounding_difference,
                },
            }
            lines.append(line_data)

    def _mollie_apply_billing_address(self, payment_data):
        """ Keep billingAddress only for methods that require it. """
        if self.payment_method_code not in const.BILLING_ADDRESS_REQUIRED_METHODS:
            payment_data.pop('billingAddress', None)
            return

        payment_data['billingAddress'] = self._prepare_mollie_address(
            payment_data.get('billingAddress')
        )

    def _prepare_mollie_address(self, billing_address=None):
        """Enrich and validate the Mollie ``billingAddress`` payload for required methods.

        Base ``payment_mollie`` already populates ``givenName``, ``familyName``, ``email``,
        and postal fields (when all four postal components are set). This method adds
        ``organizationName`` (for Billie) and E.164 ``phone``, and raises a
        ``ValidationError`` if any required fields for the selected method are missing.

        :param dict billing_address: Existing ``billingAddress`` dict from ``payment_data``
        :return: Validated Mollie ``billingAddress`` payload
        :rtype: dict
        """
        self.ensure_one()
        result = dict(billing_address or {})
        method_code = self.payment_method_code
        missing_fields = []

        if not result.get('email'):
            missing_fields.append(self.env._("Email"))

        if method_code == 'billie':
            if not self.partner_id.commercial_company_name:
                missing_fields.append(self.env._("Company Name"))
            else:
                result['organizationName'] = self.partner_id.commercial_company_name

        # Name and postal address are required for BNPL methods (MyBank only requires email).
        if method_code != 'mybank':
            required_fields = {
                'givenName': (result.get('givenName'), self.env._("First Name")),
                'familyName': (result.get('familyName'), self.env._("Last Name")),
            }
            if not all((self.partner_address, self.partner_zip, self.partner_city, self.partner_country_id)):
                missing_fields.append(self.env._("Postal Address (Street, Zip, City, Country)"))
            for key, (value, label) in required_fields.items():
                if not value:
                    missing_fields.append(label)

        if missing_fields:
            raise ValidationError(self.env._(
                "Please complete the required billing address fields (%(fields)s) to pay with %(method)s.",
                fields=", ".join(missing_fields),
                method=method_code,
            ))

        phone = self._mollie_phone_format(self.partner_phone, self.partner_country_id.code)
        if phone:
            result['phone'] = phone
        return result

    @api.model
    def _mollie_phone_format(self, phone, country_code=None):
        """Format a phone number to E.164 for Mollie, or return False if invalid."""
        if not phone:
            return False
        try:
            parsed_phone = phonenumbers.parse(phone, country_code or None)
            if phonenumbers.is_valid_number(parsed_phone):
                return phonenumbers.format_number(
                    parsed_phone, phonenumbers.PhoneNumberFormat.E164
                )
        except Exception:
            _logger.warning("Cannot format customer phone number for Mollie")
        return False

    def _process_refund_transactions_status(self, payment_reference):
        self.ensure_one()
        if payment_reference.startswith('ord_'):
            payment_data = self.provider_id._api_mollie_get_payment_data(payment_reference, force_payment=True)
            payment_reference = payment_data.get('id')

        refund_data = self.provider_id._api_mollie_sync_refund(payment_reference)
        if not refund_data.get('count'):
            return

        for refund in refund_data.get('_embedded', {}).get('refunds'):
            refund_id = refund.get('id')
            refund_status = refund.get('status')
            refund_amount = float(refund['amount']['value'])
            payment_id = refund.get('paymentId')
            refund_tx = self.child_transaction_ids.filtered(lambda tx: tx.provider_reference == refund_id and tx.operation == 'refund')

            # TODO: Child Refund Transaction.
            # if not refund_tx:
            #     refund_tx = self._create_child_transaction(
            #         refund_amount,
            #         is_refund=True,
            #         provider_reference=refund_id,
            #         mollie_origin_payment_reference=payment_id,
            #     )

            if refund_tx:
                if refund_status == 'refunded':
                    refund_tx._set_done()
                elif refund_status in ['pending', 'queued', 'processing']:
                    refund_tx._set_pending()
                elif refund_status in ['failed', 'canceled']:
                    refund_tx._set_canceled(self.env._("Mollie: failed due to status: %s", refund_status))

    def _process_capture_transactions_status(self, payment_reference, payment_status):
        capture_data = self.provider_id._api_mollie_get_capture_data(payment_reference)
        if not capture_data.get('count'):
            return

        for capture in capture_data['_embedded']['captures']:
            capture_id = capture.get('id')
            capture_status = capture.get('status')
            capture_amount = float(capture['amount']['value'])
            payment_id = capture.get('paymentId')

            # Find existing transaction for this capture
            capture_tx = self.child_transaction_ids.filtered(lambda tx: tx.provider_reference == capture_id)
            # Create a new child transaction if not found
            if not capture_tx:
                capture_tx = self._create_child_transaction(
                    capture_amount,
                    provider_reference=capture_id,
                    mollie_origin_payment_reference=payment_id,
                )

            # Update transaction status if needed
            if capture_tx:
                current_state = capture_tx.state
                if capture_status == 'succeeded' and current_state != 'done':
                    capture_tx._set_done()
                elif capture_status == 'failed' and current_state != 'cancel':
                    capture_tx._set_canceled()
                elif capture_status == 'pending' and current_state != 'pending':
                    capture_tx._set_pending()

        if payment_status == 'paid' and self.payment_method_code not in const.MULTI_CAPTURE_METHODS:
            # Calculate amounts for different transaction states
            transaction_total_amount = self.amount
            confirmed_amount = sum(
                self.child_transaction_ids.filtered(lambda tx: tx.state == 'done').mapped('amount')
            )
            cancelled_amount = sum(
                self.child_transaction_ids.filtered(lambda tx: tx.state == 'cancel').mapped('amount')
            )

            # Calculate remaining amount that needs to be cancelled
            remaining_amount_to_cancel = transaction_total_amount - confirmed_amount - cancelled_amount

            # Cancel the remaining amount if any
            if self.currency_id.compare_amounts(remaining_amount_to_cancel, 0) > 0:
                void_transaction = self._create_child_transaction(remaining_amount_to_cancel)
                void_transaction._log_sent_message()
                void_transaction._set_canceled()

    def _build_action_feedback_notification(self):
        """ Override to add the Mollie refund transaction ID to the action context for refund operations. """
        result = super()._build_action_feedback_notification()
        refund_txs = self.filtered(lambda tx: tx.operation == 'refund')
        if refund_txs:
            result['context'] = {**self.env.context, 'mollie_refund_tx_ids': refund_txs.ids}
        return result

    def _post_process(self):
        """ Prevent Mollie one-off tokens from being saved on subscription sale orders."""
        mollie_oneoff_txs = self.filtered(
            lambda tx: tx.provider_code == 'mollie'
            and tx.token_id.mollie_is_oneoff_token
            and tx._mollie_is_subscription()
        )
        if not mollie_oneoff_txs:
            return super()._post_process()

        mollie_oneoff_txs.filtered(lambda tx: tx.subscription_action == 'assign_token').subscription_action = 'manual_send_mail'
        result = super()._post_process()

        mollie_oneoff_txs.sale_order_ids.filtered(
            lambda so: so.payment_token_id.mollie_is_oneoff_token
        ).payment_token_id = False

        return result
