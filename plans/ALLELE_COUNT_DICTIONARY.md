# Shrinking the in-memory allele count dictionary

**Status:** proposal. Nothing here has been implemented, and the SQL and seqr code have not been run.
The encoding itself has been checked in Python for every count up to 400,000.

## Summary

seqr shows how often each variant occurs across all loaded samples, and lets users filter on that
count. ClickHouse answers both from `gt_stats_dict`, an in-memory dictionary holding eight counts for
every variant.

Only filtering needs the counts in memory, because it can touch millions of variants per search. It
needs two of them: the total allele count (AC) and the total homozygote count. Those can be stored
approximately, as long as the few variants near the cutoff are checked against the exact counts, which
are already on disk in `gt_stats`.

We propose to:

1. replace `gt_stats_dict` with `gt_stats_filter_dict` for SNVs/indels, holding AC and homozygote
   count as one-byte logarithmic codes
2. read the exact counts from `gt_stats` for the variants a search returns, and use them to finish the
   filtering, to sort and to display

This should cut the dictionary's memory by about 80%. Search results, variant keys and the UI do not
change.

## Expected saving

| People | Variants | Now (17 bytes each) | Proposed (3 bytes each) |
|---|---|---|---|
| 1,000 | 73M | 1.2 GB | 0.2 GB |
| 5,000 | 154M | 2.6 GB | 0.5 GB |
| 10,000 | 217M | 3.7 GB | 0.7 GB |

These are estimates:

- Variant numbers are projected from the gnomAD v4 chr1 allele count distribution, not from our data.
- Sizes are the count columns plus an assumed one-byte "present" flag per key.
- `FLAT` dictionaries are sized by the highest key, so gaps in the keys also use memory.

A reload is expected to hold the old and new copies at once, so the peak should fall too.

**Measure before starting.** If this dictionary is not a large share of the server's memory, the work
may not be worthwhile:

```sql
SELECT name, element_count, formatReadableSize(bytes_allocated) AS ram
FROM system.dictionaries
ORDER BY bytes_allocated DESC;
```

## How it works today

```
entries -> project_gt_stats -> gt_stats (disk) -> gt_stats_dict (memory)
```

`gt_stats_dict` holds `ac_` and `hom_` counts for each of `wes`, `wgs`, `lrs` and `affected`. It is
used in three ways:

| Use | Counts needed | How many variants |
|---|---|---|
| Filter on seqr AC or H/H | total AC, total hom | Potentially millions per search |
| Sort by callset AF (uses AC in ClickHouse) | total AC | Every result, up to 10,000 |
| Display | all eight | The results being returned |

## Scope

- **In:** GRCh37 and GRCh38 SNV/indel.
- **Out:** MITO and SV, which keep `gt_stats_dict`. Their dictionaries are much smaller.
- **Out:** how counts are calculated, and the variant key scheme.

## Design

### 1. The code

A count `n` is stored as:

```
n                                                  if n < 64
min(255, 64 + floor(18 * log2(n / 64) + 0.000001)) otherwise
```

- Counts up to 63 are stored exactly. Most variants are rare, so most fall here.
- Above that there are 18 steps per doubling, so each code covers a range about 4% wide (never more
  than 5%). For example, code 75 means 98 to 101.
- Code 255 means 100,102 or more.
- The small constant matters. Powers of two fall exactly on a boundary between codes, so without it a
  rounding difference between ClickHouse and Python could give the same count two different codes.

A larger count never gets a smaller code. So `code <= code(cutoff)` keeps every variant that passes
the filter. The only extras it lets through share the cutoff's own code:

| Cutoff | Counts sharing its code | Extras to remove |
|---|---|---|
| 0 to 63 | the cutoff only | none |
| 100 | 98 to 101 | AC 101 |
| 1,000 | 986 to 1,023 | AC 1,001 to 1,023 |
| 3,000 | 2,897 to 3,010 | AC 3,001 to 3,010 |

Step 4 removes the extras.

### 2. New dictionary

One for each genome build, in a new migration (`0028`):

```sql
CREATE DICTIONARY `GRCh38/SNV_INDEL/gt_stats_filter_dict`
(
    key      UInt32,
    ac_code  UInt8,
    hom_code UInt8
)
PRIMARY KEY key
SOURCE(CLICKHOUSE(USER '...' PASSWORD '...' QUERY '
    WITH ac_wes + ac_wgs + ac_lrs AS ac,
         hom_wes + hom_wgs + hom_lrs AS hom
    SELECT key,
           if(ac < 64, toUInt8(ac),
              toUInt8(least(255, 64 + floor(18 * log2(greatest(ac, 64) / 64) + 0.000001)))) AS ac_code,
           if(hom < 64, toUInt8(hom),
              toUInt8(least(255, 64 + floor(18 * log2(greatest(hom, 64) / 64) + 0.000001)))) AS hom_code
    FROM seqr.`GRCh38/SNV_INDEL/gt_stats`'))
LIFETIME(MIN 0 MAX 0)
LAYOUT(FLAT(MAX_ARRAY_SIZE 1000000000))
```

GRCh37 is the same with `MAX_ARRAY_SIZE 200000000`.

As in `0025` and `0026`, the migration must take the database name from the connection when it runs,
not from settings at import. Otherwise tests build the dictionary over the wrong database.

### 3. Search queries (`clickhouse_search/managers.py`)

Mark the SNV/indel models, for example with `COUNTS_FROM_TABLE = True` on
`BaseAnnotationsGRCh37SnvIndel`, which the GRCh38 model inherits from. For those models the dictionary
is used only for filtering, and queries stop returning counts:

| Method | Change |
|---|---|
| `join_seqr_pop`, `_join_annotations` | Do not add `seqrPop` |
| `annotation_values` | Return `populations` without `seqr` or `seqr_affected` |
| `_filter_seqr_frequency` | Compare codes from `gt_stats_filter_dict` |

The cutoff is converted in Python:

```python
def count_code(n):
    """Must match the expression in gt_stats_filter_dict."""
    if n < 64:
        return n
    return min(255, 64 + math.floor(18 * math.log2(n / 64) + 0.000001))
```

so `ac: 3000` becomes `dictGet('...gt_stats_filter_dict', 'ac_code', key) <= 163`.

### 4. Exact counts (`clickhouse_search/search.py`)

Fetch the exact counts once, as soon as a query's results are read. This finishes the filtering and
supplies the values for sorting and display:

```python
GT_STATS_FIELDS = [
    f'{field}_{suffix}' for field in ('ac', 'hom') for suffix in ('wes', 'wgs', 'lrs', 'affected')
]


def _format_seqr_populations(row):
    row = row or {}
    seqr = {}
    for field in ('ac', 'hom'):
        counts = {f'{field}_{s}': row.get(f'{field}_{s}', 0) for s in ('wes', 'wgs', 'lrs')}
        seqr.update(counts)
        seqr[field] = sum(counts.values())
    affected = {field: row.get(f'{field}_affected', 0) for field in ('ac', 'hom')}
    return {'seqr': seqr, 'seqr_affected': affected}


def add_exact_seqr_counts(results, genome_version, freqs=None):
    """Add exact counts to SNV/indel results and drop any that are over the seqr cutoffs."""
    def variants(result):
        return result if isinstance(result, list) else [result]

    # Only SNV/indel results lack transcripts at this point
    snv_indels = [v for result in results for v in variants(result) if 'transcripts' not in v]
    if not snv_indels:
        return results

    rows = GT_STATS_CLASS_MAP[genome_version].objects.filter(
        key__in={v['key'] for v in snv_indels},
    ).values('key', *GT_STATS_FIELDS)
    counts_by_key = {row['key']: row for row in rows}
    for variant in snv_indels:
        variant['populations'].update(_format_seqr_populations(counts_by_key.get(variant['key'])))

    callset = (freqs or {}).get('callset') or {}

    def passes(variant):
        if 'transcripts' in variant:
            return True
        seqr = variant['populations']['seqr']
        return all(
            callset.get(cutoff) is None or seqr[field] <= callset[cutoff]
            for field, cutoff in (('ac', 'ac'), ('hom', 'hh'))
        )

    return [result for result in results if all(passes(v) for v in variants(result))]
```

`GT_STATS_CLASS_MAP` is new. It maps each genome version to its `GtStats...SnvIndel` model, like the
existing `TRANSCRIPTS_CLASS_MAP`.

Every route that returns variants needs it:

| Route | Where to add it |
|---|---|
| Searches, compound het searches and gene lookup | `_evaluate_results`, which all of them use. It needs the genome version and `freqs` passed in |
| Single variant lookup | `_clickhouse_variant_lookup`, before formatting |
| Saved variants | `get_clickhouse_annotations`, before formatting |
| `tag_seqr_prioritized_variants` | `_run_search` and `_execute_comp_het_search`, see below |

Points to watch:

- **`tag_seqr_prioritized_variants` runs its queries directly**, with seqr AC cutoffs of 100, 1,000 and
  2,000. If it is missed, it will tag variants slightly over the cutoff. `_run_search` does not select
  `populations`, so there it only needs the cutoff check, and only for SNV/indel.
- **Compound het pairs** are dropped if either variant is over the cutoff.
- **A missing row means zero**, matching what `dictGet` returns now.
- **Caching and sorting need no change.** Counts are added before results are sorted and cached, so
  both use exact values. Searches cached before the release already contain them.

### 5. Reloading the dictionary

Each place that reloads `gt_stats_dict` needs the new dictionary for SNV/indel:

| Where | Change |
|---|---|
| Loading pipeline, `ClickHouseDictionary` in `v03_pipeline/lib/misc/clickhouse.py` | Add the new dictionary and return it for SNV/indel from `for_dataset_type` |
| Loading pipeline, `rebuild_gt_stats` | Change the guard, see below |
| `delete_clickhouse_project` in `clickhouse_search/search.py` | Reload the new dictionary for SNV/indel, and the old one too until step 5 of the rollout |
| `clickhouse_search/search_tests.py` | Same, in test setup |
| `deploy/aws/scripts/clickhouse_drop_all_tables.sql` | Drop the new dictionaries too |

**`rebuild_gt_stats` needs care.** It skips any dataset type that doesn't use `GT_STATS_DICT`. Once
SNV/indel stops using it, rebuilds would be skipped with only an info-level log message. The guard
should ask whether the dataset type has any count dictionary:

```python
if not ClickHouseDictionary.for_dataset_type(dataset_type):
```

### 6. VLM service (`vlm/clickhouse_utils.py`)

VLM reads `gt_stats_dict` directly, one variant at a time, and adds WES and WGS only. It needs exact
counts without long-read, so it should read the table instead:

```sql
SELECT sum(ac_wes + ac_wgs), sum(hom_wes + hom_wgs)
FROM `GRCh38/SNV_INDEL/gt_stats`
WHERE key IN (SELECT key FROM `GRCh38/SNV_INDEL/key_lookup` WHERE variantId = '...')
```

The VLM database user will need `SELECT` on both `gt_stats` tables, and
`vlm/setup_clickhouse_test_data.py` will need to create them.

## Rollout

The order matters. If seqr switches before the pipeline reloads the new dictionary, filters will use
stale counts.

1. **Add the dictionaries** (migration `0028`). Nothing uses them yet.
2. **Release the pipeline** so that it reloads both old and new SNV/indel dictionaries, with the new
   `rebuild_gt_stats` guard.
3. **Grant VLM access** to `gt_stats`, then release VLM and seqr.
4. **Check** the results as described below.
5. **Release the pipeline again** so that it stops reloading the old SNV/indel dictionaries.
6. **Drop the old SNV/indel dictionaries** (a later migration). This is when the memory is released.

Allow memory for both dictionaries from step 1 to step 6.

Until step 5, going back only means releasing the previous seqr and VLM versions. After step 5 the old
dictionary is out of date, so the pipeline must reload it first.

## Testing

**ClickHouse and Python agree on the code.** Run the dictionary's expression over
`numbers(200000)` and compare every value with `count_code`. This is the most important test: if the
two differ, variants could be lost from results without any error.

**The dictionary matches the table.** For each genome build, compare `ac_code` and `hom_code` with the
same expression over `gt_stats`, and expect no mismatches.

**Results are unchanged.** The existing search tests compare whole variants, including `populations`,
so their expected results should not need editing. The test that reads `seqrPop` through
`join_seqr_pop` will. Add tests for:

- AC and H/H cutoffs above 63, with variants just below, at and just above the cutoff
- a compound het pair where only one variant is over the cutoff
- `tag_seqr_prioritized_variants` with a variant just over a cutoff
- a variant with no `gt_stats` row
- SNV/indel and MITO variants with the same key
- sorting by callset AF
- a rebuild for SNV/indel actually running

**Speed.** Compare before and after for a family search with an AC filter, and for a search returning
close to 10,000 variants. The second is the main risk: exact counts are now fetched from disk for every
result of a search, not read from memory. If it is slow, a smaller `index_granularity` on `gt_stats`
would reduce how much is read for each key.

## Behaviour changes

- **Very common variants:** counts are now exact. Today each stored count is capped at 65,535.
- **Searches close to the 10,000 result limit:** the limit is applied before the extras are removed, so
  a search with a cutoff above 63 could be refused when its true total is just under the limit.

## Alternatives considered

| Option | Why not |
|---|---|
| Store the two totals as `UInt16`, capped at 65,535 | The closest alternative. Filtering finishes in ClickHouse, so there are no extras to remove, but it uses 5 bytes per variant instead of 3: 0.8 GB instead of 0.5 GB at 5,000 people, and 1.1 GB instead of 0.7 GB at 10,000 |
| Store the two totals as `UInt8`, capped at 255 | Same memory as this proposal, but a filter such as `ac <= 3000`, the default for gene searches, would let every common variant through |
| Log codes without the exact check | Simpler, but cutoffs above 63 would be up to 5% out, and results could show counts over the cutoff |
| Pack all eight counts into one `UInt64`, with an overflow dictionary | Uses about three times the memory, and is more complex |
| Keep only common variants (e.g. AC > 16) in a hashed dictionary | Uses more memory. Becomes the better choice if we move to 64-bit variant IDs, as it doesn't need dense keys |
| No dictionary; join to `gt_stats` on disk | Would save the most, but may make AC filters too slow. Worth benchmarking |

## Open questions

1. How much memory does `gt_stats_dict` use in production, and what share of the total is it?
2. Is the extra saving over two `UInt16` totals worth the exact check? The two designs share most of
   their work, so it is possible to start with `UInt16` and move to codes later.
3. Should VLM start including long-read samples? This proposal leaves that unchanged.
