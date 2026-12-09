# -*- coding: utf-8 -*-

import json
import logging
import requests

from datetime import datetime
from werkzeug import urls

from odoo import SUPERUSER_ID, _, fields, models, tools
from odoo.exceptions import UserError


_logger = logging.getLogger(__name__)

TIMEOUT = 60
LIMIT = 250


class AccountJournal(models.Model):

    _inherit = "account.journal"

    mollie_api_key = fields.Char(string="Mollie Organisation Access token", copy=False, groups="account.group_account_manager")
    mollie_last_sync = fields.Datetime(copy=False)
    mollie_balance_account_id = fields.Many2one('mollie.balance.account', string='Balance Account', copy=False)
    mollie_sync_from = fields.Datetime('Sync From', copy=False)
    mollie_initialize = fields.Boolean('Mollie Initialize', copy=False)
    mollie_queue_statement_count = fields.Integer(compute='_compute_mollie_queue_statement_count', string='Mollie Queue Statement Count')

    def _compute_mollie_queue_statement_count(self):
        res = {
            journal.id: count
            for journal, count in self.env['mollie.transaction.queue']._read_group(
                domain=[('state', '=', 'not_created')],
                groupby=['journal_id'],
                aggregates=['__count'],
            )
        }
        for journal in self:
            journal.mollie_queue_statement_count = res.get(journal.id, 0)

    def _get_bank_statements_available_sources(self):
        """ Adding new source for statement """
        available_sources = super(AccountJournal, self)._get_bank_statements_available_sources()
        available_sources.append(("mollie_balance_sync", _("Mollie Balance Synchronization")))
        return available_sources

    def action_sync_mollie_balance_account(self):
        """ This method fetches balance account details from the mollie and
        Creates `mollie.balance.account` record in odoo"""

        list_balances = self._mollie_api_server_call('/balances')
        if not list_balances.get('count'):
            return

        mollie_balance_accounts = []
        BalanceAccount = self.env['mollie.balance.account']
        existing_mollie_balance_accounts = BalanceAccount.search([('journal_id', '=', self.id)]).mapped('balance_id')
        for balance_acc in list_balances['_embedded']['balances']:
            if balance_acc['id'] not in existing_mollie_balance_accounts and balance_acc.get('transferDestination'):
                transferDestination = balance_acc['transferDestination']
                mollie_balance_accounts.append({
                    'name': transferDestination['beneficiaryName'],
                    'bank_account_number': transferDestination['bankAccount'],
                    'bank_account_id': transferDestination.get('bankAccountId') or '',
                    'balance_id': balance_acc['id'],
                    'journal_id': self.id
                })
        if mollie_balance_accounts:
            BalanceAccount.create(mollie_balance_accounts)

    def _get_mollie_last_sync_transaction(self):
        """ Return the last synced transaction in the queue for given journal account """
        self.ensure_one()
        return self.env['mollie.transaction.queue'].search([('journal_id', '=', self.id)], limit=1)

    def _cron_sync_mollie_balance_statement(self):
        """ This method will be called via cron to create balance transactions periodically"""
        journal_ids = self.search([('bank_statements_source', '=', 'mollie_balance_sync')]).filtered(lambda j: j.sudo().mollie_api_key)
        for journal in journal_ids:
            journal._sync_mollie_balance()

    def _sync_mollie_balance(self):
        """ This method push new balance transactions to queue"""
        if self.mollie_balance_account_id and self.mollie_balance_account_id.balance_id:
            last_transaction = self._get_mollie_last_sync_transaction()
            if last_transaction:
                balance_id = self.mollie_balance_account_id.balance_id
                balance_url = f"/balances/{balance_id}/transactions?limit={LIMIT}"
                transaction_lines = self._get_mollie_balance_transaction_recursive(balance_url, last_transaction_id=last_transaction.balance_transaction_id)
                if transaction_lines:
                    self._create_mollie_transaction_queue(transaction_lines)
                self.mollie_last_sync = fields.Datetime.now()

    def action_mollie_balance_initial_sync(self):
        """ This method will be called first time you start sync """
        last_transaction = self._get_mollie_last_sync_transaction()
        if last_transaction:
            raise UserError(_('You can not initialize mollie balance journal twice'))

        if not self.mollie_sync_from:
            raise UserError(_('Select sync from date in journal (%s).' % self.name))

        balance_id = self.mollie_balance_account_id.balance_id
        balance_url = f"/balances/{balance_id}/transactions?limit={LIMIT}"
        transaction_lines = self._get_mollie_balance_transaction_recursive(balance_url, sync_from_date=self.mollie_sync_from)
        if transaction_lines:
            self._create_mollie_transaction_queue(transaction_lines)
            self.mollie_last_sync = fields.Datetime.now()
            self.mollie_initialize = True

    def _get_mollie_balance_transaction_recursive(self, balance_url, sync_from_date=None, sync_to_date=None, last_transaction_id=None):
        """ This method used to fetch balance transaction recursively

            You must pass sync_from_date or last_transaction_id to stop recursive calls.
        """
        if not sync_from_date and not last_transaction_id:
            raise UserError(_('Method needs at least one stopping pointes'))

        transaction_lines = []
        if sync_to_date:
            all_balance_transaction_ids = self.env['mollie.transaction.queue'].search([]).mapped('balance_transaction_id')
        transactions_response = self._mollie_api_server_call(balance_url)
        if transactions_response and transactions_response.get('count'):
            transactions = transactions_response['_embedded']['balance_transactions']

            for transaction in transactions:
                transaction_id = self._get_transaction_id(transaction)
                transaction_date = self._parse_mollie_date(transaction['createdAt'])
                if (last_transaction_id == transaction['id']) or (sync_from_date and sync_from_date > transaction_date):
                    break
                if sync_to_date and (sync_to_date < transaction_date or transaction['id'] in all_balance_transaction_ids):
                    continue

                amount = float(transaction['initialAmount']['value'])

                if transaction.get('deductions'):
                    deductions_amount = float(transaction['deductions']['value'])
                    deduction_details = transaction.get('deductionDetails') or {}
                    repayment = deduction_details.get('repayments')
                    if repayment:
                        repayment_amount = float(repayment['value'])
                        transaction_lines.append({
                            'balance_transaction_id': transaction['id'],
                            'transaction_date': transaction_date,
                            'payment_ref': ' '.join(['repayments :', transaction['type'], '#' + transaction_id]),
                            'amount': repayment_amount,
                            'transaction_id': transaction_id,
                            'journal_id': self.id
                        })
                        deductions_amount -= repayment_amount
                        deductions_amount = tools.float_round(deductions_amount, precision_digits=2)
                    if deductions_amount:
                        transaction_lines += [{
                            'balance_transaction_id': transaction['id'],
                            'transaction_date': transaction_date,
                            'payment_ref': ' '.join(['deductions :', transaction['type'], '#' + transaction_id]),
                            'amount': deductions_amount,
                            'transaction_id': transaction_id,
                            'journal_id': self.id
                        }]
                if amount != 0.0:
                    transaction_lines += [{
                        'balance_transaction_id': transaction['id'],
                        'transaction_date': transaction_date,
                        'payment_ref': transaction['type'],
                        'amount': amount,
                        'transaction_id': transaction_id,
                        'journal_id': self.id,
                        'transaction_json': json.dumps(transaction['context'] or {})
                    }]
            else:
                links = transactions_response.get('_links')
                if links and links.get('next'):
                    next_balance_url = links.get('next')['href'].split('/v2/')[-1]
                    transaction_lines += self._get_mollie_balance_transaction_recursive(next_balance_url, sync_from_date=sync_from_date, sync_to_date=sync_to_date, last_transaction_id=last_transaction_id)
        return transaction_lines

    def _create_mollie_transaction_queue(self, transaction_vals):
        """ This method create records for the transaction queue """
        if not transaction_vals:
            return
        transaction_vals.reverse()
        self.env['mollie.transaction.queue'].create(transaction_vals)

    def action_sync_mollie_previous_statement_lines(self):
        """open wizard for sync mollie previous statement lines"""
        return {
            "name": _("Sync Previous Statements"),
            "type": "ir.actions.act_window",
            "res_model": "sync.mollie.previous.statement.line",
            "target": "new",
            "views": [[False, "form"]],
        }

    def _sync_mollie_previous_balance_statement(self, date_begin, date_end):
        balance_id = self.mollie_balance_account_id.balance_id
        balance_url = f"/balances/{balance_id}/transactions?limit={LIMIT}"
        transaction_lines = self._get_mollie_balance_transaction_recursive(balance_url, sync_from_date=date_begin, sync_to_date=date_end)
        if transaction_lines:
            self._create_mollie_transaction_queue(transaction_lines)

    # =====================
    # GENERIC TOOLS METHODS
    # =====================

    def _parse_mollie_date(self, date_str):
        """ mollie date time string to without timezone datetime
        :params date_str str : mollie response date
        :return: datetime without timezone
        :rtype: datetime
        """
        tz_time = datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%S%z")
        return tz_time.replace(tzinfo=None)

    def _get_transaction_id(self, transaction):
        """ get transaction id based on transaction type
        :params transaction dict : transaction data
        :return: transaction_id
        """
        transaction_id = ''
        if transaction['type'] in ['payment', 'unauthorized-direct-debit', 'failed-payment', 'chargeback-reversal', 'application-fee', 'split-payment']:
            transaction_id = transaction['context']['paymentId']
        elif transaction['type'] in ['capture']:
            transaction_id = transaction['context']['captureId']
        elif transaction['type'] in ['refund', 'returned-refund', 'platform-payment-refund']:
            transaction_id = transaction['context']['refundId']
        elif transaction['type'] in ['chargeback', 'platform-payment-chargeback']:
            transaction_id = transaction['context']['chargebackId']
        elif transaction['type'] in ['outgoing-transfer', 'canceled-outgoing-transfer', 'returned-transfer']:
            transaction_id = transaction['context']['transferId']
        elif transaction['type'] in ['invoice-compensation']:
            transaction_id = transaction['context']['invoiceId']
        return transaction_id

    def _get_mollie_api_key(self, bearer=True):
        """
        :param bearer str: prefix required by mollie
        :return : api key
        """
        # sudo: the token is restricted to accounting managers, but accountants run the sync
        mollie_api_key = self.sudo().mollie_api_key
        if not mollie_api_key:
            return False
        api_key = ''
        if bearer:
            api_key += 'Bearer '
        return api_key + mollie_api_key

    def _mollie_api_server_call(self, endpoint):
        """
        :param endpoint str: The endpoint to be reached by the request
        :rtype: dict
        :raise: UserError if an HTTP, connection, timeout error occurs
        """
        self.ensure_one()
        endpoint = f'/v2/{endpoint.strip("/")}'
        url = urls.url_join('https://api.mollie.com/', endpoint)
        key = self._get_mollie_api_key()
        if not key:
            _logger.warning("No Mollie API key defined. Skip API Call")
            return {}
        headers = {
            'content-type': 'application/json',
            'Authorization': key
        }
        _logger.info('Mollie SYNC CALL on: %s', endpoint)

        try:
            req = requests.get(url, timeout=TIMEOUT, headers=headers)
            req.raise_for_status()
            return req.json()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            _logger.error('Mollie SYNC issue: %s', e)
            raise UserError(_('Some thing went wrong please try again after some time.'))
        except requests.exceptions.HTTPError as e:
            _logger.error('Mollie SYNC issue: %s', e)
            if req.status_code == 404 and endpoint.startswith('/v2/payments/'):
                return {'error': req.reason}
            raise UserError(_("MOLLIE: \n %s" % req.reason))


class AccountBankStatement(models.Model):
    _inherit = "account.bank.statement"

    journal_sync_type = fields.Selection(related="journal_id.bank_statements_source")


class AccountBankStatementLine(models.Model):
    _inherit = "account.bank.statement.line"

    mollie_balance_json_info = fields.Char()
    mollie_transaction_id = fields.Char()
    mollie_queue_id = fields.Many2one('mollie.transaction.queue', string='Mollie Queue', index=True)

    def _end_to_end_uuid(self, st_move_ids, account_ids):
        """ Also match POS payments: the line's Mollie id (tr_ payment, re_ refund) is the pos.payment
        transaction_id, and the line is matched with the account.payment the POS created for its order
        (session closing or invoice), partially as one payment covers the whole session. """
        processed_st_line_ids = super()._end_to_end_uuid(st_move_ids, account_ids)

        # Mollie POS (pos_mollie) isn't installed
        if 'pos.payment.method' not in self.env or 'mollie_terminal_id' not in self.env['pos.payment.method']._fields:
            return processed_st_line_ids

        # Only the lines balance sync created: other bank feeds and terminals have transaction ids too
        st_lines = self.filtered(
            lambda line: line.mollie_queue_id and line.transaction_uuid and line.id not in processed_st_line_ids
        )

        pos_payments_by_id = self.env['pos.payment'].sudo().search(
            [('transaction_id', 'in', st_lines.mapped('transaction_uuid'))]
        ).grouped('transaction_id')

        for st_line in st_lines:
            pos_payment = pos_payments_by_id.get(st_line.transaction_uuid)
            if not pos_payment:
                continue
            # A POS line waits for its session, keep it away from Odoo's next matching rules
            processed_st_line_ids.add(st_line.id)

            pos_payment = pos_payment[:1]
            # A payment comes in, a refund goes out
            payment_type = 'inbound' if st_line.amount > 0 else 'outbound'
            payments = self._mollie_get_pos_account_payments(pos_payment).filtered(
                lambda p: p.pos_payment_method_id == pos_payment.payment_method_id and p.payment_type == payment_type
            )
            # The bank line settles the payment's open line on the outstanding account
            amls = payments.move_id.line_ids.filtered(
                lambda l: l.account_id == l.payment_id.outstanding_account_id and not l.reconciled
            )
            if amls:
                # A session can have several payments for one method: take their open lines in turn until the
                # bank amount is covered, and never write off a difference on a session total.
                st_line.with_company(st_line.company_id).with_user(SUPERUSER_ID).with_context(
                    stop_reco_at_first_partial=True,
                    skip_payment_tolerance=True,
                ).set_line_bank_statement_line(amls.ids)
        return processed_st_line_ids

    def _mollie_get_pos_account_payments(self, pos_payment):
        """ Return the account.payment records holding the money of a POS payment """
        order = pos_payment.pos_order_id
        session = pos_payment.session_id

        # Case 1: the order isn't invoiced.
        # Its money is in the payment of its session closing entry. None when Odoo left the order out of the
        # closing (all quantities 0, e.g. paid by card and given back in cash): the line stays open for the accountant.
        if not order.is_singly_invoiced:
            return order.account_move._get_reconciled_payments()

        # Case 2: the order was invoiced while its session was open.
        # The invoice got a payment of its own.
        invoice_payments = order.account_move._get_reconciled_payments()
        if invoice_payments:
            return invoice_payments

        # Case 3: the order was invoiced after its session was closed.
        # Odoo took it out of the closing entry with a reversal, no payment was created:
        # its money stays in the payment of the session closing entry.
        return (session.sale_move_ids | session.refund_move_ids)._get_reconciled_payments()
