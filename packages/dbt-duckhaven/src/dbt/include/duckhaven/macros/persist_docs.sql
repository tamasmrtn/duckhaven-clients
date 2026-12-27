{#
  persist_docs.

  DuckHaven's sessions refuse COMMENT, so comments are sent as one-shot queries. Iceberg in
  DuckDB takes column comments but not COMMENT ON TABLE; a table's comment is its `comment`
  property there, and its column comments need DuckDB 2.0. Iceberg views can carry neither,
  and DuckLake 1.0 views take no column comments.
#}
{% macro duckhaven__persist_docs(relation, model, for_relation, for_columns) -%}
  {%- set is_ducklake = adapter.is_ducklake(relation) -%}
  {%- set wants_relation = for_relation and config.persist_relation_docs() and model.description -%}
  {%- set wants_columns = for_columns and config.persist_column_docs() and model.columns -%}

  {%- if relation.type == 'view' and not is_ducklake -%}
    {%- if wants_relation or wants_columns -%}
      {%- do adapter.warn_once("persist_docs is skipped for views on Iceberg catalogs") -%}
    {%- endif -%}
    {{ return('') }}
  {%- endif -%}

  {%- if wants_relation -%}
    {%- set comment = duckdb_escape_comment(model.description) -%}
    {%- if is_ducklake -%}
      {%- do adapter.run_one_shot(
        "comment on " ~ relation.type ~ " " ~ relation ~ " is " ~ comment
      ) -%}
    {%- else -%}
      {%- call statement('persist_relation_docs', auto_begin=False) -%}
        alter table {{ relation }} set ('comment' = {{ comment }})
      {%- endcall -%}
    {%- endif -%}
  {%- endif -%}

  {%- if wants_columns and relation.type == 'view' -%}
    {%- do adapter.warn_once("Column comments are skipped for views: DuckLake 1.0 has none") -%}
  {%- elif wants_columns and not is_ducklake and not adapter.has_iceberg_column_comments() -%}
    {%- do adapter.warn_once(
      "Column comments are skipped for Iceberg tables: the agent needs DuckDB 2.0 to write them"
    ) -%}
  {%- elif wants_columns -%}
    {%- set existing = {} -%}
    {%- for column in adapter.get_columns_in_relation(relation) -%}
      {%- do existing.update({column.name | lower: column.name}) -%}
    {%- endfor -%}
    {%- set documented = validate_doc_columns(relation, model.columns, existing.values() | list) -%}
    {%- set statements = [] -%}
    {%- for name in documented -%}
      {%- do statements.append(
        "comment on column " ~ relation ~ "." ~ adapter.quote(existing[name | lower])
        ~ " is " ~ duckdb_escape_comment(documented[name]['description'])
      ) -%}
    {%- endfor -%}
    {%- if statements -%}
      {%- do adapter.run_one_shot(statements | join(";\n")) -%}
    {%- endif -%}
  {%- endif -%}
{%- endmacro %}
