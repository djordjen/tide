import { useMemo, useRef, useState } from "react"
import { CircleAlert, X } from "lucide-react"

import { ActionParametersForm } from "@/components/parameters"
import { Button } from "@/components/ui/button"
import { useDialogFocus } from "@/lib/dialog-focus"
import { TideApiError, type TideApi } from "@/lib/api"
import type {
  TideActionSelectionOutcome,
  TideBrowsePresentation,
  TideBrowseSelectionAction,
  TideRecord,
} from "@/lib/contracts"
import {
  selectionTargets,
  warningOnlyRefusals,
  type UnsentRefusal,
} from "@/lib/selection-targets"

type Refusal = TideActionSelectionOutcome | UnsentRefusal

interface SelectionReport {
  executed: number
  total: number
  refusals: Refusal[]
}

/**
 * One action run on each selected row, answered row by row (ruled
 * "S1 A, S2 A"): the same action a click on one record runs, its question
 * and its parameters asked once for the whole set. A row it does not apply
 * to is named in the report, never skipped quietly.
 */
export function SelectionActionDialog({
  api,
  view,
  action,
  records,
  selected,
  onClose,
  onExecuted,
}: {
  api: TideApi
  view: TideBrowsePresentation
  action: TideBrowseSelectionAction
  records: readonly TideRecord[]
  selected: ReadonlySet<string>
  onClose: () => void
  onExecuted: () => void
}) {
  const dialogRef = useRef<HTMLElement>(null)
  const keepFocusInDialog = useDialogFocus(dialogRef)
  const [running, setRunning] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [report, setReport] = useState<SelectionReport | null>(null)
  const [parameters, setParameters] = useState<Record<string, string>>({})

  const labelOf = useMemo(() => {
    const labels = new Map<string, string>()
    const first = view.columns[0]?.name
    for (const record of records) {
      const identity = String(record[view.identity_field])
      const display = first ? record[first] : null
      labels.set(
        identity,
        display === null || display === undefined ? identity : String(display),
      )
    }
    return (identity: number | string) =>
      labels.get(String(identity)) ?? String(identity)
  }, [records, view.columns, view.identity_field])

  const warningRows = warningOnlyRefusals(report?.refusals ?? [])
  const warningMessages = [
    ...new Set(
      warningRows.flatMap((outcome) =>
        outcome.issues
          .filter((issue) => issue.severity === "warning")
          .map((issue) => issue.message),
      ),
    ),
  ]

  const run = async (
    supplied: Record<string, string>,
    identities?: ReadonlySet<string>,
    acknowledge: string[] = [],
    carried?: SelectionReport,
  ) => {
    const { targets, unreadable } = selectionTargets(
      records,
      selected,
      view.identity_field,
      action.version_field,
      identities,
    )
    if (targets.length + unreadable.length === 0) {
      setError("None of the selected rows are loaded.")
      return
    }
    if (targets.length > action.limit) {
      setError(
        `${action.label} runs on at most ${action.limit.toLocaleString()} rows at once.`,
      )
      return
    }
    setRunning(true)
    setError(null)
    try {
      // A fresh key per send: a retry of rows refused by warnings is a new
      // request, and a key spent on a refusal cannot run them again.
      const result =
        targets.length > 0
          ? await api.executeActionSelection(
              action,
              targets,
              supplied,
              action.idempotent ? `web:${globalThis.crypto.randomUUID()}` : null,
              acknowledge,
            )
          : { outcomes: [], executed: 0, refused: 0 }
      const refusals: Refusal[] = [
        ...(carried?.refusals.filter(
          (outcome) =>
            !result.outcomes.some(
              (answer) => String(answer.identity) === String(outcome.identity),
            ),
        ) ?? []),
        ...result.outcomes.filter((outcome) => outcome.status === "refused"),
        ...unreadable,
      ]
      setReport({
        executed: (carried?.executed ?? 0) + result.executed,
        total: carried?.total ?? targets.length + unreadable.length,
        refusals,
      })
      if (result.executed > 0) {
        onExecuted()
      }
    } catch (caught) {
      setError(
        caught instanceof TideApiError
          ? caught.message
          : `${action.label} could not be sent.`,
      )
    } finally {
      setRunning(false)
    }
  }

  const runAnyway = () => {
    if (!report) {
      return
    }
    const identities = new Set(
      warningRows.map((outcome) => String(outcome.identity)),
    )
    const rules = [
      ...new Set(
        warningRows.flatMap((outcome) =>
          outcome.issues
            .filter((issue) => issue.severity === "warning")
            .map((issue) => issue.rule),
        ),
      ),
    ]
    void run(parameters, identities, rules, {
      executed: report.executed,
      total: report.total,
      refusals: report.refusals.filter(
        (outcome) => !identities.has(String(outcome.identity)),
      ),
    })
  }

  const count =
    selected.size === 1
      ? "One selected record."
      : `${selected.size.toLocaleString()} selected records.`
  const asks = (action.parameters ?? []).some((parameter) => parameter.required)

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-[1px]"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) {
          onClose()
        }
      }}
    >
      <section
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="tide-selection-action-title"
        tabIndex={-1}
        className="flex max-h-[min(38rem,calc(100vh-2rem))] w-full max-w-lg flex-col overflow-hidden rounded-2xl border bg-card shadow-2xl"
        onKeyDown={(event) => {
          event.stopPropagation()
          if (event.key === "Escape") {
            event.preventDefault()
            onClose()
            return
          }
          keepFocusInDialog(event)
        }}
      >
        <header className="flex items-start justify-between gap-4 border-b px-5 py-4">
          <div>
            <h2
              id="tide-selection-action-title"
              className="text-lg font-semibold"
            >
              {action.label}
            </h2>
            <p className="mt-1 text-xs text-muted-foreground">
              {count} Every row answers for itself.
            </p>
          </div>
          <Button
            type="button"
            size="icon"
            variant="ghost"
            aria-label={`Close ${action.label}`}
            onClick={onClose}
          >
            <X />
          </Button>
        </header>

        <div className="flex flex-col gap-4 overflow-y-auto px-5 py-4">
          {report === null ? (
            <>
              {action.confirm ? (
                <p className="text-sm">{action.confirm}</p>
              ) : null}
              {/* The record page's rule: a required parameter opens the
                  form and offers every declared one; an optional-only
                  action asks for nothing, its parameters a programmatic
                  door. */}
              <ActionParametersForm
                action={asks ? action : { ...action, parameters: [] }}
                submitLabel={
                  running
                    ? "Running…"
                    : `${action.label} ${selected.size.toLocaleString()}`
                }
                disabled={running}
                onRun={(supplied) => {
                  setParameters(supplied)
                  void run(supplied)
                }}
              />
            </>
          ) : (
            <div className="flex flex-col gap-3">
              <p className="text-sm font-medium">
                {action.label} ran on {report.executed.toLocaleString()} of{" "}
                {report.total.toLocaleString()}{" "}
                {report.total === 1 ? "record" : "records"}.
              </p>
              {report.refusals.length > 0 ? (
                <ul className="flex flex-col gap-2">
                  {report.refusals.map((outcome) => (
                    <li
                      key={String(outcome.identity)}
                      data-testid="selection-action-refusal"
                      className="rounded-lg border border-border/70 bg-muted/40 px-3 py-2 text-xs"
                    >
                      <span className="font-medium">
                        {labelOf(outcome.identity)}
                      </span>{" "}
                      <span className="text-muted-foreground">
                        {outcome.message ?? outcome.code ?? "refused"}
                      </span>
                    </li>
                  ))}
                </ul>
              ) : null}
              {warningMessages.length > 0 ? (
                <div
                  role="status"
                  className="rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2.5 text-xs text-amber-800 dark:text-amber-300"
                >
                  <p className="font-medium">
                    {warningRows.length === 1
                      ? "One row was refused only by warnings."
                      : `${warningRows.length} rows were refused only by warnings.`}
                  </p>
                  <ul className="mt-1 list-disc pl-4">
                    {warningMessages.map((message) => (
                      <li key={message}>{message}</li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          )}

          {error ? (
            <div
              role="alert"
              className="flex items-center gap-2 rounded-xl border border-destructive/25 bg-destructive/8 px-3 py-2.5 text-xs text-destructive"
            >
              <CircleAlert className="size-3.5 shrink-0" />
              {error}
            </div>
          ) : null}
        </div>

        {report !== null ? (
          <footer className="flex items-center justify-end gap-2 border-t px-5 py-3.5">
            <Button type="button" variant="outline" onClick={onClose}>
              Close
            </Button>
            {warningRows.length > 0 ? (
              <Button
                type="button"
                variant="outline"
                className="border-amber-500/45 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
                disabled={running}
                onClick={runAnyway}
              >
                {running ? "Running…" : "Run anyway"}
              </Button>
            ) : null}
          </footer>
        ) : null}
      </section>
    </div>
  )
}
