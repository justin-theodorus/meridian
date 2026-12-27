import { OctagonX, Play } from 'lucide-react'
import { type MouseEvent, type ReactNode, useState } from 'react'
import { GatewayError } from '@/api/client'
import {
  type KillSwitch,
  type KillSwitchAction,
  useGlobalKillSwitch,
  useKillSwitch,
  useSetKillSwitch,
} from '@/api/kill-switch'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { FieldError } from '@/components/ui/field'
import { Spinner } from '@/components/ui/spinner'
import { formatMoment } from '@/lib/format'

/** The state of the Kill switches that can stop an Account, and the button for its own. */
export function KillSwitchControl({ accountId }: { accountId: string }) {
  const own = useKillSwitch(accountId)
  const global = useGlobalKillSwitch()
  // Engaging twice changes nothing, so it is also what an unknown state offers.
  const action = own.data?.is_engaged ? 'release' : 'engage'
  return (
    <div role="group" aria-label="Kill switch" className="flex flex-wrap items-center gap-2">
      <div aria-live="polite" className="flex flex-wrap items-center gap-2">
        <StateBadge name="Kill switch" state={own.data} isOutdated={own.isError} />
        {/* Known to be released is the usual state and needs no second badge. */}
        {(global.data?.is_engaged !== false || global.isError) && (
          <StateBadge name="Global Kill switch" state={global.data} isOutdated={global.isError} />
        )}
      </div>
      <KillSwitchDialog accountId={accountId} nextAction={action} />
    </div>
  )
}

interface StateBadgeProps {
  name: string
  state: KillSwitch | undefined
  isOutdated: boolean
}

function StateBadge({ name, state, isOutdated }: StateBadgeProps) {
  if (!state) {
    return <Badge variant="outline">{name}: unknown</Badge>
  }
  return (
    <Badge
      variant={state.is_engaged ? 'destructive' : isOutdated ? 'outline' : 'secondary'}
      // A long state wraps on a phone, where one line would be cut off.
      className="h-auto min-h-5 shrink whitespace-normal"
    >
      {name}: {state.is_engaged ? 'engaged' : 'released'}
      {state.engaged_at && ` since ${formatMoment(state.engaged_at)}`}
      {isOutdated && ' (may be out of date)'}
    </Badge>
  )
}

interface DialogText {
  button: string
  buttonVariant: 'destructive' | 'outline'
  icon: typeof OctagonX
  title: string
  description: ReactNode
  confirm: string
  confirmVariant: 'destructive' | 'default'
}

const DIALOGS: Record<KillSwitchAction, DialogText> = {
  engage: {
    button: 'Engage Kill switch',
    buttonVariant: 'destructive',
    icon: OctagonX,
    title: 'Engage the Kill switch?',
    description:
      'New Orders of this Account are refused and its open ones are canceled, until you release it. Positions stay open.',
    confirm: 'Engage',
    confirmVariant: 'destructive',
  },
  release: {
    button: 'Release Kill switch',
    buttonVariant: 'outline',
    icon: Play,
    title: 'Release the Kill switch?',
    description:
      'This Account can place Orders again, and so can its Bots, unless the global Kill switch is engaged. Canceled Orders do not come back. Release it only once no Order is open, or some may stay open.',
    confirm: 'Release',
    confirmVariant: 'default',
  },
}

interface KillSwitchDialogProps {
  accountId: string
  nextAction: KillSwitchAction
}

function KillSwitchDialog({ accountId, nextAction }: KillSwitchDialogProps) {
  const [isOpen, setIsOpen] = useState(false)
  // Fixed on opening, so that a change made elsewhere does not turn the question around.
  const [action, setAction] = useState(nextAction)
  const setKillSwitch = useSetKillSwitch(accountId)
  const { button, buttonVariant, icon: Icon } = DIALOGS[nextAction]
  const { title, description, confirm: confirmLabel, confirmVariant } = DIALOGS[action]
  const { error, isPending } = setKillSwitch

  function changeOpen(open: boolean) {
    if (isPending) {
      return
    }
    if (open) {
      setKillSwitch.reset()
      setAction(nextAction)
    }
    setIsOpen(open)
  }

  function confirm(event: MouseEvent) {
    // Stays open until the gateway has answered, to show a failure.
    event.preventDefault()
    setKillSwitch.mutate(action, { onSuccess: () => setIsOpen(false) })
  }

  return (
    <AlertDialog open={isOpen} onOpenChange={changeOpen}>
      <AlertDialogTrigger asChild>
        <Button variant={buttonVariant}>
          <Icon data-icon="inline-start" />
          {button}
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{title}</AlertDialogTitle>
          <AlertDialogDescription>{description}</AlertDialogDescription>
        </AlertDialogHeader>
        {error && <FieldError>{failureMessage(error, action)}</FieldError>}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={isPending}>Cancel</AlertDialogCancel>
          <AlertDialogAction variant={confirmVariant} onClick={confirm} disabled={isPending}>
            {isPending && <Spinner data-icon="inline-start" />}
            {confirmLabel}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

function failureMessage(error: Error, action: KillSwitchAction): string {
  if (error instanceof GatewayError) {
    return `Could not ${action} it: ${error.message}`
  }
  return `The gateway did not confirm it. Try again: to ${action} it twice does no harm.`
}
