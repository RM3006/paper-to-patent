# pyright: basic
"""Data loading layer for the Streamlit UI.

Dev:  reads from the local dev.duckdb warehouse.
Prod: reads from the MotherDuck warehouse (md:<MOTHERDUCK_DATABASE>).
      Activated by setting MOTHERDUCK_TOKEN in the environment.
"""

from __future__ import annotations

import os
import pathlib

import duckdb
import polars as pl
import streamlit as st

_LOCAL_DB = pathlib.Path(__file__).parent.parent.parent / "models" / "dev.duckdb"


def _md_mode() -> bool:
    return bool(os.environ.get("MOTHERDUCK_TOKEN"))


def _make_md_conn() -> duckdb.DuckDBPyConnection:
    """MotherDuck connection; the marts live in the main_marts schema.

    MOTHERDUCK_TOKEN is read automatically by DuckDB's motherduck extension on
    connect. Use a read-only (read-scaling) token here — never the read-write
    build token that the pipeline uses.
    """
    db = os.environ.get("MOTHERDUCK_DATABASE", "paper_to_patent")
    return duckdb.connect(f"md:{db}")


def _query(sql: str, params: list[object] | None = None) -> pl.DataFrame:
    if _md_mode():
        conn = _make_md_conn()
        try:
            return conn.execute(sql, params or []).pl()
        finally:
            conn.close()
    if not _LOCAL_DB.exists():
        raise FileNotFoundError(
            f"Local DuckDB warehouse not found at {_LOCAL_DB}.\n"
            "Run 'dbt build' from models/ to build it, "
            "or set MOTHERDUCK_TOKEN for production deployment."
        )
    with duckdb.connect(str(_LOCAL_DB), read_only=True) as conn:
        return conn.execute(sql, params or []).pl()


def _in_clause(col: str, values: tuple[str, ...]) -> str:
    """`col IN (?, ...)`, one placeholder per value. Callers must bind `values` as parameters.

    Filter values come back from the browser, so they must never be written into SQL text.
    """
    return f"{col} IN ({', '.join('?' for _ in values)})"


def _scope_clause(
    family_col: str,
    cluster_col: str,
    family_ids: tuple[str, ...] | None,
    cluster_ids: tuple[str, ...] | None,
) -> tuple[str, list[object]]:
    """A ' AND ...' SQL fragment restricting family_col/cluster_col to the given ID sets,
    plus the values to bind to its placeholders, in order.

    Both are optional; an empty/None set means "no restriction" on that dimension.
    Shared by the Organisation Profile page's family + cluster filters, which apply
    to nearly every query on that page. family_col need not be a bare column
    reference -- callers filtering fact tables (which have no family_id_key
    sentinel column) pass a COALESCE(fpf.family_id, 'unattributed') expression so
    'unattributed' is a selectable filter value there too, matching mart_competitive's
    own family_id_key.
    """
    clauses = []
    params: list[object] = []
    if family_ids:
        clauses.append(_in_clause(family_col, family_ids))
        params.extend(family_ids)
    if cluster_ids:
        clauses.append(_in_clause(cluster_col, cluster_ids))
        params.extend(cluster_ids)
    return (" AND " + " AND ".join(clauses)) if clauses else "", params


def compute_grant_lag_cutoff_year(max_year: int, avg_grant_lag_years: float | None) -> int:
    """Last filing year the velocity chart treats as complete before its
    "still pending" shading kicks in (years after this are shaded/dotted).

    avg_grant_lag_years comes from mart_family.avg_grant_lag_years -- the one
    narrow, explicitly authorised exception to "grant date is never used for
    a time metric" (CLAUDE.md rule 2). Filing years within that many years of
    max_year haven't had enough time to clear USPTO examination yet, so a
    granted-patents-only dataset under-counts them. Falls back to 2 years
    (roughly the corpus-wide average grant lag) on the defensive path where a
    family has no grant-lag sample.
    """
    lag = avg_grant_lag_years if avg_grant_lag_years is not None else 2.0
    return max_year - max(1, round(lag))


@st.cache_data(ttl=3600)
def load_family_scorecard() -> pl.DataFrame:
    """One row per document-level technology family from mart_family (5-way),
    ordered by family_sort_order."""
    return _query("""
        SELECT
            family_id,
            family_name,
            family_sort_order,
            n_papers,
            n_patents,
            patent_share,
            n_research_orgs_sum,
            n_assignees_sum,
            median_lag_years_weighted,
            total_npl_links
        FROM main_marts.mart_family
        ORDER BY family_sort_order
    """)


@st.cache_data(ttl=3600)
def load_family_top_orgs() -> pl.DataFrame:
    """Top 3 patenters and top 3 researchers per family (one row per org, ranked).

    Columns: family_id, side ('paper'|'patent'), canonical_name, doc_count, rnk.
    Aggregated directly from mart_competitive's own family_id (each document's
    own direct 5-way family — see that mart's docstring, not the cluster label);
    excludes 'Unresolved' orgs, documents with no resolvable family_id, and the
    c_noise cluster (consistent with every other headline/leaderboard surface).
    """
    return _query("""
        WITH ranked AS (
            SELECT
                mc.family_id,
                mc.side,
                mc.canonical_name,
                SUM(mc.doc_count) AS doc_count,
                ROW_NUMBER() OVER (
                    PARTITION BY mc.family_id, mc.side
                    ORDER BY SUM(mc.doc_count) DESC
                ) AS rnk
            FROM main_marts.mart_competitive mc
            WHERE mc.canonical_name != 'Unresolved'
              AND mc.family_id IS NOT NULL
              AND mc.cluster_id != 'c_noise'
              AND mc.side IN ('paper', 'patent')
            GROUP BY mc.family_id, mc.side, mc.canonical_name
        )
        SELECT family_id, side, canonical_name, doc_count, rnk
        FROM ranked
        WHERE rnk <= 3
        ORDER BY family_id, side, rnk
    """)


@st.cache_data(ttl=3600)
def load_unattributed_counts() -> dict[str, int]:
    """Patents/papers with no resolvable document-level family_id.

    Patents: primary CPC is off the six scope subclasses (the patent entered
    scope via a secondary code). Papers: the T10502 neuromorphic/in-memory
    keyword tiebreak matched neither pattern. Disclosed on the Overview footer
    rather than silently redistributed into one of the 5 families (rule: no
    invented data — NULL stays NULL and disclosed).
    """
    df = _query("""
        SELECT
            (SELECT COUNT(DISTINCT patent_id) FROM main_marts.fact_patent_filing
             WHERE family_id IS NULL)  AS unattributed_patents,
            (SELECT COUNT(DISTINCT work_id) FROM main_marts.fact_publication
             WHERE family_id IS NULL)  AS unattributed_papers
    """)
    row = df.row(0, named=True)
    return {
        "unattributed_patents": int(row["unattributed_patents"] or 0),
        "unattributed_papers": int(row["unattributed_papers"] or 0),
    }


@st.cache_data(ttl=3600)
def load_unclustered_counts() -> dict[str, int]:
    """Patents/papers whose cluster_id is HDBSCAN's noise bucket (c_noise) --
    no distinct technology cluster formed around them. Excluded from the
    Technology Landscape map and every other cluster-level surface rather
    than force-fit into a cluster; disclosed on the Map page footer with a
    live count instead of silently dropped.
    """
    df = _query("""
        SELECT
            (SELECT COUNT(DISTINCT patent_id) FROM main_marts.fact_patent_filing
             WHERE cluster_id = 'c_noise') AS unclustered_patents,
            (SELECT COUNT(DISTINCT work_id) FROM main_marts.fact_publication
             WHERE cluster_id = 'c_noise') AS unclustered_papers
    """)
    row = df.row(0, named=True)
    return {
        "unclustered_patents": int(row["unclustered_patents"] or 0),
        "unclustered_papers": int(row["unclustered_papers"] or 0),
    }


@st.cache_data(ttl=3600)
def load_cluster_bubble() -> pl.DataFrame:
    """All non-noise clusters with paper/patent counts and citation lag, for the bubble chart."""
    return _query("""
        SELECT
            mg.cluster_id,
            dtc.tagline,
            COALESCE(scf.family_id,   'noise') AS family_id,
            COALESCE(scf.family_name, 'Frontier / Unclustered') AS family_name,
            mg.n_papers,
            mg.n_patents,
            mg.npl_median_lag_years,
            mg.npl_reportable,
            mg.npl_n_links,
            mg.cohort_lag_years
        FROM main_marts.mart_gap mg
        JOIN  main_marts.dim_technology_cluster dtc ON dtc.cluster_id = mg.cluster_id
        LEFT JOIN main_marts.seed_cluster_family scf ON scf.cluster_id = mg.cluster_id
        WHERE mg.cluster_id != 'c_noise'
        ORDER BY mg.n_papers DESC
    """)


@st.cache_data(ttl=3600)
def load_family_clusters(family_id: str) -> pl.DataFrame:
    """Clusters touched by >=1 document of this (5-way, document-level) family,
    with every metric column scoped to THIS family's own documents in each
    cluster -- not the cluster's overall totals. A cluster can (and often does)
    contain documents from more than one family; membership here is existence-
    based (>=1 doc of this family_id in the cluster, not the cluster's own
    seed_cluster_family majority label -- see that model's docstring for why
    cluster labels stay 3-way while documents are 5-way), so the same cluster
    can appear under more than one family pill, each time showing only that
    family's slice.

    This mirrors load_family_metrics's family+cluster intersection exactly
    (same reportability floors: HHI needs >=10 resolved patents, NPL lag needs
    >=20 links), so selecting a cluster row here and reading the page's top
    metric cards for that same cluster shows the same numbers -- there is no
    mart at this (family, cluster) grain, so this is computed live, same
    reasoning as load_family_metrics/load_family_velocity below.

    spillover_family_ids: every OTHER (5-way) family with >=1 document in this
    cluster, ordered by that family's document count in the cluster (desc),
    ties broken by family_id. Backs the cluster table's "Other Families" column
    -- e.g. a cluster shown under the EUV pill that is mostly Neuromorphic
    patents lists 'neuromorphic' (and any other family present) here, so the
    reader can see where the rest of the cluster's documents actually live.
    """
    return _query(
        """
        WITH scoped_patents AS (
            SELECT patent_id, cluster_id, org_id, assignee_sequence
            FROM main_marts.fact_patent_filing
            WHERE family_id = ? AND cluster_id IS NOT NULL AND cluster_id != 'c_noise'
        ),
        scoped_papers AS (
            SELECT work_id, cluster_id, org_id
            FROM main_marts.fact_publication
            WHERE family_id = ? AND cluster_id IS NOT NULL AND cluster_id != 'c_noise'
        ),
        family_clusters AS (
            SELECT DISTINCT cluster_id FROM scoped_patents
            UNION
            SELECT DISTINCT cluster_id FROM scoped_papers
        ),
        -- Every family's document count per cluster (all 5, not just the scoped
        -- one), restricted to clusters already in family_clusters -- backs the
        -- "Other Families" spillover column below.
        all_family_docs AS (
            SELECT t.cluster_id, t.family_id, COUNT(DISTINCT t.doc_id) AS n_docs
            FROM (
                SELECT cluster_id, family_id, patent_id AS doc_id
                FROM main_marts.fact_patent_filing
                WHERE family_id IS NOT NULL AND cluster_id IS NOT NULL
                UNION ALL
                SELECT cluster_id, family_id, work_id AS doc_id
                FROM main_marts.fact_publication
                WHERE family_id IS NOT NULL AND cluster_id IS NOT NULL
            ) t
            INNER JOIN family_clusters fc2 ON fc2.cluster_id = t.cluster_id
            GROUP BY t.cluster_id, t.family_id
        ),
        spillover AS (
            SELECT cluster_id, LIST(family_id ORDER BY n_docs DESC, family_id ASC) AS family_ids
            FROM all_family_docs
            WHERE family_id != ?
            GROUP BY cluster_id
        ),
        -- Primary assignee per patent (assignee_sequence = 0 preferred; fall back
        -- to lowest non-null; unresolved-org patents get their own NULL bucket) --
        -- same methodology as mart_gap's hhi_calc, scoped to this family.
        primary_assignee AS (
            SELECT DISTINCT ON (patent_id)
                patent_id, cluster_id, org_id AS primary_org_id
            FROM scoped_patents
            ORDER BY
                patent_id,
                CASE
                    WHEN assignee_sequence = 0 THEN 0
                    WHEN assignee_sequence IS NULL THEN 2
                    ELSE 1
                END,
                assignee_sequence
        ),
        org_counts AS (
            SELECT cluster_id, primary_org_id, COUNT(*) AS org_patents
            FROM primary_assignee
            GROUP BY 1, 2
        ),
        cluster_patent_totals AS (
            SELECT
                cluster_id,
                SUM(org_patents)                                          AS n_patents,
                SUM(org_patents) FILTER (WHERE primary_org_id IS NOT NULL) AS resolved_patents
            FROM org_counts
            GROUP BY 1
        ),
        hhi_calc AS (
            SELECT
                oc.cluster_id,
                ROUND(SUM(
                    (oc.org_patents * 1.0 / ct.resolved_patents)
                    * (oc.org_patents * 1.0 / ct.resolved_patents)
                ), 4)                                       AS hhi_raw,
                COUNT(DISTINCT oc.primary_org_id)            AS n_assignees
            FROM org_counts oc
            INNER JOIN cluster_patent_totals ct ON ct.cluster_id = oc.cluster_id
            WHERE oc.primary_org_id IS NOT NULL
            GROUP BY 1
        ),
        paper_counts AS (
            SELECT
                cluster_id,
                COUNT(DISTINCT work_id)  AS n_papers,
                COUNT(DISTINCT org_id)   AS n_research_orgs
            FROM scoped_papers
            GROUP BY 1
        ),
        npl_lag AS (
            SELECT
                sp.cluster_id,
                COUNT(*)                                 AS npl_n_links,
                ROUND(MEDIAN(nl.citation_lag_years), 2)  AS npl_median_lag_years
            FROM main_marts.fact_npl_link nl
            INNER JOIN scoped_patents sp ON sp.patent_id = nl.patent_id
            GROUP BY 1
        )
        SELECT
            fc.cluster_id,
            dtc.tagline,
            dtc.top_terms,
            COALESCE(pc.n_papers, 0)                                    AS n_papers,
            COALESCE(cpt.n_patents, 0)                                  AS n_patents,
            CASE WHEN COALESCE(cpt.resolved_patents, 0) >= 10 THEN h.hhi_raw END
                                                                         AS hhi,
            COALESCE(cpt.resolved_patents, 0) >= 10                     AS hhi_reportable,
            COALESCE(pc.n_research_orgs, 0)                             AS n_research_orgs,
            COALESCE(h.n_assignees, 0)                                  AS n_assignees,
            CASE WHEN COALESCE(nl.npl_n_links, 0) >= 20 THEN nl.npl_median_lag_years END
                                                                         AS npl_median_lag_years,
            COALESCE(nl.npl_n_links, 0)                                 AS npl_n_links,
            COALESCE(nl.npl_n_links, 0) >= 20                           AS npl_reportable,
            sp.family_ids                                               AS spillover_family_ids
        FROM family_clusters fc
        JOIN main_marts.dim_technology_cluster dtc ON dtc.cluster_id = fc.cluster_id
        LEFT JOIN cluster_patent_totals cpt ON cpt.cluster_id = fc.cluster_id
        LEFT JOIN hhi_calc h               ON h.cluster_id   = fc.cluster_id
        LEFT JOIN paper_counts pc          ON pc.cluster_id  = fc.cluster_id
        LEFT JOIN npl_lag nl               ON nl.cluster_id  = fc.cluster_id
        LEFT JOIN spillover sp             ON sp.cluster_id  = fc.cluster_id
        ORDER BY COALESCE(pc.n_papers, 0) + COALESCE(cpt.n_patents, 0) DESC
        """,
        [family_id, family_id, family_id],
    )


@st.cache_data(ttl=3600)
def load_family_metrics(
    family_id: str, cluster_ids: tuple[str, ...] | None = None
) -> pl.DataFrame:
    """Scorecard metrics for one document-level (5-way) family, optionally narrowed
    to a cluster subset -- the Family Deepdive page's live-filtered equivalent of
    mart_family, which has no cluster dimension and so can't answer a cluster-
    filtered query. Always returns exactly one row (a live aggregate, never a
    missing-row case); same true-median-lag / exact-org-count logic as mart_family.

    patent_share = this scope's n_patents / total n_patents across all 5 families
    (the denominator is always the unscoped, all-family total -- not narrowed by
    the family/cluster filter -- matching mart_family's own definition exactly).
    It is a slice of the US patent pool, not a research-to-patent capture rate.

    avg_grant_lag_years is pulled straight from mart_family (family-level only,
    never narrowed by cluster_ids) -- USPTO examination time is a property of
    the family's technology area, not a given cluster subset, and per-cluster
    samples can be too small for a stable average. See CLAUDE.md rule 2's
    grant-lag exception and mart_family.sql for what this is (and isn't) used for.
    """
    cluster_params = cluster_ids or ()
    cluster_filter = f"AND {_in_clause('cluster_id', cluster_params)}" if cluster_params else ""
    return _query(
        f"""
        WITH patents AS (
            SELECT DISTINCT patent_id, org_id FROM main_marts.fact_patent_filing
            WHERE family_id = ? {cluster_filter}
        ),
        papers AS (
            SELECT DISTINCT work_id, org_id FROM main_marts.fact_publication
            WHERE family_id = ? {cluster_filter}
        ),
        patent_agg AS (
            SELECT COUNT(DISTINCT patent_id) AS n_patents,
                   COUNT(DISTINCT org_id)    AS n_assignees
            FROM patents
        ),
        paper_agg AS (
            SELECT COUNT(DISTINCT work_id) AS n_papers,
                   COUNT(DISTINCT org_id)  AS n_research_orgs
            FROM papers
        ),
        -- Denominator for patent_share: total US patents across all 5 families,
        -- unscoped by the family_id/cluster filter above.
        total_patents AS (
            SELECT COUNT(DISTINCT patent_id) AS n
            FROM main_marts.fact_patent_filing
            WHERE family_id IS NOT NULL
        ),
        npl_lag AS (
            SELECT
                COUNT(*)                                AS npl_n_links,
                ROUND(MEDIAN(nl.citation_lag_years), 2) AS npl_median_lag_years
            FROM main_marts.fact_npl_link nl
            INNER JOIN (SELECT DISTINCT patent_id FROM patents) p ON p.patent_id = nl.patent_id
        ),
        grant_lag AS (
            SELECT avg_grant_lag_years
            FROM main_marts.mart_family
            WHERE family_id = ?
        )
        SELECT
            paper_agg.n_papers,
            patent_agg.n_patents,
            ROUND(
                CAST(patent_agg.n_patents AS DOUBLE)
                / NULLIF(total_patents.n, 0),
                3
            )                                     AS patent_share,
            paper_agg.n_research_orgs             AS n_research_orgs_sum,
            patent_agg.n_assignees                AS n_assignees_sum,
            CASE WHEN COALESCE(npl_lag.npl_n_links, 0) >= 20
                THEN npl_lag.npl_median_lag_years
            END                                   AS median_lag_years_weighted,
            COALESCE(npl_lag.npl_n_links, 0)      AS total_npl_links,
            grant_lag.avg_grant_lag_years         AS avg_grant_lag_years
        FROM patent_agg
        CROSS JOIN paper_agg
        CROSS JOIN npl_lag
        CROSS JOIN total_patents
        CROSS JOIN grant_lag
        """,
        [family_id, *cluster_params, family_id, *cluster_params, family_id],
    )


@st.cache_data(ttl=3600)
def load_cluster_card(cluster_id: str) -> pl.DataFrame:
    """Mini-card data for a single cluster: tagline, summary, terms, gap metrics, family, totals."""
    return _query(
        """
        WITH totals AS (
            SELECT SUM(n_patents) AS total_patents, SUM(n_papers) AS total_papers
            FROM main_marts.mart_gap
            WHERE cluster_id != 'c_noise'
        ),
        family_totals AS (
            SELECT scf.family_id, SUM(mg.n_patents) AS family_patents
            FROM main_marts.mart_gap mg
            JOIN main_marts.seed_cluster_family scf ON scf.cluster_id = mg.cluster_id
            WHERE mg.cluster_id != 'c_noise'
            GROUP BY scf.family_id
        )
        SELECT
            dtc.cluster_id,
            dtc.tagline,
            dtc.summary_friendly,
            dtc.top_terms,
            mg.n_papers,
            mg.n_patents,
            mg.npl_median_lag_years,
            mg.npl_reportable,
            mg.npl_n_links,
            mg.cohort_lag_years,
            scf.family_id,
            scf.family_name,
            t.total_patents,
            t.total_papers,
            ft.family_patents
        FROM main_marts.dim_technology_cluster dtc
        LEFT JOIN main_marts.mart_gap            mg  ON mg.cluster_id  = dtc.cluster_id
        LEFT JOIN main_marts.seed_cluster_family scf ON scf.cluster_id = dtc.cluster_id
        CROSS JOIN totals t
        LEFT JOIN family_totals ft ON ft.family_id = scf.family_id
        WHERE dtc.cluster_id = ?
        """,
        [cluster_id],
    )


@st.cache_data(ttl=3600)
def load_family_velocity(
    family_id: str, cluster_ids: tuple[str, ...] | None = None
) -> pl.DataFrame:
    """Annual paper and patent counts for a document-level (5-way) family.

    One row per year, live-aggregated from fact_publication/fact_patent_filing by
    each document's own family_id -- mart_velocity has no family dimension (it's
    pure cluster x year), so it can't answer this directly. Patents are counted by
    FILING year and undercount the most recent years because PatentsView holds
    granted patents only and recent filings are still in the grant pipeline — the
    UI fades those trailing years. cluster_ids, if given, restricts the rollup to
    that subset of clusters (the Family Deepdive page's cluster filter).
    """
    cluster_params = cluster_ids or ()
    cluster_filter = f"AND {_in_clause('cluster_id', cluster_params)}" if cluster_params else ""
    return _query(
        f"""
        WITH paper_series AS (
            SELECT publication_year AS year, COUNT(DISTINCT work_id) AS paper_count
            FROM main_marts.fact_publication
            WHERE family_id = ? {cluster_filter}
            GROUP BY 1
        ),
        patent_series AS (
            SELECT EXTRACT(YEAR FROM filing_date)::INT AS year,
                   COUNT(DISTINCT patent_id) AS patent_count
            FROM main_marts.fact_patent_filing
            WHERE family_id = ? {cluster_filter}
            GROUP BY 1
        ),
        all_years AS (
            SELECT year FROM paper_series
            UNION
            SELECT year FROM patent_series
        )
        SELECT
            ay.year,
            COALESCE(ps.paper_count, 0)  AS paper_count,
            COALESCE(pts.patent_count, 0) AS patent_count
        FROM all_years ay
        LEFT JOIN paper_series  ps  ON ps.year  = ay.year
        LEFT JOIN patent_series pts ON pts.year = ay.year
        ORDER BY ay.year
        """,
        [family_id, *cluster_params, family_id, *cluster_params],
    )


@st.cache_data(ttl=3600)
def load_family_org_leaderboard(
    family_id: str, side: str, top_n: int = 50, cluster_ids: tuple[str, ...] | None = None
) -> pl.DataFrame:
    """Top orgs for a document-level family by side ('paper'|'patent'), with
    total distinct org count.

    Returns top_n rows ordered by doc_count DESC.
    Each row carries total_orgs = count of all distinct orgs for this family+side.
    cluster_ids, if given, restricts the aggregation to that subset of clusters
    (the Family Deepdive page's cluster filter).
    Source: mart_competitive's own family_id (5-way, from fact_patent_filing/
    fact_publication -- see that mart's docstring, not the cluster label);
    excludes 'Unresolved' orgs and the c_noise cluster.
    """
    cluster_params = cluster_ids or ()
    cluster_filter = f"AND {_in_clause('mc.cluster_id', cluster_params)}" if cluster_params else ""
    return _query(
        f"""
        WITH agg AS (
            SELECT mc.org_id, mc.canonical_name, SUM(mc.doc_count) AS doc_count
            FROM main_marts.mart_competitive mc
            WHERE mc.family_id = ? AND mc.side = ? AND mc.canonical_name != 'Unresolved'
              AND mc.cluster_id != 'c_noise' {cluster_filter}
            GROUP BY mc.org_id, mc.canonical_name
        ),
        total AS (SELECT COUNT(*) AS total_orgs FROM agg)
        SELECT agg.org_id, agg.canonical_name, agg.doc_count, total.total_orgs
        FROM agg CROSS JOIN total
        ORDER BY agg.doc_count DESC
        LIMIT {top_n}
        """,
        [family_id, side, *cluster_params],
    )


@st.cache_data(ttl=3600)
def load_top_orgs(cluster_ids: tuple[str, ...], side: str, top_n: int = 10) -> pl.DataFrame:
    """Top orgs by doc_count for the given cluster set and side ('paper'|'patent')."""
    return _query(
        f"""
        SELECT
            org_id,
            canonical_name,
            SUM(doc_count) AS doc_count
        FROM main_marts.mart_competitive
        WHERE {_in_clause("cluster_id", cluster_ids)}
          AND side = ?
          AND canonical_name != 'Unresolved'
        GROUP BY org_id, canonical_name
        ORDER BY doc_count DESC
        LIMIT {top_n}
        """,
        [*cluster_ids, side],
    )


# ── Org profile (Surface 3) ──────────────────────────────────────────────────────


@st.cache_data(ttl=3600)
def _load_seed_orgs_for_searchbox() -> list[tuple[str, str]]:
    """All active resolved orgs as (name, id) tuples for the searchbox's empty-query default."""
    df = _query("""
        SELECT org_id, canonical_name
        FROM main_marts.dim_organization
        WHERE primary_match_method != 'native_id'
          AND org_id IN (
              SELECT org_id FROM main_marts.mart_competitive
              WHERE cluster_id != 'c_noise'
          )
        ORDER BY canonical_name ASC
        LIMIT 100
    """)
    return [(row["canonical_name"], row["org_id"]) for row in df.to_dicts()]


def search_orgs_ilike(query: str) -> list[tuple[str, str]]:
    """Server-side ILIKE search for the org-profile searchbox (called on each keystroke).

    Returns (label, value) tuples where value is org_id. Short/empty queries return all
    active resolved orgs so the dropdown is useful before the user types.
    Excludes native_id atoms (unresolved PatentsView fragments) and orgs with no activity.
    """
    if not query or len(query) < 2:
        return _load_seed_orgs_for_searchbox()
    df = _query(
        """
        SELECT org_id, canonical_name
        FROM main_marts.dim_organization
        WHERE canonical_name ILIKE ?
          AND primary_match_method != 'native_id'
          AND org_id IN (
              SELECT org_id FROM main_marts.mart_competitive
              WHERE cluster_id != 'c_noise'
          )
        ORDER BY canonical_name ASC
        LIMIT 50
        """,
        [f"%{query}%"],
    )
    return [(row["canonical_name"], row["org_id"]) for row in df.to_dicts()]


def search_papers_ilike(query: str) -> list[tuple[str, str]]:
    """ILIKE search for the trace-page paper searchbox (called on each keystroke).

    Returns (label, work_id) tuples. Empty/short queries return the top 30 most-cited
    papers so the dropdown is useful before the user types.
    Only includes papers with at least one NPL citation link.
    """
    if not query or len(query) < 2:
        df = _query("""
            SELECT dp.work_id, dp.title, dp.publication_year,
                   COUNT(DISTINCT fnl.patent_id) AS n_citing
            FROM main_marts.dim_paper dp
            JOIN main_marts.fact_npl_link fnl ON fnl.work_id = dp.work_id
            GROUP BY dp.work_id, dp.title, dp.publication_year
            ORDER BY n_citing DESC
            LIMIT 30
        """)
    else:
        df = _query(
            """
            SELECT dp.work_id, dp.title, dp.publication_year,
                   COUNT(DISTINCT fnl.patent_id) AS n_citing
            FROM main_marts.dim_paper dp
            JOIN main_marts.fact_npl_link fnl ON fnl.work_id = dp.work_id
            WHERE dp.title ILIKE ?
            GROUP BY dp.work_id, dp.title, dp.publication_year
            ORDER BY n_citing DESC
            LIMIT 50
            """,
            [f"%{query}%"],
        )
    results = []
    for row in df.to_dicts():
        title = row["title"] or ""
        yr = row["publication_year"] or "?"
        n = row["n_citing"]
        label = f"{title[:75]}{'…' if len(title) > 75 else ''} ({yr} · {n} patents)"
        results.append((label, row["work_id"]))
    return results


@st.cache_data(ttl=3600)
def load_org_profile(org_id: str) -> pl.DataFrame:
    """Single-row org card data from dim_organization."""
    return _query(
        """
        SELECT org_id, canonical_name, primary_match_method, primary_confidence
        FROM main_marts.dim_organization
        WHERE org_id = ?
        """,
        [org_id],
    )


@st.cache_data(ttl=3600)
def load_org_output_by_family(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Patent count per document-level (5-way) family for a given org (patenter perspective).

    family_ids/cluster_ids, if given, restrict this to the Organisation Profile
    page's active filter scope. family_id is mart_competitive's own family_id_key
    (never NULL; 'unattributed' for documents with no resolvable family) -- the UI
    maps it to a display name via render.FAMILY_LABELS.
    """
    scope, scope_params = _scope_clause(
        "mc.family_id_key", "mc.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT mc.family_id_key AS family_id, SUM(mc.doc_count) AS n_patents
        FROM main_marts.mart_competitive mc
        WHERE mc.org_id = ? AND mc.side = 'patent' {scope}
        GROUP BY mc.family_id_key
        ORDER BY n_patents DESC
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_dataset_totals(
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> dict[str, int]:
    """Total paper and patent counts across all in-scope technology families.

    family_ids/cluster_ids, if given, narrow this to the Organisation Profile
    page's active filter scope -- this is the denominator behind the "% of all
    patents/papers" metric cards, so it must match the same scope those cards'
    numerators are computed over. Always queries fact_patent_filing/fact_publication
    directly (not mart_family, which only sums the 5-way-resolvable families and
    excludes 'unattributed' documents) -- the numerator (load_org_output_by_family /
    load_org_paper_output_by_family) includes an org's own 'unattributed' documents
    via mart_competitive's family_id_key, so the denominator must include the
    'unattributed' population too, or the percentage is numerator-not-subset-of-
    denominator even in the unfiltered (no family/cluster filter) case. With no
    filters, _scope_clause returns no clause and this simply counts every patent/paper.
    """
    patent_scope, patent_params = _scope_clause(
        "COALESCE(fpf.family_id, 'unattributed')", "fpf.cluster_id", family_ids, cluster_ids
    )
    paper_scope, paper_params = _scope_clause(
        "COALESCE(fp.family_id, 'unattributed')", "fp.cluster_id", family_ids, cluster_ids
    )
    df = _query(
        f"""
        WITH patents AS (
            SELECT DISTINCT fpf.patent_id
            FROM main_marts.fact_patent_filing fpf
            WHERE 1=1 {patent_scope}
        ),
        papers AS (
            SELECT DISTINCT fp.work_id
            FROM main_marts.fact_publication fp
            WHERE 1=1 {paper_scope}
        )
        SELECT
            (SELECT COUNT(*) FROM papers)  AS total_papers,
            (SELECT COUNT(*) FROM patents) AS total_patents
        """,
        [*patent_params, *paper_params],
    )
    row = df.row(0, named=True)
    return {
        "total_papers":  int(row["total_papers"]  or 0),
        "total_patents": int(row["total_patents"] or 0),
    }


@st.cache_data(ttl=3600)
def load_org_active_scope(org_id: str) -> pl.DataFrame:
    """Every cluster (with its document-level family) this org has activity in.

    Used only to populate the Organisation Profile sidebar's family/cluster filter
    options -- independent of whatever filter is currently applied. family_id is
    mart_competitive's own family_id_key (never NULL; 'unattributed' included, so
    it's a selectable filter option like any other family) -- the UI maps it to a
    display name via render.FAMILY_LABELS.
    """
    return _query(
        """
        SELECT DISTINCT mc.cluster_id, mc.tagline, mc.family_id_key AS family_id
        FROM main_marts.mart_competitive mc
        WHERE mc.org_id = ? AND mc.cluster_id != 'c_noise'
        """,
        [org_id],
    )


@st.cache_data(ttl=3600)
def load_org_top_patent_clusters(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Top 5 patent clusters (excluding c_noise) for a given patenter org, with family_id.

    doc_count/share are re-aggregated across this org's family_id_key slices per
    cluster BEFORE ranking -- mart_competitive's grain now splits one (cluster, org)
    combination into up to 6 family-sliced rows, and ranking on the unsummed rows
    would let a cluster where this org's activity spans several families lose to
    one where it's concentrated in a single family slice, even with equal totals.
    family_id in the output is the CLUSTER's own 3-way display label (seed_cluster_
    family, joined after aggregation) -- a stable per-cluster accent colour, not
    the 5-way filter dimension.
    """
    scope, scope_params = _scope_clause(
        "mc.family_id_key", "mc.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        WITH agg AS (
            SELECT mc.cluster_id, mc.tagline,
                   SUM(mc.doc_count)                              AS doc_count,
                   SUM(mc.doc_count) * 1.0 / MAX(mc.cluster_total) AS share
            FROM main_marts.mart_competitive mc
            WHERE mc.org_id = ? AND mc.side = 'patent' AND mc.cluster_id != 'c_noise' {scope}
            GROUP BY mc.cluster_id, mc.tagline
        )
        SELECT agg.cluster_id, agg.tagline, agg.doc_count, agg.share, scf.family_id
        FROM agg
        LEFT JOIN main_marts.seed_cluster_family scf ON scf.cluster_id = agg.cluster_id
        ORDER BY agg.doc_count DESC
        LIMIT 5
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_org_filing_years(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Patent filing count per year for a given org (from fact_patent_filing).

    family_ids/cluster_ids, if given, filter directly on fact_patent_filing's own
    columns (family_id via COALESCE to 'unattributed' -- see _scope_clause) --
    no join needed. This is the same fact table + family_id basis the metric
    cards and family bar charts use, so this chart's total always agrees with
    them (previously this read an unfiltered total while the cards went through
    mart_competitive's cluster-noise exclusion -- the two could disagree).
    """
    scope, scope_params = _scope_clause(
        "COALESCE(fpf.family_id, 'unattributed')", "fpf.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT YEAR(fpf.filing_date) AS year, COUNT(DISTINCT fpf.patent_id) AS n_patents
        FROM main_marts.fact_patent_filing fpf
        WHERE fpf.org_id = ? {scope}
        GROUP BY year
        ORDER BY year
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_org_intake(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Research orgs whose papers are cited by this org's patents (via NPL links).

    family_ids/cluster_ids restrict which of this org's own patents are considered
    (the patent side of the NPL link), scoping the Organisation Profile filter.
    Does not exclude the org's own papers from its patents' citations -- symmetric
    with load_org_influence, which also includes self-citation; an org building
    its patents on its own prior research is a real, disclosed signal.
    """
    scope, scope_params = _scope_clause(
        "COALESCE(fpf.family_id, 'unattributed')", "fpf.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT
            fp.org_id AS paper_org_id,
            do2.canonical_name AS paper_org_name,
            COUNT(DISTINCT fnl.work_id) AS n_papers_cited
        FROM main_marts.fact_patent_filing fpf
        JOIN main_marts.fact_npl_link fnl ON fnl.patent_id = fpf.patent_id
        JOIN main_marts.fact_publication fp ON fp.work_id = fnl.work_id
        JOIN main_marts.dim_organization do2 ON do2.org_id = fp.org_id
        WHERE fpf.org_id = ? {scope}
        GROUP BY fp.org_id, do2.canonical_name
        ORDER BY n_papers_cited DESC
        LIMIT 10
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_org_influence(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Patenters whose filed patents cite this org's research papers (via NPL links).

    family_ids/cluster_ids restrict which of this org's own papers are considered
    (the paper side of the NPL link), scoping the Organisation Profile filter.
    Does not exclude the org citing its own papers -- symmetric with load_org_intake,
    which never excluded self-citation either; an org building on its own prior
    research is a real, disclosed signal, not a data artifact to hide.
    """
    scope, scope_params = _scope_clause(
        "COALESCE(fp.family_id, 'unattributed')", "fp.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT
            fpf.org_id AS patenter_org_id,
            do2.canonical_name AS patenter_name,
            COUNT(DISTINCT fnl.patent_id) AS n_patents
        FROM main_marts.fact_publication fp
        JOIN main_marts.fact_npl_link fnl ON fnl.work_id = fp.work_id
        JOIN main_marts.fact_patent_filing fpf ON fpf.patent_id = fnl.patent_id
        JOIN main_marts.dim_organization do2 ON do2.org_id = fpf.org_id
        WHERE fp.org_id = ? {scope}
        GROUP BY fpf.org_id, do2.canonical_name
        ORDER BY n_patents DESC
        LIMIT 10
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_org_flagship_paper(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Single most-cited paper (by patents) for a given research org."""
    scope, scope_params = _scope_clause(
        "COALESCE(fp.family_id, 'unattributed')", "fp.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT
            fp.work_id,
            dp.title,
            dp.publication_date,
            dp.abstract,
            COUNT(DISTINCT fnl.patent_id) AS n_citing_patents
        FROM main_marts.fact_publication fp
        JOIN main_marts.fact_npl_link fnl ON fnl.work_id = fp.work_id
        JOIN main_marts.dim_paper dp ON dp.work_id = fp.work_id
        WHERE fp.org_id = ? {scope}
        GROUP BY fp.work_id, dp.title, dp.publication_date, dp.abstract
        ORDER BY n_citing_patents DESC
        LIMIT 1
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_org_flagship_patent(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Single patent with most NPL paper citations for a given patenter org."""
    scope, scope_params = _scope_clause(
        "COALESCE(fpf.family_id, 'unattributed')", "fpf.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT
            fpf.patent_id,
            dp.title,
            fpf.filing_date,
            COUNT(DISTINCT fnl.work_id) AS n_papers_cited
        FROM main_marts.fact_patent_filing fpf
        JOIN main_marts.dim_patent dp ON dp.patent_id = fpf.patent_id
        JOIN main_marts.fact_npl_link fnl ON fnl.patent_id = fpf.patent_id
        WHERE fpf.org_id = ? {scope}
        GROUP BY fpf.patent_id, dp.title, fpf.filing_date
        ORDER BY n_papers_cited DESC
        LIMIT 1
        """,
        [org_id, *scope_params],
    )


# ── Trace one idea (Surface 5) ───────────────────────────────────────────────


@st.cache_data(ttl=3600)
def load_trace_paper(work_id: str) -> pl.DataFrame:
    """Paper card for trace-one-idea: title, abstract, pub_date, topic, orgs, family.

    org_name is every distinct organisation associated with the paper, comma-joined --
    a paper with several affiliated orgs would otherwise have one arbitrarily picked
    and the others silently hidden. NULL (not "Multiple institutions") when the paper
    genuinely has zero resolved organisations.

    family_id is the paper's OWN direct (5-way) family from fact_publication.family_id --
    not the cluster-label join through seed_cluster_family (3-way), since it feeds
    load_trace_family_stat() against the now-5-way mart_family.
    """
    return _query(
        """
        WITH orgs AS (
            SELECT DISTINCT fp.work_id, dorg.canonical_name
            FROM main_marts.fact_publication fp
            JOIN main_marts.dim_organization dorg ON dorg.org_id = fp.org_id
            WHERE fp.work_id = ?
        ),
        org_agg AS (
            SELECT work_id, STRING_AGG(canonical_name, ', ' ORDER BY canonical_name) AS org_names
            FROM orgs
            GROUP BY work_id
        ),
        paper_family AS (
            SELECT DISTINCT work_id, family_id
            FROM main_marts.fact_publication
            WHERE work_id = ?
        )
        SELECT
            dp.title,
            dp.publication_date,
            dp.abstract,
            dp.primary_topic_name,
            oa.org_names AS org_name,
            pf.family_id
        FROM main_marts.dim_paper dp
        LEFT JOIN org_agg oa ON oa.work_id = dp.work_id
        LEFT JOIN paper_family pf ON pf.work_id = dp.work_id
        WHERE dp.work_id = ?
        """,
        [work_id, work_id, work_id],
    )


@st.cache_data(ttl=3600)
def load_trace_links(work_id: str) -> pl.DataFrame:
    """Citing patents for a paper — one row per patent with all assignees, lag,
    and NPL link provenance (confidence + link_source: 'marx_fuegi' gold citation
    vs. our own 'doi' / 'fuzzy_title' matcher — see the hybrid NPL linkage rule).

    assignee is every co-assignee on the patent, comma-joined in assignee_sequence
    order -- patents can have multiple assignees, and picking just one (even the
    "primary") would misrepresent who actually holds the patent.
    """
    return _query(
        """
        WITH npl AS (
            SELECT DISTINCT ON (patent_id)
                patent_id, confidence, link_source, citation_lag_years
            FROM main_marts.fact_npl_link
            WHERE work_id = ?
            ORDER BY patent_id,
                CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                citation_lag_years ASC NULLS LAST
        ),
        assignee AS (
            SELECT
                fpf.patent_id,
                STRING_AGG(dorg.canonical_name, ', ' ORDER BY
                    CASE WHEN fpf.assignee_sequence IS NULL THEN 1 ELSE 0 END,
                    fpf.assignee_sequence
                ) AS assignee
            FROM main_marts.fact_patent_filing fpf
            JOIN main_marts.dim_organization dorg ON dorg.org_id = fpf.org_id
            WHERE fpf.patent_id IN (SELECT patent_id FROM npl)
            GROUP BY fpf.patent_id
        )
        SELECT
            n.patent_id,
            n.confidence,
            n.link_source,
            n.citation_lag_years,
            dp.title AS patent_title,
            dp.filing_date,
            a.assignee
        FROM npl n
        JOIN main_marts.dim_patent dp ON dp.patent_id = n.patent_id
        LEFT JOIN assignee a ON a.patent_id = n.patent_id
        ORDER BY n.citation_lag_years ASC NULLS LAST
        """,
        [work_id],
    )


@st.cache_data(ttl=3600)
def load_org_paper_output_by_family(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Paper count per document-level (5-way) family for a given org (researcher perspective).

    See load_org_output_by_family -- same family_id_key basis and UI label mapping.
    """
    scope, scope_params = _scope_clause(
        "mc.family_id_key", "mc.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT mc.family_id_key AS family_id, SUM(mc.doc_count) AS n_papers
        FROM main_marts.mart_competitive mc
        WHERE mc.org_id = ? AND mc.side = 'paper' {scope}
        GROUP BY mc.family_id_key
        ORDER BY n_papers DESC
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_org_top_research_clusters(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Top 5 research clusters (excluding c_noise) for an org — researcher side, with family_id.

    Same re-aggregation-before-ranking and cluster-accent-colour note as
    load_org_top_patent_clusters.
    """
    scope, scope_params = _scope_clause(
        "mc.family_id_key", "mc.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        WITH agg AS (
            SELECT mc.cluster_id, mc.tagline,
                   SUM(mc.doc_count)                              AS doc_count,
                   SUM(mc.doc_count) * 1.0 / MAX(mc.cluster_total) AS share
            FROM main_marts.mart_competitive mc
            WHERE mc.org_id = ? AND mc.side = 'paper' AND mc.cluster_id != 'c_noise' {scope}
            GROUP BY mc.cluster_id, mc.tagline
        )
        SELECT agg.cluster_id, agg.tagline, agg.doc_count, agg.share, scf.family_id
        FROM agg
        LEFT JOIN main_marts.seed_cluster_family scf ON scf.cluster_id = agg.cluster_id
        ORDER BY agg.doc_count DESC
        LIMIT 5
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_org_paper_years(
    org_id: str,
    family_ids: tuple[str, ...] | None = None,
    cluster_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Research paper count per publication year for a given org.

    family_ids/cluster_ids, if given, filter directly on fact_publication's own
    columns (family_id via COALESCE to 'unattributed' -- see _scope_clause) --
    no join needed. Same fact-table + family_id basis as the metric cards.
    """
    scope, scope_params = _scope_clause(
        "COALESCE(fp.family_id, 'unattributed')", "fp.cluster_id", family_ids, cluster_ids
    )
    return _query(
        f"""
        SELECT YEAR(dp.publication_date) AS year, COUNT(DISTINCT fp.work_id) AS n_papers
        FROM main_marts.fact_publication fp
        JOIN main_marts.dim_paper dp ON dp.work_id = fp.work_id
        WHERE fp.org_id = ?
          AND dp.publication_date IS NOT NULL {scope}
        GROUP BY year
        ORDER BY year
        """,
        [org_id, *scope_params],
    )


@st.cache_data(ttl=3600)
def load_trace_family_stat(family_id: str) -> pl.DataFrame:
    """Family row for the closing citation-lag stat on the trace page."""
    return _query(
        """
        SELECT family_name, median_lag_years_weighted, n_papers, n_patents, total_npl_links
        FROM main_marts.mart_family
        WHERE family_id = ?
        """,
        [family_id],
    )
