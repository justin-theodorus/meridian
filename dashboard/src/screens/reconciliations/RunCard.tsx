import { CloudDownload, FileUp } from 'lucide-react'
import { type FormEvent, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, FieldDescription, FieldError, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Spinner } from '@/components/ui/spinner'

/** The gateway's own limit. A browser may lose its answer if it refuses a file halfway. */
const MAX_CSV_BYTES = 1024 * 1024

interface RunCardProps {
  isRunning: boolean
  /** Given the CSV to compare with, or null to pull the records from the Venue. */
  onRun: (csv: File | null) => void
}

export function RunCard({ isRunning, onRun }: RunCardProps) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>Run a Reconciliation</CardTitle>
        <CardDescription>
          Compares the Ledger with the Venue’s records since the latest Venue grant, and the
          gateway’s Exposure with the Ledger’s positions. Run it while the Account is quiet, or
          fills still on their way can show up as differences.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-6">
        <Button className="self-start" onClick={() => onRun(null)} disabled={isRunning}>
          <CloudDownload data-icon="inline-start" />
          Pull from the Venue
        </Button>
        <CsvForm isRunning={isRunning} onRun={onRun} />
        <div role="status" className="empty:-mt-6">
          {isRunning && (
            <span className="flex items-center gap-2 text-muted-foreground">
              <Spinner role="presentation" aria-label={undefined} />
              Running. This can take a minute, because differences are checked again before they
              count.
            </span>
          )}
        </div>
      </CardContent>
    </Card>
  )
}

function CsvForm({ isRunning, onRun }: RunCardProps) {
  const [csv, setCsv] = useState<File | null>(null)
  const isTooLarge = csv !== null && csv.size > MAX_CSV_BYTES

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!csv || isTooLarge || isRunning) {
      return
    }
    onRun(csv)
    // Browsers cannot read a file that was edited after it was chosen, so it is chosen anew.
    event.currentTarget.reset()
    setCsv(null)
  }

  return (
    <form onSubmit={submit} className="flex flex-col gap-3">
      <Field data-invalid={isTooLarge}>
        <FieldLabel htmlFor="venue-csv">CSV of the Venue’s records</FieldLabel>
        <Input
          id="venue-csv"
          type="file"
          accept=".csv,text/csv"
          className="max-w-md"
          aria-describedby={isTooLarge ? 'venue-csv-error venue-csv-form' : 'venue-csv-form'}
          aria-invalid={isTooLarge}
          onChange={(event) => setCsv(event.target.files?.[0] ?? null)}
        />
        {isTooLarge && <FieldError id="venue-csv-error">The CSV is larger than 1 MiB.</FieldError>}
        <FieldDescription id="venue-csv-form" className="wrap-anywhere">
          Its first line is{' '}
          <code>
            record,asset,amount,venue_fill_id,symbol,side,price,quantity,fee,fee_asset,filled_at
          </code>
          . A <code>balance</code> row fills in asset and amount, a <code>fill</code> row the
          others. A time looks like <code>2026-01-02T03:04:05Z</code>. Balances include what open
          Orders lock. Export it after the latest Venue reset.
        </FieldDescription>
      </Field>
      <Button
        type="submit"
        variant="outline"
        className="self-start"
        disabled={isRunning || !csv || isTooLarge}
      >
        <FileUp data-icon="inline-start" />
        Compare the CSV
      </Button>
    </form>
  )
}
