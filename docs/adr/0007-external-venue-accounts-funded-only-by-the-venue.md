# Accounts on an external Venue are funded only by the Venue, and Venue resets are booked, not reconciled away

An Account routed to the Binance testnet can only hold what the testnet grants it, so it never receives Cash movements or FX conversions, and SGD and IDR exist only in Simulator-routed Accounts. This keeps Reconciliation strict: every Asset in an external Account must match the Venue exactly. When the testnet resets, a Journal entry closes the old balances against the Funding account and opens the new Venue grant, open Orders become CANCELED with reason "venue reset", and a new Reconciliation period starts. Without this, the first unannounced reset would report drift that no bug caused.

## Recognizing a Venue reset

The testnet announces no reset and does not promise the same balances each time, so comparing balances with the last Venue grant is not enough. The sign is that the testnet no longer knows the oldest Order that it must know: one that is open, or that was filled since the last grant. The gateway looks it up every minute, asks twice because lookups can lag, and then checks that the balances agree: nothing is locked by an Order that seems to be gone, and the fills since the last grant no longer show.

The new Venue grant is what the Account holds when the reset is detected, as it is when an Account is created. Fills between the reset and its detection are therefore part of the grant and not of the position. The reset event follows them on the `fills` topic, so the Ledger closes them with the old balances. Orders placed since the reset stay open.

An Order whose submit got no answer may have been wiped too, even after it filled. So send recovery does not send it again while there may have been a reset, and the reset cancels it once its submit can no longer arrive.

A reset that takes nothing from Meridian, because the Account has no open Order and no fill since its last grant, is not detected. It matters only if the testnet then grants other amounts.

## Booking a Venue reset

One Journal entry empties the Account's holdings and Trading clearing accounts into the Funding account and takes the new Venue grant out of it. Its positions start over at zero with it. Fees and realized P&L stay, because a reset does not undo what was paid and earned.

A Reconciliation period follows a Journal entry instead of starting at a time. The time in the reset event is when the reset was detected, so a fill from before the reset is only told from one after it by where the Ledger booked it. The first period follows the opening Venue grant. Accounts without a Venue grant have no periods, because their Venue is never reset.
