import { useInfiniteQuery } from "@tanstack/react-query"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"

import { sectionCaptionClass } from "@/components/form-field"
import { TideDataGrid } from "@/components/tide-data-grid"
import type { TideApi } from "@/lib/api"
import type {
  TideBrowsePresentation,
  TideFilterInput,
  TidePresentationFormCollection,
  TidePresentationManifest,
  TideRecord,
  TideRelatedSource,
  TideSortInput,
} from "@/lib/contracts"
import { type ColumnFilterState, gridStateFilters } from "@/lib/grid-query"
import { entityRecordHref, followReferenceLink } from "@/lib/reference-link"

/**
 * An associated collection on a record's form: another entity's rows that
 * name this record, listed -- not owned.
 *
 * The rows are never read off the record and never part of its draft. They
 * come from the target's own query with the related edge, so the server
 * applies the owner's read rules and the target's row policies exactly as
 * a direct read would, and sorting, the column funnels and paging are the
 * list's own business on the server -- a customer with ten thousand
 * invoices is a page, not a payload.
 *
 * A row is a record of its own and opens as one, by the modality rule:
 * while the form is being edited the invoice opens in a new tab, so the
 * draft can never be lost to a side trip; while it is only being read it
 * opens in place, and Close walks back.
 */
export function RelatedCollection({
  api,
  application,
  principal,
  ownerView,
  ownerEntity,
  identity,
  section,
  views,
  editing,
  heading,
}: {
  api: TideApi
  application: string
  principal: string
  /** The form the list sits in; names the list's remembered layout. */
  ownerView: string
  ownerEntity: string
  identity: unknown
  section: TidePresentationFormCollection
  views?: TidePresentationManifest["views"]
  /** Whether the record around the list has a draft that must survive. */
  editing: boolean
  /** False when a tab already names the list. */
  heading: boolean
}) {
  const edge = useMemo<TideRelatedSource>(
    () => ({
      entity: ownerEntity,
      field: section.name,
      identity:
        typeof identity === "number" ? identity : String(identity),
    }),
    [identity, ownerEntity, section.name],
  )
  // What the grid draws: the section is already a list's description, so
  // this only renames it into the shape the grid reads. Nothing here is
  // offered that the section did not -- no search box, no named filters,
  // no footer, no editing.
  const list = useMemo<TideBrowsePresentation>(
    () => ({
      // The arrangement a person makes of this list is remembered apart
      // from the target's own browse: its columns are not the same.
      view: `${ownerView}#${section.name}`,
      entity: section.entity,
      label: section.label,
      resource_path: section.resource_path ?? "",
      query_path: section.query_path ?? "",
      identity_field: section.identity_field ?? "",
      columns: section.columns,
      search_field: null,
      search_label: null,
      named_filters: [],
      sortable_fields: section.sortable_fields ?? [],
      filterable_fields: section.filterable_fields ?? [],
      page_size: section.page_size ?? 50,
      operations: ["list"],
      detail_view: null,
    }),
    [ownerView, section],
  )
  const [sort, setSort] = useState<TideSortInput[]>([])
  const [columnFilters, setColumnFilters] = useState<
    Record<string, ColumnFilterState>
  >({})
  const [selectedIdentity, setSelectedIdentity] = useState<unknown | null>(
    null,
  )
  const scrollReset = useRef<(() => void) | null>(null)

  // One composition with the browse: what a column filter means is said
  // once, in grid-query.
  const composeFilters = useCallback(
    (except?: string): TideFilterInput[] =>
      gridStateFilters(list, {
        filterName: "all",
        columnFilters: except
          ? Object.fromEntries(
              Object.entries(columnFilters).filter(
                ([name]) => name !== except,
              ),
            )
          : columnFilters,
      }),
    [columnFilters, list],
  )
  const filters = useMemo(() => composeFilters(), [composeFilters])
  const pageSize = list.page_size

  const query = useInfiniteQuery({
    queryKey: [
      "related",
      edge.entity,
      edge.field,
      String(edge.identity),
      filters,
      sort,
      pageSize,
    ],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.query(
        list,
        {
          filters,
          sort,
          limit: pageSize,
          cursor: pageParam,
          related: edge,
        },
        signal,
      ),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    staleTime: 15_000,
    // A row opened in a new tab is edited there. Coming back to this tab
    // re-asks, so the list does not go on showing the invoice as it was.
    refetchOnWindowFocus: "always",
  })
  const records = useMemo(
    () => query.data?.pages.flatMap((page) => page.records) ?? [],
    [query.data],
  )

  useEffect(() => {
    scrollReset.current?.()
    setSelectedIdentity(null)
  }, [edge, filters, sort])

  const funnels = useMemo(
    () => ({
      active: columnFilters,
      conditionsExcept: (field: string) => composeFilters(field),
      namedFilter: null,
      related: edge,
      onApply: (field: string, filter: ColumnFilterState | null) =>
        setColumnFilters((current) => {
          const next = { ...current }
          if (filter === null) {
            delete next[field]
          } else {
            next[field] = filter
          }
          return next
        }),
    }),
    [columnFilters, composeFilters, edge],
  )

  function open(record: TideRecord) {
    const href = list.identity_field
      ? entityRecordHref(views, section.entity, record[list.identity_field])
      : null
    if (!href) {
      return
    }
    if (editing) {
      window.open(href, "_blank", "noopener")
    } else {
      followReferenceLink(href)
    }
  }

  const filtered = Object.keys(columnFilters).length > 0

  return (
    <section
      aria-label={heading ? undefined : section.label}
      className="min-w-0"
    >
      {heading ? (
        <h2 className={sectionCaptionClass}>{section.label}</h2>
      ) : null}
      {query.isError ? (
        <p
          role="alert"
          className="rounded-xl border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive"
        >
          {query.error instanceof Error
            ? query.error.message
            : `${section.label} could not be loaded.`}
        </p>
      ) : (
        // A bounded height: the grid scrolls and pages itself inside it,
        // and the record's own fields stay where they are above it.
        <div className="flex h-96 min-h-0 flex-col">
          <TideDataGrid
            api={api}
            application={application}
            principal={principal}
            view={list}
            views={views}
            records={records}
            columnFilters={funnels}
            loading={query.isPending}
            fetchingMore={query.isFetchingNextPage}
            hasMore={Boolean(query.hasNextPage)}
            fetchMore={() => void query.fetchNextPage()}
            sort={sort}
            onSort={setSort}
            selectedIdentity={selectedIdentity}
            onSelect={(record) =>
              setSelectedIdentity(
                list.identity_field ? record[list.identity_field] : null,
              )
            }
            onOpen={open}
            registerScrollReset={(reset) => {
              scrollReset.current = reset
            }}
            emptyState={
              filtered
                ? {
                    title: "No matching records",
                    detail: "Change or clear the column filters.",
                  }
                : { title: `No ${section.label}`, detail: null }
            }
          />
        </div>
      )}
    </section>
  )
}
