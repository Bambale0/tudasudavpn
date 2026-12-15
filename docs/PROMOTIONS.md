# YooKassa promos

The private Telegram admin menu opens **Промокоды**. Use its command to create
a code with a percentage discount, fixed RUB discount or bonus days. Set the
maximum number of orders and optionally a last eligible UTC date. The code
matches ASCII letters, digits and hyphens without case sensitivity. An existing
code's terms are immutable. Use a new code for different terms.

Enter the code on the independent storefront. Order creation reserves a slot
under a PostgreSQL lock. One Telegram account may hold or use one slot per
code. A payment with a verified cancellation releases its slot. Pending,
ambiguous, paid and refunded orders retain their slots. Disabling a code
affects new orders. Existing orders keep their exact amount and duration.

Discounts use integer kopecks, with percentage discounts rounded down to
one kopeck. Codes yielding a zero payment are rejected by the paid checkout;
use the separate trial or manual issuance paths for free access.
