# Finance dashboard

The private Telegram admin menu opens **Финансы**. Day, week and month are
calendar periods in UTC. Verified RUB payments are counted by confirmation
time. Refunds use the increase in the authoritative cumulative refund total
on the day it was verified. Multiple observations do not inflate refunds.

Record a dated operating expense with /expense YYYY-MM-DD RUB | Description.
The bot attributes the entry to the administrator and deduplicates replayed
Telegram messages. The reported operating balance is gross confirmed payments
less verified refunds and recorded expenses. It does not include fees or tax
unless recorded as expenses and is not an accounting statement.

Conversion counts new accounts in the current period that paid during the
same period. Repeat purchase counts buyers from the previous complete
calendar period who have already bought in the current period. The export
contains aggregate RUB amounts and counts, with no customer identifiers.
