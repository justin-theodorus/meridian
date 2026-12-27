import { NavLink, useLocation, useNavigate } from 'react-router'
import { type Account, useAccounts } from '@/api/accounts'
import { KillSwitchControl } from '@/app/KillSwitchControl'
import { screens } from '@/app/screens'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { formatDay } from '@/lib/format'

const VENUE_NAMES: Record<Account['venue'], string> = {
  simulator: 'Simulator',
  binance_testnet: 'Binance testnet',
}

/** The part of the header that is about the current Account, visible on every screen. */
export function AccountControls({ account }: { account: Account }) {
  return (
    <>
      <AccountPicker account={account} />
      <nav className="flex flex-1 flex-wrap gap-1" aria-label="Screens">
        {screens.map(({ path, title, icon: Icon }) => (
          <Button key={path} asChild variant="ghost" className="aria-[current=page]:bg-muted">
            <NavLink to={`/accounts/${account.id}/${path}`}>
              <Icon data-icon="inline-start" />
              {title}
            </NavLink>
          </Button>
        ))}
      </nav>
      <KillSwitchControl accountId={account.id} />
    </>
  )
}

function AccountPicker({ account }: { account: Account }) {
  const accounts = useAccounts().data ?? [account]
  const navigate = useNavigate()
  const screenPath = useLocation().pathname.split('/')[3] ?? ''
  return (
    <Select
      value={account.id}
      onValueChange={(id) => void navigate(`/accounts/${id}/${screenPath}`)}
    >
      <SelectTrigger aria-label="Account">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectGroup>
          {accounts.map((each) => (
            <SelectItem key={each.id} value={each.id}>
              <Badge variant="secondary">{VENUE_NAMES[each.venue]}</Badge>
              <span className="font-mono">{each.id.slice(0, 8)}</span>
              <span className="text-muted-foreground">{formatDay(each.created_at)}</span>
            </SelectItem>
          ))}
        </SelectGroup>
      </SelectContent>
    </Select>
  )
}
