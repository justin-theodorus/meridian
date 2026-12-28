# Accounts on an external Venue are funded only by the Venue, and Venue resets are booked, not reconciled away

An Account routed to the Binance testnet can only hold what the testnet grants it, so it never receives Cash movements or FX conversions. This keeps Reconciliation strict: every Asset in an external Account must match the Venue exactly. When the testnet resets, a Journal entry closes the old balances against the Funding account and opens the new Venue grant, open Orders become CANCELED with reason "venue reset", and a new Reconciliation period starts. Without this, the first unannounced reset would report drift that no bug caused.

## What may back an Account

A Venue account backs at most one Account. Two Accounts on it would each take its full balance as their Venue grant, and neither could match the Venue once one of them trades. The testnet's `uid` tells Venue accounts apart, because one Venue account can have several API keys. It is stored with the Account under a unique constraint, which holds across Users and when two creations race. The refusal is the same whoever owns the other Account. Accounts created before the ID was stored have none and are not covered, because a migration cannot ask the testnet for it. An Account is never deleted, so it keeps its Venue account for good, also after its API key is revoked.

Whatever the Venue account holds goes into the opening Venue grant, SGD and IDR included, as it does after a Venue reset. An earlier version of this decision kept both to Simulator-routed Accounts and refused a Venue account that held either. But a new testnet account can come with IDR, so the refusal kept Users from creating an Account, and it protected nothing. Leaving the Asset out of the Venue grant instead would hide a difference from the Venue.

## Recognizing a Venue reset

The testnet announces no reset and does not promise the same balances each time, so comparing balances with the last Venue grant is not enough. The sign is that the testnet no longer knows the oldest Order that it must know: one that is open, or that was filled since the last grant. The gateway looks it up every minute, asks twice because lookups can lag, and then checks that the balances agree: nothing is locked by an Order that seems to be gone, and the fills since the last grant no longer show.

The new Venue grant is what the Account holds when the reset is detected, as it is when an Account is created. Fills between the reset and its detection are therefore part of the grant and not of the position. The reset event follows them on the `fills` topic, so the Ledger closes them with the old balances. Orders placed since the reset stay open.

An Order whose submit got no answer may have been wiped too, even after it filled. So send recovery does not send it again while there may have been a reset, and the reset cancels it once its submit can no longer arrive.

A reset that takes nothing from Meridian, because the Account has no open Order and no fill since its last grant, is not detected. It matters only if the testnet then grants other amounts.

## Booking a Venue reset

One Journal entry empties the Account's holdings and Trading clearing accounts into the Funding account and takes the new Venue grant out of it. Its positions start over at zero with it. Fees and realized P&L stay, because a reset does not undo what was paid and earned.

A Reconciliation period follows a Journal entry instead of starting at a time. The time in the reset event is when the reset was detected, so a fill from before the reset is only told from one after it by where the Ledger booked it. The first period follows the opening Venue grant. Accounts without a Venue grant have no periods, because their Venue is never reset.

## Reconciling within one period

A Reconciliation compares the whole of the current period and nothing else. The gateway names the period by the time of its latest Venue grant, and the Ledger refuses to compare if its own current period started at another time. The gateway also asks the Venue for the oldest Order that it must know, as above. So a reset that the gateway can recognize but that is not booked everywhere yet gives no report instead of a wrong one. For an uploaded CSV this check is skipped while the Venue is unreachable, because a CSV is of most use then. A CSV does not say when it was exported, so the User must take one from after the latest reset.

The Venue's trade history can start before the period: with trades from before the Account was created, or from between a reset and its detection. The Venue grant already includes those. A fill booked in an earlier period is told by its booking. One that was never booked is told by the Venue's time, because there is nothing else to go by, and the report says how many fills were left out. If the clocks differ, or an outside trade falls between reading the balances and saving the grant, a fill can be left out wrongly, but the balances then still show it.

Fills on their way between the Venue, the gateway and the Ledger look like differences for a moment. A comparison that finds differences is therefore made again, and only the last one is kept. An Account that trades without a pause can still show some that are not real.

Simulator-routed Accounts are not reconciled this way, because they have no Reconciliation period and the Simulator keeps no balances.
