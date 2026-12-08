import { useSearchParams } from 'react-router'

import { isBuilderError, type SnapshotResponse } from '../../contract.ts'
import { LiveStatus } from '../../components/ui.tsx'
import { direction, signedMoney } from '../../lib/format.ts'
import { useSnapshot } from '../../lib/queries.ts'
import { isStaleStatus, useSnapshotStatus } from '../../lib/status.ts'
import { useDocumentTitle } from '../../lib/useDocumentTitle.ts'
import { AccountBand } from './AccountBand.tsx'
import { BoardPanel } from './BoardPanel.tsx'
import { ChartPanel } from './ChartPanel.tsx'
import { engineState } from './engine.ts'
import { EnginePanel } from './EnginePanel.tsx'
import { ExecutionsPanel } from './ExecutionsPanel.tsx'
import { JournalPanel } from './JournalPanel.tsx'
import { PositionsPanel } from './PositionsPanel.tsx'

type DetailPanel = 'board' | 'engine' | 'executions' | 'journal'

const DETAIL_PANELS: readonly DetailPanel[] = ['board', 'engine', 'executions', 'journal']

function parseDetailPanel(raw: string | null): DetailPanel | null {
  return raw && (DETAIL_PANELS as readonly string[]).includes(raw) ? (raw as DetailPanel) : null
}

function WorkspaceBar({
  snapshot,
  active,
  onToggle,
}: {
  snapshot: SnapshotResponse | undefined
  active: DetailPanel | null
  onToggle: (panel: DetailPanel) => void
}) {
  const board = snapshot?.board
  const journal = snapshot?.journal
  const executions = snapshot?.executions

  const boardError = isBuilderError(board)
  const longCount =
    board && !boardError ? board.rows.filter((r) => r.priority > 0 || r.bias === 'long').length : null

  const journalError = isBuilderError(journal)
  const eng = journal && !journalError ? engineState(journal.engine) : null
  const journalCount = journal && !journalError ? journal.rows.length : null

  const execError = isBuilderError(executions)
  const realized = executions && !execError ? executions.realized_pnl : null

  return (
    <div className="drawer-bar" role="group" aria-label="Details">
      <button
        type="button"
        className="drawer-tab"
        aria-expanded={active === 'board'}
        aria-controls="workspace-detail"
        onClick={() => onToggle('board')}
      >
        <span>Rotation board</span>
        {boardError ? (
          <span className="status-dot status-dot--bad" aria-label="error" />
        ) : longCount !== null ? (
          <span className="drawer-tab__meta">{longCount} long</span>
        ) : null}
      </button>

      <button
        type="button"
        className="drawer-tab"
        aria-expanded={active === 'engine'}
        aria-controls="workspace-detail"
        onClick={() => onToggle('engine')}
      >
        {journalError ? (
          <span className="status-dot status-dot--bad" aria-hidden="true" />
        ) : eng ? (
          <span className={`status-dot status-dot--${eng.tone}`} aria-hidden="true" />
        ) : null}
        <span>Engine</span>
        {journalError ? (
          <span className="drawer-tab__meta down">error</span>
        ) : eng ? (
          <span className={`drawer-tab__meta ${eng.tone === 'warn' ? 'warn' : eng.tone === 'bad' ? 'down' : ''}`}>
            {eng.label.replace(/^Engine\s+/i, '')}
          </span>
        ) : null}
      </button>

      <button
        type="button"
        className="drawer-tab"
        aria-expanded={active === 'executions'}
        aria-controls="workspace-detail"
        onClick={() => onToggle('executions')}
      >
        <span>Executions</span>
        {execError ? (
          <span className="status-dot status-dot--bad" aria-label="error" />
        ) : realized !== null ? (
          <span className={`drawer-tab__meta ${direction(realized)}`}>{signedMoney(realized)}</span>
        ) : null}
      </button>

      <button
        type="button"
        className="drawer-tab"
        aria-expanded={active === 'journal'}
        aria-controls="workspace-detail"
        onClick={() => onToggle('journal')}
      >
        <span>Journal</span>
        {journalError ? (
          <span className="status-dot status-dot--bad" aria-label="error" />
        ) : journalCount !== null ? (
          <span className="drawer-tab__meta">{journalCount}</span>
        ) : null}
      </button>
    </div>
  )
}

/**
 * Minimalist focused terminal: hero account, open positions, and a full-width
 * signal chart sit front-and-center; secondary panels (rotation board, engine
 * health, executions, and signal journal) open cleanly on demand with live
 * status chips always visible in the bar.
 */
export function TerminalPage() {
  useDocumentTitle('Terminal')
  const { data: snapshot } = useSnapshot()
  const stale = isStaleStatus(useSnapshotStatus())
  const [params, setParams] = useSearchParams()
  const active = parseDetailPanel(params.get('panel'))

  const journal = snapshot?.journal
  const engine = journal && !isBuilderError(journal) ? engineState(journal.engine) : null

  const toggle = (panel: DetailPanel) => {
    const next = new URLSearchParams(params)
    if (active === panel) next.delete('panel')
    else next.set('panel', panel)
    setParams(next, { replace: true })
  }

  return (
    <div className="space-y-6">
      <h1 className="sr-only">Terminal</h1>
      <LiveStatus message={engine ? `${engine.label}. ${engine.detail}` : null} />

      <AccountBand snapshot={snapshot} stale={stale} />

      {engine && engine.tone !== 'ok' ? (
        <div className={`banner ${engine.tone === 'bad' ? 'banner--bad' : ''}`} role="status">
          <p className="m-0">
            <strong>{engine.label}.</strong> {engine.detail}
          </p>
          {active !== 'engine' ? (
            <button type="button" className="btn ml-auto" onClick={() => toggle('engine')}>
              Inspect engine
            </button>
          ) : null}
        </div>
      ) : null}

      <PositionsPanel snapshot={snapshot} stale={stale} />

      {snapshot ? (
        <ChartPanel symbols={snapshot.symbols} stale={stale} />
      ) : (
        <section className="panel" aria-label="Signal chart">
          <div className="panel__body">
            <div className="skeleton h-[26rem]" aria-hidden="true" />
          </div>
        </section>
      )}

      <section aria-label="Workspace details" className="space-y-4 pt-1">
        <WorkspaceBar snapshot={snapshot} active={active} onToggle={toggle} />
        <div id="workspace-detail">
          {active === 'board' ? <BoardPanel snapshot={snapshot} stale={stale} /> : null}
          {active === 'engine' ? <EnginePanel snapshot={snapshot} stale={stale} /> : null}
          {active === 'executions' ? <ExecutionsPanel snapshot={snapshot} stale={stale} /> : null}
          {active === 'journal' ? <JournalPanel snapshot={snapshot} stale={stale} /> : null}
        </div>
      </section>
    </div>
  )
}
