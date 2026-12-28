# -*- coding: utf-8 -*-

import requests
import logging
from concurrent.futures import ThreadPoolExecutor

from odoo import fields, models, api
from odoo.addons.payment_mollie_official import const
from odoo.tools import BinaryBytes

_logger = logging.getLogger(__name__)


class PaymentMethod(models.Model):
    _inherit = 'payment.method'

    mollie_voucher_ids = fields.One2many('mollie.voucher.line', 'method_id', string='Mollie Voucher Config')
    mollie_enable_qr_payment = fields.Boolean(string="Enable QR payment")
    mollie_has_issuers = fields.Boolean(string="Has mollie issuers")
    provider_code = fields.Selection(related="provider_id.code")

    journal_method_code = fields.Char(
        string="Journal Method Code",
        compute='_compute_journal_method_code',
    )
    journal_id = fields.Many2one(
        'account.journal', string="Journal",
        compute='_compute_journal_id',
        inverse='_inverse_journal_id',
        domain="[('type', '=', 'bank')]"
    )

    @api.depends('code')
    def _compute_journal_method_code(self):
        for method in self:
            method.journal_method_code = f'mollie_{method.code}' if method.code else False

    def _get_journal_payment_method_line_domain(self):
        """Shared domain for compute/inverse journal lookups (company-scoped)."""
        self.ensure_one()
        return [
            *self.env['account.payment.method.line']._check_company_domain(self.provider_id.company_id),
            ('code', '=', self.journal_method_code),
        ]

    def _compute_journal_id(self):
        for mollie_method in self:
            provider = mollie_method.provider_id
            if not provider or provider._get_code() != 'mollie':
                mollie_method.journal_id = False
                continue
            payment_method_line = self.env['account.payment.method.line'].search(
                mollie_method._get_journal_payment_method_line_domain(),
                limit=1,
            )
            mollie_method.journal_id = payment_method_line.journal_id

    def _inverse_journal_id(self):
        for mollie_method in self:
            provider = mollie_method.provider_id
            if not provider or provider._get_code() != 'mollie':
                continue

            payment_method_line = self.env['account.payment.method.line'].search(
                mollie_method._get_journal_payment_method_line_domain(),
                limit=1,
            )

            if mollie_method.journal_id:
                if not payment_method_line:
                    self._link_mollie_payment_method_to_journal(mollie_method)
                else:
                    payment_method_line.write({
                        'journal_id': mollie_method.journal_id.id,
                        # Lines created by older versions have no outstanding account.
                        'payment_account_id': payment_method_line.payment_account_id.id
                            or provider._get_payment_method_outstanding_account_id(payment_method_line.payment_method_id),
                    })
            elif payment_method_line:
                payment_method_line.unlink()

    def _link_mollie_payment_method_to_journal(self, mollie_method):
        provider = mollie_method.provider_id
        default_payment_method_id = mollie_method._get_default_mollie_payment_method_id()
        existing_payment_method_line = self.env['account.payment.method.line'].search([
            *self.env['account.payment.method.line']._check_company_domain(provider.company_id),
            ('payment_method_id', '=', default_payment_method_id),
            ('journal_id', '=', mollie_method.journal_id.id),
        ], limit=1)

        if not existing_payment_method_line:
            self.env['account.payment.method.line'].create({
                'payment_method_id': default_payment_method_id,
                'journal_id': mollie_method.journal_id.id,
                # Without it, payments have no journal entry and the invoice stays open (Enterprise Accounting).
                'payment_account_id': provider._get_payment_method_outstanding_account_id(
                    self.env['account.payment.method'].browse(default_payment_method_id)
                ),
            })

    def _get_default_mollie_payment_method_id(self):
        self.ensure_one()
        provider_payment_method = self._get_provider_payment_method(self.journal_method_code)
        if not provider_payment_method:
            provider_payment_method = self.env['account.payment.method'].sudo().create({
                'name': f'Mollie {self.name}',
                'code': self.journal_method_code,
                'payment_type': 'inbound',
            })
        return provider_payment_method.id

    @api.model
    def _get_provider_payment_method(self, code):
        return self.env['account.payment.method'].search([('code', '=', code)], limit=1)

    def _get_mollie_method_supported_issuers(self):
        mollie_issuers = self.env.context.get('mollie_issuers', {})
        if mollie_issuers.get(self.id):
            return self.browse(mollie_issuers[self.id])
        return self.env['payment.method']

    def _get_inline_form_xml_id(self, original_xml_id, provider_sudo):
        self.ensure_one()
        inline_form_xml_id = original_xml_id
        if provider_sudo._get_code() == 'mollie':
            # Inline card
            if self.code == 'card' and (provider_sudo.mollie_use_components):
                inline_form_xml_id = 'payment_mollie_official.mollie_creditcard_component'
            # Issuers
            elif self.mollie_has_issuers and self.code != 'ideal':  # Issuers is removed for ideal as mollie does not support issuers anymore
                inline_form_xml_id = 'payment_mollie_official.mollie_issuers_list'
        return inline_form_xml_id

    def _sync_mollie_methods(self, mollie_provider):
        """ Create/Update the mollie payment methods based on configuration
            in the mollie.com. This will automatically activate/deactivate methods
            based on your configurateion on the mollie.com
            With `override_metadata` in the context, the names and icons of existing methods are replaced too.

            :param recordset mollie_provider: The mollie payment.provider to sync
        """
        mollie_provider.ensure_one()
        mollie_methods_data = mollie_provider._api_mollie_get_active_payment_methods(all_methods=True)

        # Promote apple_pay from a card brand (seeded by payment_mollie) to a standalone primary method
        # before metadata override, features, and activation apply.
        if mollie_methods_data and mollie_methods_data.get('apple_pay'):
            apple_pay_brand = mollie_provider.payment_method_ids.filtered(
                lambda m: m.code == 'apple_pay' and m.primary_payment_method_id
            )
            if apple_pay_brand:
                apple_pay_brand.primary_payment_method_id = False

        primary_methods = mollie_provider.primary_payment_method_ids

        # Use all provider codes (including brands) to respect UNIQUE(provider_id, code),
        # e.g. apple_pay / google_pay already exist as card brands in payment_mollie.
        existing_codes = set(mollie_provider.payment_method_ids.mapped('code'))
        methods_to_create = mollie_methods_data.keys() - existing_codes
        methods_to_override = self.browse()
        if self.env.context.get('override_metadata'):
            methods_to_override = primary_methods.filtered(lambda m: m.code in mollie_methods_data)

        # Download all the needed images at once, in parallel
        codes = methods_to_create | set(methods_to_override.mapped('code'))
        infos = {code: mollie_methods_data[code] for code in codes}
        for code, info in mollie_methods_data.items():
            if code == 'ideal':  # iDEAL issuers are not synced.
                continue
            issuers = info.get('issuers') or []
            infos.update({issuer['id']: issuer for issuer in issuers if issuer['id'] not in existing_codes})
        images = self._mollie_fetch_images({code: info.get('image', {}).get('size2x') for code, info in infos.items()})

        # Override Metadata
        for method in methods_to_override:
            vals = {'name': mollie_methods_data[method.code]['description']}
            if images.get(method.code):  # image is required on payment.method; keep existing on fetch failure
                vals['image'] = images[method.code]
            method.write(vals)

        # Create new methods if needed.
        for method_code in methods_to_create:
            method_info = mollie_methods_data[method_code]
            image = images.get(method_code)
            if not image:  # image is required on payment.method
                _logger.warning('Skipping mollie method %s: image could not be fetched', method_code)
                continue
            self.create({
                'name': method_info['description'],
                'code': method_code,
                'active': False,
                'image': image,
                'provider_id': mollie_provider.id,
            })

        # Refresh after creates (provider_id is set on create)
        primary_methods = mollie_provider.primary_payment_method_ids

        # Generate issuers (brands)
        for method_code, method_data in mollie_methods_data.items():
            issuers_data = method_data.get('issuers', [])
            mollie_method = primary_methods.filtered(lambda m, code=method_code: m.code == code)
            if not mollie_method:
                continue

            # Skip bank issuers for ideal; keep community brands (ideal_brand, wero)
            if mollie_method.code == 'ideal':
                mollie_method.mollie_has_issuers = False
                continue

            if issuers_data:
                self._generate_issuers(issuers_data, mollie_method, images)

            mollie_method.mollie_has_issuers = len(mollie_method.brand_ids) > 1

        # Methods this profile accepts for a mandate's first payment
        first_payment_codes = mollie_provider._api_mollie_get_active_payment_methods(
            extra_params={'sequenceType': 'first'}
        )

        # Set feature support and activate primary methods; brands follow via payment.method write()
        for method in primary_methods:
            feature_vals = self._mollie_get_feature_support_vals(method.code)
            # Only ever turn it on: writing False archives the customers' saved tokens.
            if method.code in first_payment_codes and method.code in const.MANDATE_METHODS:
                feature_vals['support_tokenization'] = True
            is_activated = mollie_methods_data.get(method.code, {}).get('status') == 'activated'
            # If the provider is configured to capture manually, then the method should not be activated if it doesn't support manual capture
            if mollie_provider.capture_manually and feature_vals['support_manual_capture'] == 'none':
                is_activated = False
            # Core activates the brands before the method and checks manual capture on each write.
            method.write({
                **feature_vals,
                'active': is_activated,
            })
            if method.code == 'ideal':
                method.brand_ids.write({'active': False})

    @api.model
    def _mollie_get_feature_support_vals(self, code):
        """Return manual capture and refund support values for a Mollie method code."""
        if code in const.MULTI_CAPTURE_METHODS:
            support_manual_capture = 'partial'
        elif code in const.MANUAL_CAPTURE_METHODS:
            support_manual_capture = 'full_only'
        else:
            support_manual_capture = 'none'

        support_refund = 'none' if code in const.NON_REFUND_METHODS else 'partial'
        return {
            'support_manual_capture': support_manual_capture,
            'support_refund': support_refund,
        }

    def _generate_issuers(self, issuers_data, payment_method, images):
        issuer_create_vals = []
        existing_issuers = set(payment_method.brand_ids.mapped('code'))
        # Avoid UNIQUE(provider_id, code) collisions with any method on this provider
        provider_codes = set(
            payment_method.provider_id.payment_method_ids.mapped('code')
        )
        for issuer_info in issuers_data:
            issuer_code = issuer_info['id']
            if issuer_code in existing_issuers or issuer_code in provider_codes:
                continue
            issuer_create_vals.append({
                'name': issuer_info['name'],
                'code': issuer_code,
                # Activated with their method at the end of the sync (active fails with manual capture).
                'active': False,
                # Required: fall back to the method's icon.
                'image': images.get(issuer_code) or payment_method.image,
                'primary_payment_method_id': payment_method.id,
                'provider_id': payment_method.provider_id.id,
            })

        if issuer_create_vals:
            return self.create(issuer_create_vals)

    def _mollie_fetch_images(self, image_url_by_code):
        """ Download the images in parallel, 8 at a time. The threads only do HTTP, never ORM work.

        :param dict image_url_by_code: The image URL of each Mollie method or issuer code
        :return: The image of each code, or False if it could not be downloaded
        :rtype: dict
        """
        def fetch(session, url):
            try:
                response = session.get(url, timeout=10)
                response.raise_for_status()  # Otherwise a 404 HTML page is stored as an (SVG) image.
                return BinaryBytes(response.content)
            except requests.RequestException:
                _logger.warning('Can not import mollie image %s', url)
                return False

        image_url_by_code = {code: url for code, url in image_url_by_code.items() if url}
        with requests.Session() as session, ThreadPoolExecutor(max_workers=8) as executor:
            images = executor.map(lambda url: fetch(session, url), image_url_by_code.values())
            return dict(zip(image_url_by_code, images))
