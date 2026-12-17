---
name: generate-ontology
description: "Draft a PostgreSQL ontology.yml from built Wren MDL and business rules. Use after generate-mdl and enrich-context to discover entity aliases, approved sources and executable scalar metrics for Wren MCP."
license: Apache-2.0
metadata:
  author: wrenai
---

# Generate an ontology from Wren context

Use a project with an up-to-date target/mdl.json and knowledge/rules/*.md. For onboarding, see `wren skills get generate-mdl` and `wren skills get enrich-context`.

## Prepare the input

1. Validate the source with `wren context validate` and refresh it with `wren context build` from the project directory.
2. Review the physical model descriptions and business rules for scope, secrets, sensitive data and test leakage. The generator sends selected metadata and rule text to the OpenAI API. Use it only when authorized. For a blind evaluation, copy only target/mdl.json and the approved rule files to a fresh directory. Keep questions, answers, SQL examples and prior catalogs outside it.
3. Set OPENAI_API_KEY in the environment. Use the Python environment that contains Wren. Run from the project or isolated input directory.

```sh
python -m wren.ontology_generation --project . --output ontology.yml
```

The generator refuses to overwrite a file. Use another output path to try a new draft. The same entry point is available through `wren skills get generate-ontology --script generate`.

## Review the draft

GPT-4.1-mini proposes a plan. GPT-4.1 generates the entity lookups and scalar metric SQL. The generator validates names, template structure and result aliases, then plans the queries offline through Wren. A fresh GPT-4.1 request reviews the generated SQL against the same policy and schema. If it reports discrepancies, the generator revises the draft once. Each stage can retry twice on validation errors. The receipt includes the initial draft hash, review findings and final hash. No database credentials, live rows or tools are provided to either model.

Treat generated SQL as untrusted. Review the source list against policy, verify the physical bindings and functions, and check time boundaries, join grain, ID types and units. Planning cannot establish business correctness or enforce permissions. Use a separate read-only profile with database grants limited to approved sources. Do not automatically promote a draft to a shared server.

## Serve and evaluate

Record the printed input and output hashes. Freeze the artifact before loading any evaluation prompts. Run the approved file against the same MDL using the existing ontology mode.

```sh
wren serve mcp --project . --profile reporting --ontology ontology.yml
```

Use list_concepts, resolve_entity and query_metric. Each metric supports one optional entity filter, one half-open date range and one scalar value. Report unsupported requests explicitly. Evaluate fresh sessions against a separate answer key. Never send scoring feedback to the generator during a frozen run.
