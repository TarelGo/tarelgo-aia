# Changelog — payments-connect

## 1.0.0 — 2026-12-27

Initial release: Stripe, PayPal REST, ЮKassa, Razorpay, CloudPayments and
Alipay (RSA2 on the standard library) behind one hardened bridge
(pay_providers / pay_test / pay_call / pay_create_payment /
pay_get_payment). PayPal tokens cached in-process with early expiry;
Alipay merchant keys parsed from PKCS#1/PKCS#8 PEM; refusals audited as
custom.payments.refused. WeChat Pay explicitly out of scope.
