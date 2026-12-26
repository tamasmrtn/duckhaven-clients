{#
  Incremental materialization: dbt-duckdb's, with the target cleared first when it is going
  to be rebuilt anyway.

  On a full refresh dbt-duckdb 1.11 (and 1.12 on Iceberg) builds `<name>__dbt_tmp` and renames
  it into place. That fails here twice over. An Iceberg rename keeps the storage location, so
  the next full refresh collides with it; and the swap lists indexes with duckdb_indexes(),
  which DuckHaven rejects next to a scoped catalog. With no existing relation, dbt-duckdb
  creates the table under its own name and does neither. The table materialization does the
  same, so a failed rebuild leaves no table until the next successful run.
#}
{% materialization incremental, adapter='duckhaven', supported_languages=['sql'] %}

  {%- set existing_relation = load_cached_relation(this) -%}
  {%- if existing_relation is none -%}
    {%- do duckhaven__drop_unlisted_view(this) -%}
  {%- elif should_full_refresh() or existing_relation.is_view -%}
    {%- do adapter.drop_relation(existing_relation) -%}
  {%- endif -%}

  {{ return(materialization_incremental_duckdb()) }}

{% endmaterialization %}
