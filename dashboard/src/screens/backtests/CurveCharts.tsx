import { Area, AreaChart, CartesianGrid, ReferenceLine, XAxis, YAxis } from 'recharts'
import type { CurvePoint } from '@/api/backtests'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { ChartContainer, ChartTooltip, ChartTooltipContent } from '@/components/ui/chart'
import { formatMoment, formatMoney, formatTick } from '@/lib/format'
import { timeAxis } from '@/screens/backtests/time-axis'

interface PlottedPoint {
  time: number
  /** Only for the point's place in the chart. */
  value: number
  /** The amount as the gateway sent it. */
  amount: string
}

/** The P&L curve above its drawdown, which falls below zero as the P&L falls from its peak. */
export function CurveCharts({ curve }: { curve: readonly CurvePoint[] }) {
  return (
    <div className="flex flex-col gap-6">
      <CurveChart
        title="P&L curve"
        description="After fees, in the Quote asset"
        seriesName="P&L"
        color="var(--chart-2)"
        points={curve.map(({ timestamp, pnl }) => ({
          time: Date.parse(timestamp),
          value: Number(pnl),
          amount: pnl,
        }))}
      />
      <CurveChart
        title="Drawdown"
        description="How far the P&L is below its highest point so far, in the Quote asset"
        seriesName="Drawdown"
        color="var(--destructive)"
        points={curve.map(({ timestamp, drawdown }) => ({
          time: Date.parse(timestamp),
          value: 0 - Number(drawdown),
          amount: drawdown,
        }))}
      />
    </div>
  )
}

interface CurveChartProps {
  title: string
  description: string
  seriesName: string
  color: string
  points: PlottedPoint[]
}

function CurveChart({ title, description, seriesName, color, points }: CurveChartProps) {
  return (
    <Card role="region" aria-label={title}>
      <CardHeader>
        <CardTitle>{title}</CardTitle>
        <CardDescription>{description}</CardDescription>
      </CardHeader>
      <CardContent>
        {points.length < 2 ? (
          <p className="py-6 text-center text-muted-foreground">
            The run was too short for a curve
          </p>
        ) : (
          <Plot seriesName={seriesName} color={color} points={points} />
        )}
      </CardContent>
    </Card>
  )
}

function Plot({ seriesName, color, points }: Omit<CurveChartProps, 'title' | 'description'>) {
  const axis = timeAxis(points[0]?.time ?? 0, points.at(-1)?.time ?? 0)
  return (
    <ChartContainer
      config={{ value: { label: seriesName, color } }}
      className="aspect-auto h-56 w-full"
    >
      {/* The shared syncId shows the same moment in both charts. */}
      <AreaChart
        accessibilityLayer
        data={points}
        syncId="backtest"
        syncMethod="value"
        margin={{ top: 8, right: 24 }}
      >
        <CartesianGrid vertical={false} />
        <XAxis
          dataKey="time"
          type="number"
          scale="time"
          domain={['dataMin', 'dataMax']}
          ticks={axis.ticks}
          tickFormatter={axis.format}
          tickLine={false}
          axisLine={false}
          tickMargin={8}
        />
        <YAxis width="auto" tickFormatter={formatTick} tickLine={false} axisLine={false} />
        <ReferenceLine y={0} stroke="var(--border)" />
        <ChartTooltip
          content={
            <ChartTooltipContent
              labelFormatter={(_, items) => <TooltipTime point={items[0]?.payload} />}
              formatter={(_value, _name, _item, _index, point) => (
                <TooltipAmount name={seriesName} point={point} />
              )}
            />
          }
        />
        <Area
          dataKey="value"
          type="linear"
          stroke="var(--color-value)"
          strokeWidth={2}
          fill="var(--color-value)"
          fillOpacity={0.12}
          isAnimationActive={false}
        />
      </AreaChart>
    </ChartContainer>
  )
}

function TooltipTime({ point }: { point: PlottedPoint | undefined }) {
  return point && formatMoment(new Date(point.time).toISOString())
}

function TooltipAmount({ name, point }: { name: string; point: unknown }) {
  return (
    <div className="flex w-full justify-between gap-4">
      <span className="text-muted-foreground">{name}</span>
      <span className="font-medium tabular-nums">
        {formatMoney((point as PlottedPoint).amount)}
      </span>
    </div>
  )
}
