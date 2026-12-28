# -*- coding: utf-8 -*-

from . import controllers
from . import models
from . import wizard


def post_init_hook(env):
    """Update refund and manual capture support flags for existing Mollie payment methods."""
    PaymentMethod = env['payment.method'].with_context(active_test=False)
    mollie_methods = PaymentMethod.search([
        ('provider_id.code', '=', 'mollie'),
        ('primary_payment_method_id', '=', False),
        ('code', '!=', 'unknown'),
    ])
    for code, methods in mollie_methods.grouped('code').items():
        methods.write(PaymentMethod._mollie_get_feature_support_vals(code))
