# -*- coding: utf-8 -*-
import json

from odoo import fields, models, api, _
from odoo.exceptions import ValidationError
from odoo.tools import DEFAULT_SERVER_DATE_FORMAT, split_every


class MollieTransactionQueue(models.Model):
    _name = "mollie.transaction.queue"
    _description = 'mollie transaction queue'
    _order = 'transaction_date desc, id desc'

    transaction_date = fields.Datetime('Date')
    payment_ref = fields.Char('Payment Ref')
    transaction_id = fields.Char('Transaction Id')
    balance_transaction_id = fields.Char('Balance Transaction Id')
    amount = fields.Monetary('Amount')
    journal_id = fields.Many2one('account.journal', string='Journal')
    currency_id = fields.Many2one('res.currency', related="journal_id.currency_id")
    state = fields.Selection([
        ('not_created', 'Not Created'),
        ('created', 'Statement Created'),
        ('reconciled', 'Statement Reconciled'),
    ], compute='_compute_queue_state', string='Statement States', store=True, index=True)
    transaction_json = fields.Char('Transactions')
    statement_line_ids = fields.One2many('account.bank.statement.line', 'mollie_queue_id', string='Statement Line')
    reason_of_exception = fields.Char('Reason Of Exception')

    @api.depends('statement_line_ids', 'statement_line_ids.is_reconciled')
    def _compute_queue_state(self):
        """
        not_created: statement line not created
        created: statement line created
        reconciled: queue related statement line reconciled
        """
        states = dict.fromkeys(self.ids, 'not_created')
        if self.ids:
            for queue, is_reconciled in self.env[
                'account.bank.statement.line'
            ]._read_group(
                [('mollie_queue_id', 'in', self.ids)],
                ['mollie_queue_id'],
                ['is_reconciled:bool_or'],
            ):
                if queue:
                    states[queue.id] =  'reconciled' if is_reconciled else 'created'

        for record in self:
            record.state = states[record.id]

    def _cron_generate_mollie_statements_from_queue(self, limit=None):
        """ Create the statement lines of the queue lines not created yet, 100 at a time, each batch committed.
        :param limit: at most this many queue lines (Sync now). The cron has none: it stops when its time is up
            and runs again for the rest.
        """

        self._retry_pos_statement_lines()

        transaction_queue = self.search([('state', '=', 'not_created')], order='transaction_date asc', limit=limit)
        self.env['ir.cron']._commit_progress(remaining=len(transaction_queue))
        for batch in split_every(100, transaction_queue.ids, self.browse):
            self._create_bank_statements_from_queue(batch)
            # Each batch is saved; when the cron's time is up it stops, its next run does the rest
            if self.env['ir.cron']._commit_progress(len(batch)) <= 0:
                return

    def _retry_pos_statement_lines(self):
        """ Odoo's auto-reconcile tries a line only once, and a POS payment's line usually comes in before its
        session is closed: send the lines whose POS session was closed after their last try through it again.
        """
        # Mollie POS (pos_mollie) isn't installed
        if 'pos.payment.method' not in self.env or 'mollie_terminal_id' not in self.env['pos.payment.method']._fields:
            return
        st_lines = self.env['account.bank.statement.line'].search([
            ('mollie_queue_id', '!=', False),
            ('transaction_uuid', '!=', False),
            ('is_reconciled', '=', False),
            ('cron_last_check', '!=', False),
        ])
        pos_payments_by_id = self.env['pos.payment'].sudo().search([
            ('transaction_id', 'in', st_lines.mapped('transaction_uuid')),
            ('session_id.state', '=', 'closed'),
        ]).grouped('transaction_id')
        st_lines = st_lines.filtered(
            lambda line: line.transaction_uuid in pos_payments_by_id
            and line.cron_last_check < pos_payments_by_id[line.transaction_uuid][:1].session_id.stop_at
        )
        if st_lines:
            st_lines.cron_last_check = False
            self.env.ref('account_accountant.auto_reconcile_bank_statement_line')._trigger()

    def _create_bank_statements_from_queue(self, transaction_queue):
        """
        :journal: journal record for create statement line
        :transaction_queue: transaction queue records for create statement lines
        """
        # The customers of the batch's Odoo payments (website, invoice), in one search
        payment_ids = [json.loads(line.transaction_json).get('paymentId') for line in transaction_queue if line.transaction_json]
        transactions = self.env['payment.transaction'].search([
            ('provider_reference', 'in', [payment_id for payment_id in payment_ids if payment_id]),
            ('provider_id.code', '=', 'mollie'),
        ])
        partners_by_payment_id = {tx.provider_reference: tx.partner_id.commercial_partner_id for tx in transactions}

        transaction_lines = []
        for line in transaction_queue:
            transaction_line = {
                'date': line.transaction_date.strftime(DEFAULT_SERVER_DATE_FORMAT),
                'payment_ref': line.payment_ref,
                'amount': line.amount,
                'mollie_transaction_id': line.transaction_id,
                # Odoo matches it with the account.payment of the same id. Only the main line of a payment, refund or
                # capture (payment_ref is Mollie's type there): fee lines, failed payments and chargeback reversals
                # share that id but don't settle that payment.
                'transaction_uuid': line.transaction_id if line.payment_ref in ('payment', 'refund', 'capture') else False,
                'journal_id': line.journal_id.id,
                'mollie_queue_id': line.id
            }
            if line.transaction_json:
                transaction_line.update(line._prepare_extra_queue_data(partners_by_payment_id))
            transaction_lines.append(transaction_line)
        if transaction_lines:
            self.env['account.bank.statement.line'].create(transaction_lines)

    def _prepare_extra_queue_data(self, partners_by_payment_id):
        """ Statement line values taken from the balance transaction itself, without calling the Mollie API:
        the info shown in the payment dialog, the label and the partner.
        :partners_by_payment_id dict: Mollie payment id -> customer of the Odoo payment
        :return dict: mollie_balance_json_info, payment_ref, partner_id
        """
        self.ensure_one()
        json_info = json.loads(self.transaction_json)
        json_info['MollieType'] = self.payment_ref
        json_info['balance_transaction_id'] = self.balance_transaction_id
        extra_data = {
            'mollie_balance_json_info': json.dumps(json_info),
            'payment_ref': self._generate_balance_payment_ref(json_info, self.payment_ref),
        }

        partner = partners_by_payment_id.get(json_info.get('paymentId'))
        if partner:
            extra_data['partner_id'] = partner.id

        self._set_custom_extra_data(json_info, extra_data)
        return extra_data

    def _set_custom_extra_data(self, json_info, extra_data):
        """ Hook to add more to the statement line, e.g. a custom label or more info.
        :json_info dict: the balance transaction's context (paymentId, paymentDescription...), MollieType and
            balance_transaction_id. For the full Mollie payment (metadata, orderId), call
            self._api_get_transaction_data(json_info): one API call per line, so the sync gets slower.
        :extra_data dict: statement line values, update it directly
        """
        return True

    def _generate_balance_payment_ref(self, json_info, tx_type):
        """ The label of the statement line
        :json_info dict: the balance transaction's context
        :tx_type str: Mollie's balance transaction type
        :return str: payment reference
        """
        # A refund, capture or chargeback has a description of its own, the payment's comes after it
        for key in ('refundDescription', 'captureDescription', 'chargebackDescription', 'paymentDescription'):
            if json_info.get(key):
                return json_info[key]
        if json_info.get('paymentId'):
            return tx_type + ' for ' + json_info['paymentId']
        # Transfers, invoice compensations: no payment, the type is the label
        return tx_type

    def unlink(self):
        if self.filtered_domain([('state', '=', 'reconciled')]):
            raise ValidationError(_('You cannot delete lines with reconciled statements.'))
        self.mapped('statement_line_ids').unlink()
        return super().unlink()

    def action_generate_statement_lines_from_queue(self):
        """open wizard for generate statement lines"""
        return {
            "name": _("Generate Statements"),
            "type": "ir.actions.act_window",
            "res_model": "sync.mollie.statement.line",
            "target": "new",
            "views": [[False, "form"]],
            "context": {"is_modal": True},
        }

    # =================
    # API CALLS METHODS
    # =================

    def _api_get_transaction_data(self, transaction_json):
        """ Fetch transaction data from mollie api"""
        transaction_data = {}
        if transaction_json and transaction_json.get('paymentId'):
            api_endpoint = f"/payments/{transaction_json['paymentId']}"
            transaction_data = self.journal_id._mollie_api_server_call(api_endpoint)
            if transaction_data.get('error'):
                self.reason_of_exception = transaction_data.get('error')
                return {}
        return transaction_data
