{#
  View materialization for DuckLake catalogs.

  dbt's view materialization swaps a `__dbt_tmp` view into place by renaming, which fails on
  DuckLake from the second run on. DuckLake replaces a view in one statement, so an existing
  view is left in place for `create or replace` to swap. An older DuckHaven server lists no
  views, so dbt may not know that one is there, which the same statement covers.

  Iceberg catalogs keep the inherited behaviour (dbt-duckdb 1.12's materialization, or
  dbt-core's on 1.11).
#}
{% materialization view, adapter='duckhaven', supported_languages=['sql'] %}

  {%- if not adapter.is_ducklake(this) -%}
    {%- if materialization_view_duckdb is defined -%}
      {{ return(materialization_view_duckdb()) }}
    {%- endif -%}
    {{ return(materialization_view_default()) }}
  {%- endif -%}

  {%- set existing_relation = load_cached_relation(this) -%}
  {%- set target_relation = this.incorporate(type='view') -%}
  {%- set grant_config = config.get('grants') -%}
  {%- set sql_header = config.get('sql_header', none) -%}

  {{ run_hooks(pre_hooks) }}

  {#- Only a table being turned into a view has to make way. -#}
  {%- if existing_relation is not none and not existing_relation.is_view %}
    {{ adapter.drop_relation(existing_relation) }}
  {%- endif %}

  {% call statement('main') -%}
    {%- if config.get('contract').enforced -%}
      {{ get_assert_columns_equivalent(sql) }}
    {%- endif %}
    {{ sql_header if sql_header is not none }}
    create or replace view {{ target_relation }} as (
      {{ sql }}
    )
  {%- endcall %}

  {{ run_hooks(post_hooks) }}

  {% set should_revoke = should_revoke(existing_relation, full_refresh_mode=True) %}
  {% do apply_grants(target_relation, grant_config, should_revoke=should_revoke) %}

  {% do persist_docs(target_relation, model) %}

  {{ return({'relations': [target_relation]}) }}

{% endmaterialization %}
