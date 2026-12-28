
# Mapping of payment method codes to Mollie codes.
PAYMENT_METHODS_MAPPING = {
    'apple_pay': 'applepay',
    'google_pay': 'googlepay',
    'card': 'creditcard',
    'bank_transfer': 'banktransfer',
    'p24': 'przelewy24',
    'sepa_direct_debit': 'directdebit',
    'afterpay_riverty': 'riverty',
    "kbc_cbc": "kbc",
}

# Reverse mapping of payment method codes to Mollie codes.
MOLLIE_TO_ODOO_METHODS_MAPPING = {
    mollie_code: odoo_code
    for odoo_code, mollie_code in PAYMENT_METHODS_MAPPING.items()
}

CAPTURE_METHODS = ['creditcard', 'klarna', 'billie', 'riverty', 'vipps', 'mobilepay', 'billink']

# Payment methods that do not support partial payments (Odoo codes; include mapped aliases)
NON_PARTIAL_PAYMENT_METHODS = ['billie', 'in3', 'klarna', 'riverty', 'afterpay_riverty', 'voucher']

# Payment methods that require multiple captures
MULTI_CAPTURE_METHODS = ['klarna', 'billie']

# Payment methods supporting manual, full-only capture.
# Multiple captures for cards are disabled by default; PayPal is omitted while its manual capture feature remains in beta.
# See https://docs.mollie.com/docs/place-a-hold-for-a-payment#multiple-captures
MANUAL_CAPTURE_METHODS = ['card', 'riverty', 'afterpay_riverty', 'vipps', 'mobilepay', 'billink']

# Payment methods which doesn't support refunds.
NON_REFUND_METHODS = ['voucher', 'giftcard', 'paysafecard']

# Billing address is required by Mollie for these methods (Odoo codes + aliases).
# See https://docs.mollie.com/reference/create-payment (billingAddress).
BILLING_ADDRESS_REQUIRED_METHODS = ['klarna', 'billie', 'riverty', 'afterpay_riverty', 'in3', 'mybank']

# TODO: Develop logic to include the 'bacs' method for mandate support, as it requires a 0.00 amount for the first payment.
# Payment methods that support mandate payments
MANDATE_METHODS = ['apple_pay', 'card', 'paypal', 'belfius', 'bancontact', 'eps', 'ideal', 'kbc_cbc', 'paybybank']

# Payment methods to be added soon.
# Add billink to BILLING_ADDRESS_REQUIRED_METHODS once functional.
NEW_METHODS = ['billink', 'alma']


"""
TODO: 
1. Multi transaction refund handling & glue module - _find_valid_mollie_transactions
2. Need to check if we can create a child refund transaction when a refund is made from the Mollie Dashboard.
3. mollie_origin_payment_reference field is used anywhere else, if not then remove it.
4. mollie_reminder_payment_id, mollie_transecion_id: spelling mistakes should we add migration script for these fields?
5. Ideal isser brand inactive but still linked due to required provider. And if we unlink then then it will be considered as a primary/main methods.
"""