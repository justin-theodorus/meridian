# The gateway keeps its own Exposure; the Ledger is not consulted for risk

Because the Ledger learns of fills asynchronously (ADR 0002), a risk check that read it could pass several fast Orders against a stale position. The gateway therefore maintains Exposure (filled position plus open Orders on the same side) and Daily loss per Account, updated in the same transaction as each Order and fill, and checks limits against that. Positions thus exist in two places on purpose: the gateway's copy is for deciding, the Ledger's is for bookkeeping, and Reconciliation compares the two.

An Order's check locks the Exposure row of its Account and symbol until the Order is saved, so concurrent Orders are checked one after another. Max position is set per symbol; max order notional and the daily loss limit are set per Account, and Daily loss adds up every symbol, which works because they share one Quote asset. Fees are left out of Daily loss, because a Venue may charge them in any Asset.

Positions and market Orders are valued at Mid. While the gateway has no Mid for a symbol it uses the Account's own last fill price. With neither, buys are valued at their own limit prices, and a market Order or a sell is rejected if a limit on size is set. A sell cannot be valued at its limit price alone, because that is only a floor: a sell priced near zero still fills at the market.

Once an Account reaches its daily loss limit, only Orders that can do nothing but shrink a position are allowed, so that a losing one can still be closed.

Daily loss is what the Account lost since 00:00 Singapore time, so a position held overnight counts from the Mid at 00:00 and not from Average cost, which would count a carried loss again each day and let a carried gain hide a loss made today. Realized P&L is still measured against Average cost, as in the Ledger. Exposure therefore also keeps the position and Average cost each Trading day began with, and Daily loss takes off the unrealized P&L that opening position had at 00:00. That way closing a position does not change the Daily loss. While the Mid at 00:00 is not known, the position counts from Average cost.
