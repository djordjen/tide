import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react"
import {
  type ColumnDef,
  type ColumnOrderState,
  type ColumnSizingState,
  type SortingState,
  type Updater,
  getCoreRowModel,
  useReactTable,
} from "@tanstack/react-table"
import { useVirtualizer } from "@tanstack/react-virtual"
import {
  ArrowDown,
  ArrowUp,
  ChevronsUpDown,
  Columns3,
  Expand,
  GripVertical,
  LoaderCircle,
  RotateCcw,
  Rows3,
} from "lucide-react"

import { ColumnValueFilter } from "@/components/column-value-filter"
import type { ColumnFilterState } from "@/lib/grid-query"
import { Checkbox } from "@/components/ui/checkbox"
import { GridCellEditor } from "@/components/grid-cell-editor"
import { TideDisplayValue } from "@/components/tide-display-value"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Skeleton } from "@/components/ui/skeleton"
import type { TideApi } from "@/lib/api"
import type {
  TideBrowsePresentation,
  TideFilterInput,
  TideNamedFilterRef,
  TidePresentationColumn,
  TidePresentationFormField,
  TidePresentationManifest,
  TideRecord,
  TideRelatedSource,
  TideSortInput,
  TideSummaryValue,
} from "@/lib/contracts"
import { recordEmphasis, rowEmphasisClass } from "@/lib/emphasis"
import { formatCellValue, summaryText, summaryWord } from "@/lib/format"
import {
  clampColumnWidth,
  clearColumnLayout,
  layoutStorageKey,
  loadColumnLayout,
  saveColumnLayout,
} from "@/lib/layout-preferences"
import { cn } from "@/lib/utils"

const ROW_HEIGHT = 43

/** Per-column value filters, owned by the workspace. */
export interface GridColumnFilters {
  active: Record<string, ColumnFilterState>
  /** Every active condition except the named column's own filter. */
  conditionsExcept: (field: string) => TideFilterInput[]
  /** The chosen named filter; every funnel's list is drawn under it. */
  namedFilter: TideNamedFilterRef | null
  /** A related list's owner edge; every funnel's list is that owner's. */
  related?: TideRelatedSource | null
  onApply: (field: string, filter: ColumnFilterState | null) => void
}

/**
 * Multi-row selection for the mass-update door, owned by the workspace.
 *
 * Offered only when the manifest carries `mass_update`, so an old server
 * or a read-only principal sees the grid exactly as it always was.
 */
export interface GridSelection {
  selected: ReadonlySet<string>
  onToggle: (identity: string) => void
  onToggleAllLoaded: () => void
}

/** The one row currently editing in place, owned by the workspace. */
export interface GridInlineEdit {
  identity: string
  draft: Record<string, unknown>
  editable: ReadonlySet<string>
  errors: Record<string, string>
  fields: Record<string, TidePresentationFormField>
  saving: boolean
}

interface TideDataGridProps {
  api: TideApi
  application: string
  principal: string
  view: TideBrowsePresentation
  /**
   * Whether `view.columns` is a stored per-user arrangement rather than
   * the declared view. An arrangement is the order authority: the
   * drag-remembered order stands aside while one is active, and the
   * columns follow every change the chooser applies.
   */
  arranged?: boolean
  /** For reference cells' doors to their records. */
  views?: TidePresentationManifest["views"]
  records: TideRecord[]
  /** The whole filtered set's answers, from the newest page fetched. */
  summaries?: TideSummaryValue[] | null
  columnFilters?: GridColumnFilters | null
  selection?: GridSelection | null
  inlineEdit?: GridInlineEdit | null
  onInlineChange?: (name: string, value: unknown) => void
  onInlineSave?: () => void
  onInlineCancel?: () => void
  loading: boolean
  fetchingMore: boolean
  hasMore: boolean
  fetchMore: () => void
  sort: TideSortInput[]
  onSort: (sort: TideSortInput[]) => void
  selectedIdentity: unknown | null
  onSelect: (record: TideRecord) => void
  onOpen: (record: TideRecord) => void
  registerScrollReset: (reset: () => void) => void
  /**
   * What an empty result says. The default speaks to a browse's search
   * box and named filter; a list with neither says its own words.
   */
  emptyState?: { title: string; detail: string | null }
}

export function TideDataGrid({
  api,
  application,
  principal,
  view,
  arranged = false,
  views,
  records,
  summaries,
  columnFilters,
  selection,
  inlineEdit,
  onInlineChange,
  onInlineSave,
  onInlineCancel,
  loading,
  fetchingMore,
  hasMore,
  fetchMore,
  sort,
  onSort,
  selectedIdentity,
  onSelect,
  onOpen,
  registerScrollReset,
  emptyState = {
    title: "No matching records",
    detail:
      "Change the search text or named filter. The server applied this query to the complete secured result.",
  },
}: TideDataGridProps) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const headerRef = useRef<HTMLDivElement>(null)
  const footerRef = useRef<HTMLDivElement>(null)
  const draggedColumn = useRef<string | null>(null)
  const layoutChanged = useRef(false)
  const didInitialFit = useRef(false)
  const [containerWidth, setContainerWidth] = useState(0)
  const columnNames = useMemo(
    () => view.columns.map((column) => column.name),
    [view.columns],
  )
  const storageKey = layoutStorageKey(application, principal, view.view)
  const savedLayout = useMemo(
    () => loadColumnLayout(storageKey, columnNames),
    [columnNames, storageKey],
  )
  const defaultSizes = useMemo(
    () => defaultColumnSizes(view.columns),
    [view.columns],
  )
  const [columnOrder, setColumnOrder] = useState<ColumnOrderState>(
    arranged ? columnNames : (savedLayout?.order ?? columnNames),
  )
  // The arrangement is the order authority while one is active. Without
  // this the drag-remembered order beat a chooser reorder silently, and
  // an Apply that changed the order redrew nothing: the state below was
  // seeded once and never followed the columns it ordered.
  useEffect(() => {
    if (arranged) {
      setColumnOrder(columnNames)
    }
  }, [arranged, columnNames])
  const [columnSizing, setColumnSizing] = useState<ColumnSizingState>({
    ...defaultSizes,
    ...savedLayout?.sizes,
  })

  const columns = useMemo<ColumnDef<TideRecord>[]>(
    () =>
      view.columns.map((column) => ({
        accessorKey: column.name,
        id: column.name,
        header: column.label,
        size: columnSizing[column.name] ?? defaultSizes[column.name],
        minSize: minimumColumnWidth(column),
        maxSize: 640,
        enableSorting: view.sortable_fields.includes(column.name),
      })),
    [
      columnSizing,
      defaultSizes,
      view.columns,
      view.sortable_fields,
    ],
  )
  const sortingState = useMemo<SortingState>(
    () =>
      sort.map((item) => ({
        id: item.field,
        desc: item.descending,
      })),
    [sort],
  )

  const table = useReactTable({
    data: records,
    columns,
    getCoreRowModel: getCoreRowModel(),
    manualSorting: true,
    enableMultiSort: false,
    columnResizeMode: "onChange",
    state: {
      columnOrder,
      columnSizing,
      sorting: sortingState,
    },
    onColumnOrderChange: (updater) => {
      layoutChanged.current = true
      setColumnOrder(updater)
    },
    onColumnSizingChange: (updater) => {
      layoutChanged.current = true
      setColumnSizing(updater)
    },
    onSortingChange: (updater: Updater<SortingState>) => {
      const next =
        typeof updater === "function" ? updater(sortingState) : updater
      onSort(
        next.slice(0, 1).map((item) => ({
          field: item.id,
          descending: item.desc,
        })),
      )
    },
    getRowId: (record, index) =>
      String(record[view.identity_field] ?? `row-${index}`),
  })

  const visibleColumns = table.getVisibleLeafColumns()
  // The selection gutter lives outside the table's column model on
  // purpose: it must never be dragged, resized, persisted or sorted.
  const selectionWidth = selection ? 36 : 0
  const gridTemplate = [
    ...(selection ? ["36px"] : []),
    ...visibleColumns.map((column) => `${column.getSize()}px`),
  ].join(" ")
  const contentWidth = Math.max(
    containerWidth,
    selectionWidth +
      visibleColumns.reduce((total, column) => total + column.getSize(), 0),
  )
  const virtualizer = useVirtualizer({
    count: table.getRowModel().rows.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => ROW_HEIGHT,
    overscan: 8,
  })
  const virtualRows = virtualizer.getVirtualItems()
  const lastVirtualIndex = virtualRows.at(-1)?.index ?? -1

  // One tab stop for the whole grid, on the selected row -- the ARIA grid
  // pattern, and the only one that works here. Giving every row `tabIndex={0}`
  // spent a tab stop per visible row, and since the list is virtualized the
  // rows outside the rendered window had no node to reach at all.
  //
  // Derived from the selection rather than held beside it: moving the caret
  // selects, exactly as clicking a row does, so a second piece of state would
  // only be something for the two to disagree about.
  const rows = table.getRowModel().rows
  const selectedIndex = useMemo(
    () =>
      selectedIdentity === null || selectedIdentity === undefined
        ? -1
        : rows.findIndex(
            (row) =>
              String(row.original[view.identity_field]) ===
              String(selectedIdentity),
          ),
    [rows, selectedIdentity, view.identity_field],
  )
  const activeIndex = selectedIndex >= 0 ? selectedIndex : 0
  const pendingFocus = useRef<number | null>(null)

  const moveActiveRow = useCallback(
    (index: number) => {
      const target = Math.max(0, Math.min(index, rows.length - 1))
      const row = rows[target]
      if (!row || target === activeIndex) {
        return
      }
      // Focus is applied by the effect below rather than here: the target may
      // be outside the rendered window, in which case it has no node until
      // the scroll this schedules has produced one.
      pendingFocus.current = target
      virtualizer.scrollToIndex(target)
      onSelect(row.original)
    },
    [activeIndex, onSelect, rows, virtualizer],
  )

  // No dependency list on purpose: this has to run on whichever render first
  // materializes the row, which is one or two after the key press when the
  // grid had to scroll to reach it. The ref makes every other run a no-op.
  useEffect(() => {
    const index = pendingFocus.current
    if (index === null) {
      return
    }
    const node = scrollRef.current?.querySelector<HTMLElement>(
      `[data-row-index="${index}"]`,
    )
    if (node) {
      pendingFocus.current = null
      node.focus()
    }
  })

  // Entering an edit puts the caret in the row's first editor, once per
  // edited identity -- the editors render on this pass, so the focus waits
  // for the node the same way the roving tab stop above does.
  const focusedEdit = useRef<string | null>(null)
  useEffect(() => {
    const identity = inlineEdit?.identity ?? null
    if (identity === null || focusedEdit.current === identity) {
      focusedEdit.current = identity
      return
    }
    const editor = scrollRef.current?.querySelector<HTMLElement>(
      "[data-inline-editing] [data-tide-editor]",
    )
    if (editor) {
      focusedEdit.current = identity
      editor.focus()
    }
  })

  useEffect(() => {
    if (
      hasMore &&
      !fetchingMore &&
      records.length > 0 &&
      lastVirtualIndex >= records.length - 6
    ) {
      fetchMore()
    }
  }, [
    fetchMore,
    fetchingMore,
    hasMore,
    lastVirtualIndex,
    records.length,
  ])

  useEffect(() => {
    const element = scrollRef.current
    if (!element) {
      return
    }
    const update = () => setContainerWidth(element.clientWidth)
    update()
    if (typeof ResizeObserver === "undefined") {
      return
    }
    const observer = new ResizeObserver(update)
    observer.observe(element)
    return () => observer.disconnect()
  }, [])

  useEffect(() => {
    registerScrollReset(() => {
      if (scrollRef.current) {
        scrollRef.current.scrollTop = 0
      }
    })
  }, [registerScrollReset])

  useEffect(() => {
    if (!layoutChanged.current) {
      return
    }
    saveColumnLayout(storageKey, {
      version: 1,
      order: columnOrder,
      sizes: columnSizing,
    })
  }, [columnOrder, columnSizing, storageKey])

  const bestFit = useCallback(
    (personal = true) => {
      const context = document.createElement("canvas").getContext("2d")
      if (context) {
        context.font = "500 13px Inter, ui-sans-serif, system-ui"
      }
      const sizes = Object.fromEntries(
        view.columns.map((column) => {
          // The label is measured apart from the cells: its row also
          // carries the sort chevron and the filter funnel, which the
          // cells below it do not pay for.
          const headerWidth =
            (context
              ? context.measureText(column.label).width
              : column.label.length * 7) +
            (view.filterable_fields?.includes(column.name) ? 30 : 10)
          const values = [
            ...records.map((record) =>
              formatCellValue(
                column,
                record[column.name],
                record._tide?.protected_fields,
              ),
            ),
          ]
          // The footer is content too: a best-fit column must hold its own
          // answer, or the sum ends in an ellipsis.
          const summary = summaries?.find(
            (item) => item.field === column.name,
          )
          if (summary) {
            values.push(
              `${summaryWord(summary.function)}  ${summaryText(column, summary)}`,
            )
          }
          const measured = Math.max(
            ...values.map((value) =>
              context ? context.measureText(value).width : value.length * 7,
            ),
            headerWidth,
            minimumColumnWidth(column) - 34,
          )
          return [
            column.name,
            clampColumnWidth(measured + 34),
          ]
        }),
      )
      layoutChanged.current = personal
      setColumnSizing(sizes)
    },
    [records, summaries, view.columns, view.filterable_fields],
  )

  useEffect(() => {
    if (
      !savedLayout &&
      records.length > 0 &&
      !didInitialFit.current
    ) {
      didInitialFit.current = true
      bestFit(false)
    }
  }, [bestFit, records.length, savedLayout])

  function fillAvailableWidth() {
    const current = visibleColumns.map((column) => ({
      id: column.id,
      size: column.getSize(),
      minimum:
        minimumColumnWidth(
          view.columns.find((item) => item.name === column.id)!,
        ),
    }))
    const total = current.reduce((sum, item) => sum + item.size, 0)
    if (!containerWidth || total >= containerWidth) {
      return
    }
    const extra = containerWidth - total
    const sizes = Object.fromEntries(
      current.map((item) => [
        item.id,
        clampColumnWidth(
          Math.max(item.minimum, item.size + extra * (item.size / total)),
        ),
      ]),
    )
    layoutChanged.current = true
    setColumnSizing((existing) => ({ ...existing, ...sizes }))
  }

  function resetLayout() {
    clearColumnLayout(storageKey)
    layoutChanged.current = false
    setColumnOrder(columnNames)
    setColumnSizing(defaultSizes)
  }

  function moveColumn(target: string) {
    const source = draggedColumn.current
    draggedColumn.current = null
    if (!source || source === target) {
      return
    }
    setColumnOrder((current) => {
      const next = current.filter((name) => name !== source)
      const index = next.indexOf(target)
      next.splice(index, 0, source)
      return next
    })
    layoutChanged.current = true
  }

  return (
    <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-2xl border bg-card shadow-sm">
      <div className="flex h-10 shrink-0 items-center justify-between gap-2 border-b bg-muted/35 px-3">
        <div className="flex min-w-0 items-center gap-2 text-xs whitespace-nowrap text-muted-foreground">
          <Rows3 className="size-3.5 shrink-0" />
          <span className="shrink-0">
            {loading
              ? "Loading records"
              : `${records.length.toLocaleString()} loaded`}
          </span>
          {fetchingMore ? (
            <>
              <span className="text-border">•</span>
              <span className="flex items-center gap-1">
                <LoaderCircle className="size-3 animate-spin" />
                Loading more
              </span>
            </>
          ) : !hasMore && records.length ? (
            <>
              <span className="text-border">•</span>
              <span className="truncate">All matching records loaded</span>
            </>
          ) : null}
        </div>

        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button className="h-7 px-2.5" size="sm" variant="ghost">
              <Columns3 />
              Layout
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuLabel>Column layout</DropdownMenuLabel>
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={() => bestFit()}>
              <Expand />
              Best fit all columns
            </DropdownMenuItem>
            <DropdownMenuItem onSelect={fillAvailableWidth}>
              <Columns3 />
              Fill available width
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={resetLayout}>
              <RotateCcw />
              Reset application layout
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <div
        ref={headerRef}
        className="shrink-0 overflow-hidden border-b bg-muted/55"
      >
        <div
          role="row"
          // The same transparent left edge every data row carries, so the
          // header's columns and the rows' columns start in one place
          // whether or not a rule claimed the row.
          className="grid h-10 border-l-2 border-l-transparent select-none"
          style={{
            gridTemplateColumns: gridTemplate,
            width: contentWidth,
          }}
        >
          {selection ? (
            <div
              role="columnheader"
              className="flex items-center justify-center border-r border-border/70"
            >
              <Checkbox
                aria-label="Select all loaded rows"
                checked={
                  records.length > 0 &&
                  records.every((record) =>
                    selection.selected.has(
                      String(record[view.identity_field]),
                    ),
                  )
                }
                onCheckedChange={() => selection.onToggleAllLoaded()}
              />
            </div>
          ) : null}
          {table.getFlatHeaders().map((header) => {
            const column = view.columns.find(
              (item) => item.name === header.column.id,
            )!
            const sorted = header.column.getIsSorted()
            return (
              <div
                key={header.id}
                role="columnheader"
                aria-sort={
                  sorted === "asc"
                    ? "ascending"
                    : sorted === "desc"
                      ? "descending"
                      : "none"
                }
                className={cn(
                  "group/header relative flex min-w-0 items-center border-r border-border/70 text-xs font-semibold text-foreground last:border-r-0",
                  column.alignment === "right"
                    ? "justify-end"
                    : column.alignment === "center"
                      ? "justify-center"
                      : "justify-start",
                )}
                onDragOver={(event) => event.preventDefault()}
                onDrop={() => moveColumn(header.column.id)}
              >
                {/* The one drag source. The cell itself must not be
                    draggable: grabbing the resize border then starts a
                    native drag instead, which both shifts the column and
                    swallows the mouseup the resize tracker is waiting
                    for. The whole header stays the drop target.

                    Revealed by opacity, never display: the pointer often
                    leaves the header between mousedown and the drag
                    threshold, and a source that goes display:none in that
                    gap makes Chromium abort the drag before dragstart --
                    the probe read zero drag events until this held.
                    Overlaid absolutely so the label keeps the exact left
                    edge of the cells below it. */}
                <div
                  draggable
                  title={`Drag ${column.label} to reorder`}
                  className="absolute top-0 left-0 z-10 flex h-full w-4 cursor-grab items-center justify-center bg-muted/70 text-muted-foreground/50 opacity-0 group-hover/header:opacity-100 hover:text-muted-foreground active:cursor-grabbing"
                  onDragStart={(event) => {
                    draggedColumn.current = header.column.id
                    // Firefox will not start a drag without data aboard;
                    // jsdom's synthetic events carry no dataTransfer.
                    event.dataTransfer?.setData(
                      "text/plain",
                      header.column.id,
                    )
                    if (event.dataTransfer) {
                      event.dataTransfer.effectAllowed = "move"
                    }
                  }}
                >
                  <GripVertical className="size-3" />
                </div>
                <button
                  type="button"
                  className={cn(
                    "flex h-full min-w-0 flex-1 items-center gap-1.5 px-3 outline-none hover:bg-accent/45 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/40 disabled:cursor-default",
                    column.alignment === "right"
                      ? "justify-end"
                      : column.alignment === "center"
                        ? "justify-center"
                        : "justify-start",
                  )}
                  disabled={!header.column.getCanSort()}
                  onClick={header.column.getToggleSortingHandler()}
                >
                  <span className="truncate">{column.label}</span>
                  {header.column.getCanSort() ? (
                    sorted === "asc" ? (
                      <ArrowUp className="size-3 shrink-0 text-primary" />
                    ) : sorted === "desc" ? (
                      <ArrowDown className="size-3 shrink-0 text-primary" />
                    ) : (
                      <ChevronsUpDown className="size-3 shrink-0 text-muted-foreground/55" />
                    )
                  ) : null}
                </button>
                {columnFilters &&
                view.filterable_fields?.includes(column.name) ? (
                  <ColumnValueFilter
                    api={api}
                    view={view}
                    column={column}
                    active={columnFilters.active[column.name] ?? null}
                    otherConditions={columnFilters.conditionsExcept(
                      column.name,
                    )}
                    namedFilter={columnFilters.namedFilter}
                    related={columnFilters.related ?? null}
                    onApply={(filter) =>
                      columnFilters.onApply(column.name, filter)
                    }
                  />
                ) : null}
                <div
                  role="separator"
                  aria-label={`Resize ${column.label}`}
                  aria-orientation="vertical"
                  className={cn(
                    "absolute top-0 right-0 z-10 h-full w-1 cursor-col-resize touch-none select-none bg-transparent hover:bg-primary/55",
                    header.column.getIsResizing() && "bg-primary",
                  )}
                  onDoubleClick={() => bestFit()}
                  onMouseDown={header.getResizeHandler()}
                  onTouchStart={header.getResizeHandler()}
                />
              </div>
            )
          })}
        </div>
      </div>

      <div
        ref={scrollRef}
        role="grid"
        aria-label={`${view.label} records`}
        className="min-h-0 flex-1 overflow-auto bg-background"
        onScroll={(event) => {
          if (headerRef.current) {
            headerRef.current.scrollLeft = event.currentTarget.scrollLeft
          }
          if (footerRef.current) {
            footerRef.current.scrollLeft = event.currentTarget.scrollLeft
          }
        }}
      >
        {loading && records.length === 0 ? (
          <GridSkeleton
            columns={visibleColumns.length + (selection ? 1 : 0)}
            gridTemplate={gridTemplate}
            width={contentWidth}
          />
        ) : records.length === 0 ? (
          <div className="flex h-full min-h-64 flex-col items-center justify-center p-8 text-center">
            <div className="flex size-11 items-center justify-center rounded-2xl bg-muted">
              <Rows3 className="size-5 text-muted-foreground" />
            </div>
            <p className="mt-4 text-sm font-semibold">{emptyState.title}</p>
            {emptyState.detail ? (
              <p className="mt-1 max-w-sm text-xs leading-5 text-muted-foreground">
                {emptyState.detail}
              </p>
            ) : null}
          </div>
        ) : (
          <div
            className="relative"
            style={{
              height: virtualizer.getTotalSize(),
              width: contentWidth,
            }}
          >
            {virtualRows.map((virtualRow) => {
              const row = table.getRowModel().rows[virtualRow.index]
              const identity = row.original[view.identity_field]
              const selected =
                selectedIdentity !== null &&
                String(identity) === String(selectedIdentity)
              const editing =
                inlineEdit != null &&
                String(identity) === inlineEdit.identity
              const emphasis = recordEmphasis(row.original)
              return (
                <div
                  key={row.id}
                  role="row"
                  data-row-index={virtualRow.index}
                  data-emphasis={emphasis}
                  data-inline-editing={editing || undefined}
                  tabIndex={virtualRow.index === activeIndex ? 0 : -1}
                  aria-selected={selected}
                  aria-rowindex={virtualRow.index + 1}
                  className={cn(
                    // Every row carries the edge, transparent unless a rule
                    // claimed it: a border that appears would move the columns
                    // of the row it appeared on and no others.
                    "absolute top-0 left-0 grid cursor-default border-b border-l-2 border-border/55 border-l-transparent text-sm outline-none hover:bg-accent/35 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/45",
                    rowEmphasisClass(emphasis),
                    // Selection outranks a rule: the row a person is acting on
                    // has to be the one that looks acted on.
                    selected && "bg-accent/70 hover:bg-accent/75",
                    // An editing row keeps the selection edge and drops the
                    // wash: its own controls are the emphasis now.
                    editing && "border-l-primary bg-background hover:bg-background",
                  )}
                  style={{
                    gridTemplateColumns: gridTemplate,
                    height: ROW_HEIGHT,
                    transform: `translateY(${virtualRow.start}px)`,
                    width: contentWidth,
                  }}
                  onClick={() => onSelect(row.original)}
                  onDoubleClick={() => {
                    if (!editing) {
                      onOpen(row.original)
                    }
                  }}
                  onKeyDown={(event) => {
                    if (editing) {
                      // The editors own the keyboard while the row edits:
                      // arrows move the caret, Enter commits, Escape walks
                      // away. Row navigation resumes when the edit ends.
                      // A portaled picker's keys bubble through the React
                      // tree while its DOM lives outside the row, so a key
                      // aimed at an open listbox -- or one a control already
                      // consumed -- is not a row command: acting on it saved
                      // the pre-pick draft and discarded the pick.
                      //
                      // The boolean editor is the stated exception: Radix's
                      // checkbox preventDefaults Enter as an anti-submit
                      // guard, not as consumption -- ARIA gives a checkbox
                      // no Enter meaning at all -- so its Enter stays the
                      // row's commit, exactly as the native input's did.
                      const target = event.target as HTMLElement
                      const booleanEditor =
                        target.getAttribute("role") === "checkbox" &&
                        target.hasAttribute("data-tide-editor")
                      if (
                        (event.defaultPrevented && !booleanEditor) ||
                        !event.currentTarget.contains(target)
                      ) {
                        return
                      }
                      if (event.key === "Enter") {
                        event.preventDefault()
                        onInlineSave?.()
                      } else if (event.key === "Escape") {
                        event.preventDefault()
                        onInlineCancel?.()
                      }
                      return
                    }
                    if (event.key === "Enter") {
                      event.preventDefault()
                      onOpen(row.original)
                    } else if (event.key === "ArrowDown") {
                      event.preventDefault()
                      moveActiveRow(virtualRow.index + 1)
                    } else if (event.key === "ArrowUp") {
                      event.preventDefault()
                      moveActiveRow(virtualRow.index - 1)
                    } else if (event.key === "Home") {
                      event.preventDefault()
                      moveActiveRow(0)
                    } else if (event.key === "End") {
                      // The last row loaded, not the last row there is: an
                      // incremental browse only knows what it has fetched, and
                      // arriving here asks for the next page the same way
                      // scrolling to the bottom does.
                      event.preventDefault()
                      moveActiveRow(rows.length - 1)
                    } else if (
                      event.key === " " &&
                      selection &&
                      // Only the row itself: a focused checkbox or link
                      // already gives Space its own meaning, and acting
                      // here too would toggle twice.
                      event.target === event.currentTarget
                    ) {
                      event.preventDefault()
                      selection.onToggle(String(identity))
                    }
                  }}
                >
                  {selection ? (
                    <div
                      role="cell"
                      className="flex items-center justify-center border-r border-border/45"
                    >
                      <Checkbox
                        aria-label={`Select row ${String(identity)}`}
                        checked={selection.selected.has(String(identity))}
                        onCheckedChange={() =>
                          selection.onToggle(String(identity))
                        }
                      />
                    </div>
                  ) : null}
                  {row.getVisibleCells().map((cell) => {
                    const column = view.columns.find(
                      (item) => item.name === cell.column.id,
                    )!
                    const editableCell =
                      editing && inlineEdit.editable.has(column.name)
                    return (
                      <div
                        key={cell.id}
                        role="cell"
                        className={cn(
                          "flex min-w-0 items-center border-r border-border/45 px-3 last:border-r-0",
                          column.alignment === "right"
                            ? "justify-end text-right tabular-nums"
                            : column.alignment === "center"
                              ? "justify-center text-center"
                              : "justify-start text-left",
                          editableCell && "px-1.5",
                        )}
                      >
                        {editableCell ? (
                          <GridCellEditor
                            column={column}
                            field={inlineEdit.fields[column.name]}
                            value={inlineEdit.draft[column.name]}
                            error={inlineEdit.errors[column.name]}
                            disabled={inlineEdit.saving}
                            onChange={(value) =>
                              onInlineChange?.(column.name, value)
                            }
                          />
                        ) : (
                          <TideDisplayValue
                            api={api}
                            column={column}
                            record={row.original}
                            views={views}
                            // The grid's roving tab stop owns the keyboard;
                            // the doors stay for the pointer and for Enter
                            // on the opened record.
                            linkTabIndex={-1}
                          />
                        )}
                      </div>
                    )
                  })}
                </div>
              )
            })}
          </div>
        )}
      </div>

      {summaries && summaries.length > 0 ? (
        // A band, not a grid row: it lives outside `role="grid"` so the
        // roving tab stop and the row count stay about records. It shares
        // the header's grid template and scroll offset, so every answer
        // sits under the column it describes.
        <div
          ref={footerRef}
          className="shrink-0 overflow-hidden border-t bg-muted/55"
        >
          <div
            data-testid="grid-summary-row"
            className="grid h-8 border-l-2 border-l-transparent select-none"
            style={{
              gridTemplateColumns: gridTemplate,
              width: contentWidth,
            }}
          >
            {selection ? (
              <div className="border-r border-border/45" />
            ) : null}
            {visibleColumns.map((gridColumn) => {
              const column = view.columns.find(
                (item) => item.name === gridColumn.id,
              )!
              // First match decides: a view's declaration carries at most
              // one summary per column.
              const summary = summaries.find(
                (item) => item.field === gridColumn.id,
              )
              return (
                <div
                  key={gridColumn.id}
                  data-testid={
                    summary ? `grid-summary-${column.name}` : undefined
                  }
                  className={cn(
                    "flex min-w-0 items-center gap-1.5 border-r border-border/45 px-3 text-xs last:border-r-0",
                    column.alignment === "right"
                      ? "justify-end"
                      : column.alignment === "center"
                        ? "justify-center"
                        : "justify-start",
                  )}
                >
                  {summary ? (
                    <>
                      <span className="text-[10px] font-medium tracking-wide text-muted-foreground uppercase">
                        {summaryWord(summary.function)}
                      </span>
                      <span className="truncate font-semibold tabular-nums">
                        {summaryText(column, summary)}
                      </span>
                    </>
                  ) : null}
                </div>
              )
            })}
          </div>
        </div>
      ) : null}
    </section>
  )
}

function GridSkeleton({
  columns,
  gridTemplate,
  width,
}: {
  columns: number
  gridTemplate: string
  width: number
}) {
  return (
    <div className="py-0.5" style={{ width }}>
      {Array.from({ length: 10 }, (_, row) => (
        <div
          key={row}
          className="grid border-b border-border/45"
          style={{
            gridTemplateColumns: gridTemplate,
            height: ROW_HEIGHT,
          }}
        >
          {Array.from({ length: columns }, (_, column) => (
            <div
              key={column}
              className="flex items-center border-r border-border/40 px-3 last:border-r-0"
            >
              <Skeleton
                className={cn(
                  "h-3.5",
                  column % 3 === 0
                    ? "w-3/5"
                    : column % 2 === 0
                      ? "w-4/5"
                      : "w-2/3",
                )}
              />
            </div>
          ))}
        </div>
      ))}
    </div>
  )
}

function defaultColumnSizes(
  columns: readonly TidePresentationColumn[],
): ColumnSizingState {
  return Object.fromEntries(
    columns.map((column) => [
      column.name,
      defaultColumnWidth(column),
    ]),
  )
}

function defaultColumnWidth(column: TidePresentationColumn): number {
  if (column.reference) {
    return 240
  }
  if (column.field_type === "date" || column.field_type === "datetime") {
    return 140
  }
  if (column.field_type === "decimal" || column.field_type === "integer") {
    return 140
  }
  if (column.field_type === "choice" || column.field_type === "boolean") {
    return 125
  }
  return 185
}

function minimumColumnWidth(column: TidePresentationColumn): number {
  if (column.reference) {
    return 180
  }
  if (column.field_type === "date" || column.field_type === "datetime") {
    return 118
  }
  if (column.field_type === "decimal" || column.field_type === "integer") {
    return 96
  }
  return Math.max(88, column.label.length * 8 + 36)
}
