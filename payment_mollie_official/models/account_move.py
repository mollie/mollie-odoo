# -*- coding: utf-8 -*-
from odoo import models, fields, _
from odoo.exceptions import UserError


class AccountMove(models.Model):
    _inherit = "account.move"

    def _post(self, soft=True):
        """ Vouchers might create extra payment record for reminder amount
            when 2 diffrent journal are there 2 payment records are created
            so we need to process second payment if present.
        """
        posted = super()._post(soft)

        for invoice in posted.filtered(lambda move: move.is_invoice()):
            payments = invoice.mapped('transaction_ids.mollie_reminder_payment_id')
            move_lines = payments.move_id.line_ids.filtered(lambda line: line.account_type in ('asset_receivable', 'liability_payable') and not line.reconciled)
            for line in move_lines:
                invoice.js_assign_outstanding_line(line.id)
        return posted

    # To proccess refunds from credit notes

    valid_for_mollie_refund = fields.Boolean(compute="_compute_valid_for_mollie_refund")

    def _get_mollie_payment_data_for_refund(self):
        self.ensure_one()
        mollie_txs = self._find_valid_mollie_transactions()

        if not self.move_type == 'out_refund' or not mollie_txs:
            return False, mollie_txs

        # TODO: Need to handle multiple transection
        if len(mollie_txs) > 1:
            raise UserError(self.env._("Multiple mollie transactions are linked with invoice. Please refund manually from mollie portal"))

        # In sudo mode to read provider fields, same as `payment.transaction.action_refund`.
        payment_record = mollie_txs.provider_id.sudo()._api_mollie_get_payment_data(
            mollie_txs.provider_reference, force_payment=True
        )
        return payment_record, mollie_txs

    def _compute_valid_for_mollie_refund(self):
        for move in self:
            has_mollie_tx = False
            if move.move_type == 'out_refund' and move._find_valid_mollie_transactions() and move.state == "posted":
                has_mollie_tx = True
            move.valid_for_mollie_refund = has_mollie_tx

    def _find_valid_mollie_transactions(self):
        self.ensure_one()
        # In sudo mode, as users who can open the credit note may not read transactions or sales orders.
        move_sudo = self.sudo()

        def _is_valid_mollie_tx(tx):
            return tx.state == 'done' and tx.provider_code == 'mollie'

        # CASE 1: For the credit notes generated from invoice
        transactions = move_sudo.reversed_entry_id.transaction_ids.filtered(_is_valid_mollie_tx)

        # CASE 2: For the credit note generated due to returns of delivery
        # TODO: In this case credit note is generated from Sale order and so both invoice are not linked as reversal move.
        # this module does not have direct dependencies on the sales module. We are checking fields in move line to check sale order is linked.
        # and we get transactions info from sale order. May be, we can create glue module for this.
        if not transactions and 'sale_line_ids' in self.invoice_line_ids._fields:
            transactions = move_sudo.invoice_line_ids.mapped('sale_line_ids.order_id.transaction_ids').filtered(_is_valid_mollie_tx)

        return transactions

    def action_register_refund_payment(self):
        self.ensure_one()
        self.check_access('write')
        context = {
            'active_model': 'account.move',
            'active_ids': self.ids,
        }
        action = {
            'name': self.env._('Register Refund Payment'),
            'res_model': 'account.payment.register',
            'view_mode': 'form',
            'context': context,
            'target': 'new',
            'type': 'ir.actions.act_window',
        }
        payment_record, mollie_tx = self._get_mollie_payment_data_for_refund()
        # `amountRemaining` is omitted by Mollie when the payment is not paid (e.g. only authorized).
        amount_remaining = payment_record.get('amountRemaining')
        if not mollie_tx or not amount_remaining:
            return action

        currency = amount_remaining.get('currency')
        if currency and currency != self.currency_id.name:
            raise UserError(self.env._(
                "Cannot refund via Mollie because the credit note currency (%(move_currency)s) "
                "differs from the Mollie payment currency (%(payment_currency)s).",
                move_currency=self.currency_id.name,
                payment_currency=currency,
            ))

        remaining_amount = float(amount_remaining['value'])
        context.update({
            'default_amount': min(self.amount_residual, remaining_amount),
            'default_is_mollie_refund': True,
            'default_max_mollie_amount': remaining_amount,
            'default_mollie_transecion_id': mollie_tx.id,
        })
        if mollie_tx.payment_id.journal_id:
            context['default_journal_id'] = mollie_tx.payment_id.journal_id.id

        return action
