import { isBuilderError, type Portfolio, type SnapshotResponse } from '../../contract.ts'
import { Age, BuilderErrorNote, LiveStatus, Skeleton } from '../../components/ui.tsx'
import { direction, money, pct, signedMoney, signedPct } from '../../lib/format.ts'
import { isoToEpoch } from '../../lib/time.ts'

function HaltMeter({ portfolio }: { portfolio: Portfolio }) {
  const h = portfolio.halt
  const lost = Math.max(0, -portfolio.day_pl_pct)
  const used = Math.min(1, Math.max(0, h.used_frac))
  const level = h.tripped || used >= 1 ? 'bad' : used >= 0.6 ? 'warn' : 'ok'
  return (
    <div className="min-w-0 w-full">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <h3 className="m-0 text-xs font-medium text-muted">Daily loss limit</h3>
        <p className="m-0 text-xs text-muted">
          {h.tripped ? (
            <span className="badge badge--bad">Halted: new buys blocked</span>
          ) : (
            <>
              <span className="mono text-ink">{pct(lost)}</span> / <span className="mono">{pct(h.limit, 0)}</span>
            </>
          )}
        </p>
      </div>
      <div
        className="meter mt-2"
        role="meter"
        aria-label="Share of today's loss limit used"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(used * 100)}
        aria-valuetext={`${Math.round(used * 100)}% of the daily loss limit used`}
      >
        <div className="meter__fill" data-level={level} style={{ width: `${Math.max(used * 100, used > 0 ? 2 : 0)}%` }} />
      </div>
      <p className="m-0 mt-1.5 text-[0.6875rem] text-muted">Halts {h.applies_to}.</p>
      <LiveStatus
        message={h.tripped ? 'Daily loss halt tripped: new buys are blocked.' : 'Daily loss halt clear: new buys are allowed.'}
      />
    </div>
  )
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="m-0 mt-0.5 mono text-[0.9375rem] text-ink">{value}</dd>
    </div>
  )
}

/**
 * Minimalist hero equity readout: clean balance hierarchy, day P&L, subtle
 * liquidity figures, and a hairline daily loss meter.
 */
export function AccountBand({
  snapshot,
  stale,
}: {
  snapshot: SnapshotResponse | undefined
  stale: boolean
}) {
  const asOf = snapshot ? isoToEpoch(snapshot.as_of) : null
  const portfolio = snapshot?.portfolio

  return (
    <section
      aria-labelledby="account-title"
      className="account border-b border-rule pb-7"
      data-stale={stale ? 'true' : undefined}
    >
      <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-muted">
        <h2 id="account-title" className="m-0 text-xs font-medium tracking-wide uppercase text-muted">
          Account
        </h2>
        {portfolio && !isBuilderError(portfolio) ? (
          <>
            <span className={`tag ${portfolio.paper ? 'tag--neutral' : 'tag--bad'}`}>
              {portfolio.paper ? 'Paper' : 'Live money'}
            </span>
            <span className="mono">{portfolio.status || 'status unknown'}</span>
          </>
        ) : null}
        {stale ? <span className="tag tag--warn">Stale</span> : null}
        {asOf !== null ? (
          <span className="sm:ml-auto">
            <Age epoch={asOf} prefix="reported " />
          </span>
        ) : null}
      </div>

      {!snapshot ? (
        <div className="mt-4 flex flex-wrap gap-8">
          <Skeleton className="h-12 w-64" />
          <Skeleton className="h-12 w-72" />
        </div>
      ) : isBuilderError(portfolio) || !portfolio ? (
        <div className="mt-4">
          <BuilderErrorNote what="the account" message={portfolio?.error ?? 'no account section'} />
        </div>
      ) : (
        <div className="mt-3 flex flex-wrap items-end justify-between gap-x-10 gap-y-6">
          <div className="min-w-0">
            <p className="sr-only">Equity</p>
            <p className="m-0 mono text-[2.25rem] leading-none font-semibold tracking-tight sm:text-[2.875rem]">
              {money(portfolio.equity)}
            </p>
            <p className={`m-0 mt-2 mono text-sm ${direction(portfolio.day_pl)}`}>
              {signedMoney(portfolio.day_pl)} ({signedPct(portfolio.day_pl_pct)}) today
            </p>
          </div>
          <div className="flex min-w-0 flex-col gap-4">
            <dl className="m-0 grid grid-cols-3 gap-x-8 gap-y-2">
              <Stat label="Cash" value={money(portfolio.cash)} />
              <Stat label="Buying power" value={money(portfolio.buying_power)} />
              <Stat label="Previous close" value={money(portfolio.last_equity)} />
            </dl>
            <HaltMeter portfolio={portfolio} />
          </div>
        </div>
      )}
    </section>
  )
}
