# Changelog

## [0.20.0](https://github.com/Canner/WrenAI/compare/wren-v0.19.0...wren-v0.20.0) (2026-12-31)


### Features

* **wren:** support per-call MCP project selection over stdio ([#2969](https://github.com/Canner/WrenAI/issues/2969)) ([2a8473f](https://github.com/Canner/WrenAI/commit/2a8473f018b3a33595794824aa334a13876d2b8e))


### Bug Fixes

* **genbi:** pin a wren-core-wasm version that can load composite primary keys ([#2957](https://github.com/Canner/WrenAI/issues/2957)) ([704dd6e](https://github.com/Canner/WrenAI/commit/704dd6e5491bf404e2e9962dd37b29d2fe10d48f))
* **wren:** keep the time in MySQL hour, minute and second DATE_TRUNC ([#2966](https://github.com/Canner/WrenAI/issues/2966)) ([93af5d6](https://github.com/Canner/WrenAI/commit/93af5d643d6e0c53c38e93969c0f9d7244d5b570))
* **wren:** preserve the live schema index during replacement ([#2931](https://github.com/Canner/WrenAI/issues/2931)) ([c24e194](https://github.com/Canner/WrenAI/commit/c24e194d7416a34fb2cae52cb3b17b0e04e4b406))
* **wren:** read set-operation scopes under their sqlglot 30.19 name ([#2975](https://github.com/Canner/WrenAI/issues/2975)) ([fcff3ac](https://github.com/Canner/WrenAI/commit/fcff3ac7a76900916cd3766f31520f1b05049962))
* **wren:** render EXTRACT, not date_part, in Trino model CTEs ([#2925](https://github.com/Canner/WrenAI/issues/2925)) ([76f4f4e](https://github.com/Canner/WrenAI/commit/76f4f4ee4e71a24c3563eed1de8ccca49bc3daed))
* **wren:** require lancedb 0.26 or newer for the memory extras ([#2972](https://github.com/Canner/WrenAI/issues/2972)) ([f985275](https://github.com/Canner/WrenAI/commit/f985275294323796f0d34c0213f91e2d24b3710f))
* **wren:** skip Nullable wrapper for non-nullable types in ClickHouse CAST(NULL AS T) ([#2918](https://github.com/Canner/WrenAI/issues/2918)) ([3aa3405](https://github.com/Canner/WrenAI/commit/3aa34050e3429cd041b61d37d896c0e49cdf79f4))
* **wren:** use UTF-8 for CLI stdio so piped commands stop crashing on Windows ([#2841](https://github.com/Canner/WrenAI/issues/2841)) ([44c88c3](https://github.com/Canner/WrenAI/commit/44c88c32241422d37855cd579bad8ff1f2b189d9))
* **wren:** wrap MySQL/Doris/StarRocks queries that already have a LIMIT ([#2960](https://github.com/Canner/WrenAI/issues/2960)) ([d07d3a9](https://github.com/Canner/WrenAI/commit/d07d3a9301252685ae3c5eeddf837841e2017093))

## [0.19.0](https://github.com/Canner/WrenAI/compare/wren-v0.18.1...wren-v0.19.0) (2026-12-18)


### Features

* **wren:** add Apache Pinot as a data source ([#2898](https://github.com/Canner/WrenAI/issues/2898)) ([29aaa2d](https://github.com/Canner/WrenAI/commit/29aaa2d288edb3ce7a3dc53b96e8fe0cd91b5aee))


### Bug Fixes

* **context:** run MDL analysis on cubes during validate_manifest when views are absent ([#2920](https://github.com/Canner/WrenAI/issues/2920)) ([7df6105](https://github.com/Canner/WrenAI/commit/7df610512bc7c85d8e38ed5a7077d8389e8dd35b))
* **core:** bound the names of columns joined under a relation alias ([#2924](https://github.com/Canner/WrenAI/issues/2924)) ([5ceef2d](https://github.com/Canner/WrenAI/commit/5ceef2df4d4b826755d231f0aed44341a04a9e06))
* **core:** stop ClickHouse ?secure=on from disabling TLS ([#2889](https://github.com/Canner/WrenAI/issues/2889)) ([2d0a3b0](https://github.com/Canner/WrenAI/commit/2d0a3b0eca3ee5c4a1e75a21ebf5cb6575496112))
* **genbi:** register snapshot parquet files before loading the mdl ([#2910](https://github.com/Canner/WrenAI/issues/2910)) ([3655bb3](https://github.com/Canner/WrenAI/commit/3655bb38521dfc2e50c9a0d6aac8b5d17385f3f1))
* **genbi:** support HTTP byte-Range requests and --host in wren genbi open ([#2919](https://github.com/Canner/WrenAI/issues/2919)) ([47eebe3](https://github.com/Canner/WrenAI/commit/47eebe3a14f1202d8497e4999e059d29813302b8))
* **wren:** accept a comment after the terminating semicolon ([#2911](https://github.com/Canner/WrenAI/issues/2911)) ([c0d82fe](https://github.com/Canner/WrenAI/commit/c0d82fe3dd6910dd8497069dae911e76b3aeec1a))
* **wren:** bind every spelling of a model to its generated CTE ([#2941](https://github.com/Canner/WrenAI/issues/2941)) ([e4a1341](https://github.com/Canner/WrenAI/commit/e4a1341302f475c7b43fc82c3782f94264a53784))
* **wren:** refuse file and network readers on the MCP server ([#2938](https://github.com/Canner/WrenAI/issues/2938)) ([f54397f](https://github.com/Canner/WrenAI/commit/f54397fd46e6ae73f22fed49da53cb3bd3224bb2))

## [0.18.1](https://github.com/Canner/WrenAI/compare/wren-v0.18.0...wren-v0.18.1) (2026-12-07)


### Bug Fixes

* **agent:** flag aggregates multiplied by CTEs and derived tables ([#2864](https://github.com/Canner/WrenAI/issues/2864)) ([aa1d46b](https://github.com/Canner/WrenAI/commit/aa1d46b26d4dbbcba95a28255ac6ce8bb882a3e2))
* attach DuckDB files named like a built-in catalog ([#2876](https://github.com/Canner/WrenAI/issues/2876)) ([ac5a77c](https://github.com/Canner/WrenAI/commit/ac5a77c06d54a212875b3c17249c6bb04d8e67b1))
* **clickhouse:** preserve scalar subquery column scope in aggregate aliases ([#2893](https://github.com/Canner/WrenAI/issues/2893)) ([9907739](https://github.com/Canner/WrenAI/commit/990773944870949152d9c1ec2f6133c46c92a42b))
* fingerprint SecretStr values in to_key_string ([#2895](https://github.com/Canner/WrenAI/issues/2895)) ([fa2422c](https://github.com/Canner/WrenAI/commit/fa2422caffe4eba2a21f360f4334dbfba2a3e0bd))
* **wren:** accept ClickHouse ARRAY JOIN aliases in MDL column validation ([#2886](https://github.com/Canner/WrenAI/issues/2886)) ([8051ce4](https://github.com/Canner/WrenAI/commit/8051ce48b423df9e8598e43fa36ba7a218e79f5e))
* **wren:** keep toNullable off LAG/LEAD values ClickHouse can't make nullable ([#2871](https://github.com/Canner/WrenAI/issues/2871)) ([7edd5fe](https://github.com/Canner/WrenAI/commit/7edd5fec14586175fae8c5e73f9c0a4a76aa5482))
* **wren:** reject unresolved columns in MDL-only scopes ([#2851](https://github.com/Canner/WrenAI/issues/2851)) ([48de0b6](https://github.com/Canner/WrenAI/commit/48de0b6cbd02cbbe3753f29e37f4be24e8a9a7fd))
* **wren:** sign MinIO requests for a configurable region ([#2877](https://github.com/Canner/WrenAI/issues/2877)) ([ba480fc](https://github.com/Canner/WrenAI/commit/ba480fc176a1e220924465afa0c580e7a87389b3))


### Dependencies

* patch high and moderate security advisories in lockfiles ([#2857](https://github.com/Canner/WrenAI/issues/2857)) ([c9dfe00](https://github.com/Canner/WrenAI/commit/c9dfe005541e1cef8245af75797b8135c85a07dd))


### Documentation

* fix broken links in the core docs index and wren READMEs ([#2866](https://github.com/Canner/WrenAI/issues/2866)) ([a1aca3d](https://github.com/Canner/WrenAI/commit/a1aca3d474a4fbdc9b7d2a1dca0a7988213c56ee))

## [0.18.0](https://github.com/Canner/WrenAI/compare/wren-v0.17.1...wren-v0.18.0) (2026-11-10)


### Features

* **wren:** serve a project-bound agent and governed MCP through a shared context layer ([#2848](https://github.com/Canner/WrenAI/issues/2848)) ([c4d6ac3](https://github.com/Canner/WrenAI/commit/c4d6ac35f73759cb2de53c4ae0557788c300f708))


### Bug Fixes

* **wren:** address deferred review findings from the serve-agent context layer ([#2852](https://github.com/Canner/WrenAI/issues/2852)) ([b7f972f](https://github.com/Canner/WrenAI/commit/b7f972f92982b73a679407366ad842d29b105e54))
* **wren:** keep result columns that share a name in JSON output ([#2822](https://github.com/Canner/WrenAI/issues/2822)) ([2f70e4a](https://github.com/Canner/WrenAI/commit/2f70e4a0045f63e1d55690b0b6d8a39428476c1b))
* **wren:** preserve physical-column renames across Ossie export/import ([#2837](https://github.com/Canner/WrenAI/issues/2837)) ([07e31d6](https://github.com/Canner/WrenAI/commit/07e31d6a80125332bfdb59b5a889de217f577b23))
* **wren:** respect CTE visibility when expanding semantic models ([#2833](https://github.com/Canner/WrenAI/issues/2833)) ([8edc086](https://github.com/Canner/WrenAI/commit/8edc086b1f8f9f2974b9faf8ab7c639c85851b46))
* **wren:** scope flag grouping to the select that groups it ([#2853](https://github.com/Canner/WrenAI/issues/2853)) ([affcac7](https://github.com/Canner/WrenAI/commit/affcac77efb96cf096a5a5e0df4c87ebc2357218))

## [0.17.1](https://github.com/Canner/WrenAI/compare/wren-v0.17.0...wren-v0.17.1) (2026-10-30)


### Bug Fixes

* **core:** use to_arrow_table for DuckDB 2.0 compatibility ([#2842](https://github.com/Canner/WrenAI/issues/2842)) ([6c48e83](https://github.com/Canner/WrenAI/commit/6c48e83a5eb0ab81dc91f5652063b634969eff2a))

## [0.17.0](https://github.com/Canner/WrenAI/compare/wren-v0.16.0...wren-v0.17.0) (2026-10-23)


### Features

* **wren:** add `wren context export-ossie` and follow the OSI → Apache Ossie rename ([#2806](https://github.com/Canner/WrenAI/issues/2806)) ([3a5cac4](https://github.com/Canner/WrenAI/commit/3a5cac4ddcf2104c15a7cdcbf425dea21c80da7a))
* **wren:** add `wren context import ossie` and `wren context export ossie` ([#2821](https://github.com/Canner/WrenAI/issues/2821)) ([190ed1e](https://github.com/Canner/WrenAI/commit/190ed1ee09c6f07d906e81274ad6d5733e13b93c))
* **wren:** import a Wren project from an OpenMetadata catalog ([#2807](https://github.com/Canner/WrenAI/issues/2807)) ([3eecec4](https://github.com/Canner/WrenAI/commit/3eecec4a7a14caa598ea9f7876a3533256f86225))


### Bug Fixes

* constrain MCP SDK to the supported major version ([#2810](https://github.com/Canner/WrenAI/issues/2810)) ([0ff9382](https://github.com/Canner/WrenAI/commit/0ff9382a82dcd1ff16776e485e40456e339e3ebe))
* preserve dbt tests and relationships for quoted columns ([#2811](https://github.com/Canner/WrenAI/issues/2811)) ([aa9432e](https://github.com/Canner/WrenAI/commit/aa9432ec42e93519b23b86bb47e48d6e360d3a30))
* **wren:** bump certifi to 2026.10.19 (GHSA-6q48-6c7w-9gw2) ([#2824](https://github.com/Canner/WrenAI/issues/2824)) ([9868d0c](https://github.com/Canner/WrenAI/commit/9868d0c8b3f0ef81d7dfa173768d6e65491411b3))
* **wren:** keep `just test` collecting without the postgres extra ([#2801](https://github.com/Canner/WrenAI/issues/2801)) ([5a287c5](https://github.com/Canner/WrenAI/commit/5a287c5befd6f52db71d12593d0848f2dd0c0299))
* **wren:** keep dates and integers intact in --output json ([#2805](https://github.com/Canner/WrenAI/issues/2805)) ([54941db](https://github.com/Canner/WrenAI/commit/54941dbdcb036b6b6e5dc528bb4b0bab5be2d8c2))
* **wren:** make an Ossie file that converts cleanly also validate, build and query ([#2823](https://github.com/Canner/WrenAI/issues/2823)) ([8400453](https://github.com/Canner/WrenAI/commit/8400453d915590c1a7e4193c9f243ed5fa0520bd))
* **wren:** resolve model aliases within SQL query scopes ([#2798](https://github.com/Canner/WrenAI/issues/2798)) ([b04ac03](https://github.com/Canner/WrenAI/commit/b04ac034e2f76db189c26e0b574015d39a5fd4d5))
* **wren:** serialize shared DuckDB connection access ([#2797](https://github.com/Canner/WrenAI/issues/2797)) ([3e82da3](https://github.com/Canner/WrenAI/commit/3e82da311f3e79501d54b57531de3bbc84e5da9b))
* **wren:** translate dialect-neutral SQL that ClickHouse rejects or misreads ([#2783](https://github.com/Canner/WrenAI/issues/2783)) ([6975f82](https://github.com/Canner/WrenAI/commit/6975f829de046d446ab16801cbec9a4d81dae88c))

## [0.16.0](https://github.com/Canner/WrenAI/compare/wren-v0.15.0...wren-v0.16.0) (2026-10-16)


### Features

* **wren:** add StarRocks as a first-class data source ([#2790](https://github.com/Canner/WrenAI/issues/2790)) ([4e1c25e](https://github.com/Canner/WrenAI/commit/4e1c25ecfbe7dfc6fabfb668a704203fe46018a2))


### Bug Fixes

* **context:** count errors in the validate warning summary ([#2781](https://github.com/Canner/WrenAI/issues/2781)) ([fedf182](https://github.com/Canner/WrenAI/commit/fedf182b4bb8294623d9cc0a9db4fbae1edf63fb))
* **context:** keep cubes when importing an MDL with init --from-mdl ([#2771](https://github.com/Canner/WrenAI/issues/2771)) ([e65351e](https://github.com/Canner/WrenAI/commit/e65351eb0e06ee534297beccc83f3ca22b5dd8b8))
* **context:** name the project when init --from-mdl gets an MDL without one ([#2780](https://github.com/Canner/WrenAI/issues/2780)) ([c51af37](https://github.com/Canner/WrenAI/commit/c51af37bf6b9befec8f5e6c95462763e17bf9999))
* **context:** read v2 cube metadata as UTF-8 ([#2769](https://github.com/Canner/WrenAI/issues/2769)) ([2cc843f](https://github.com/Canner/WrenAI/commit/2cc843fd87d6cfe9831554721559018dda2938a0))
* **core/wren:** bump urllib3, pyjwt and sentence-transformers for security advisories ([#2787](https://github.com/Canner/WrenAI/issues/2787)) ([e467c8d](https://github.com/Canner/WrenAI/commit/e467c8db2cdf259f65d4587390bd48836d8b2d99))
* **memory:** carry the reindex failure reason out of the watch loop ([#2767](https://github.com/Canner/WrenAI/issues/2767)) ([a834e21](https://github.com/Canner/WrenAI/commit/a834e21ee9bee9ad190805e90022665d01d46ab1))
* **wren:** make test-unit run the whole unit tree like CI does ([#2768](https://github.com/Canner/WrenAI/issues/2768)) ([702e17d](https://github.com/Canner/WrenAI/commit/702e17d62da4fde12056728801a0bce491052c36))
* **wren:** multiline subquery wrap to prevent trailing comment swallowing ([#2733](https://github.com/Canner/WrenAI/issues/2733)) ([#2754](https://github.com/Canner/WrenAI/issues/2754)) ([eab640c](https://github.com/Canner/WrenAI/commit/eab640c67c91ab6fd237dc19629c22f77497d89b))
* **wren:** resolve profile secrets from the selected project ([#2796](https://github.com/Canner/WrenAI/issues/2796)) ([9c2fea9](https://github.com/Canner/WrenAI/commit/9c2fea9d72760a8ee1eaefcfd0d9ed302a94b308))
* **wren:** strip semicolon before trailing comment in strip_trailing_semicolon ([#2752](https://github.com/Canner/WrenAI/issues/2752)) ([4d55c52](https://github.com/Canner/WrenAI/commit/4d55c52a223c641dacb2fbd3c6a6cfcdb37d9a85))
* **wren:** write project files as UTF-8 so init/build work on Windows ([#2770](https://github.com/Canner/WrenAI/issues/2770)) ([8d254db](https://github.com/Canner/WrenAI/commit/8d254db2aa8a26178d4afa8d1e65f913a8619a2a))


### Documentation

* **wren:** correct CLI commands and connector modules in CLAUDE.md ([#2759](https://github.com/Canner/WrenAI/issues/2759)) ([369eee1](https://github.com/Canner/WrenAI/commit/369eee1579c2c442d4810a1ca3e93908ff16d85c))

## [0.15.0](https://github.com/Canner/WrenAI/compare/wren-v0.14.0...wren-v0.15.0) (2026-09-16)


### Features

* **wren:** reach cube orderBy from the CLI and the MCP query_cube tool ([#2730](https://github.com/Canner/WrenAI/issues/2730)) ([be1f9b5](https://github.com/Canner/WrenAI/commit/be1f9b57d2664aeb8287eef3eae3d931d90da3b9))


### Bug Fixes

* **bigquery:** support Application Default Credentials ([#2726](https://github.com/Canner/WrenAI/issues/2726)) ([19495ee](https://github.com/Canner/WrenAI/commit/19495eedbe3ba934310f65ee6f320abd12da9007))
* **wren:** bigquery and duckdb LIMIT wrap breaks on SQL ending in a trailing comment ([#2734](https://github.com/Canner/WrenAI/issues/2734)) ([0be34c0](https://github.com/Canner/WrenAI/commit/0be34c041205bef6592dfcd6d7ff8cbdb12ce015))
* **wren:** detect a SELECT * in any UNION/INTERSECT/EXCEPT branch, not just the first ([#2743](https://github.com/Canner/WrenAI/issues/2743)) ([871118e](https://github.com/Canner/WrenAI/commit/871118e94f1525c401d867074c05e7e8eefca1cc))
* **wren:** oracle, redshift and trino LIMIT wrap breaks on SQL ending in a trailing comment ([#2736](https://github.com/Canner/WrenAI/issues/2736)) ([1fdd864](https://github.com/Canner/WrenAI/commit/1fdd864e0c48decd25a05c586ea7658330b77bf6))
* **wren:** postgres LIMIT pushdown breaks on SQL ending in a trailing comment ([#2728](https://github.com/Canner/WrenAI/issues/2728)) ([9ff9649](https://github.com/Canner/WrenAI/commit/9ff9649f91c8a84f721fcbecb33cc9f71ca2d1a5))

## [0.14.0](https://github.com/Canner/WrenAI/compare/wren-v0.13.4...wren-v0.14.0) (2026-09-08)


### Features

* **wren:** add `wren cloud` to bind a local project to a Wren Cloud git remote ([#2706](https://github.com/Canner/WrenAI/issues/2706)) ([8e532b4](https://github.com/Canner/WrenAI/commit/8e532b497da8131d3d90abbfab5752d592eba4e2))
* **wren:** add a torch-free onnx embedding backend for wren memory ([#2707](https://github.com/Canner/WrenAI/issues/2707)) ([308a0dd](https://github.com/Canner/WrenAI/commit/308a0ddb36706bf7248bd8a06ad6193a27eb78fe))


### Bug Fixes

* **wren:** connect MSSqlConnector with autocommit so statements are not left in an open transaction ([#2705](https://github.com/Canner/WrenAI/issues/2705)) ([4d167fc](https://github.com/Canner/WrenAI/commit/4d167fc0c3678abcbdd7120d912788305fbfe51b))
* **wren:** forget query_history rows deleted from knowledge/sql on reindex ([#2703](https://github.com/Canner/WrenAI/issues/2703)) ([10a6432](https://github.com/Canner/WrenAI/commit/10a6432afb24c5ba92f87d13693393e8b0a66401))
* **wren:** make resolve_model_name's case-insensitive fallback deterministic ([#2719](https://github.com/Canner/WrenAI/issues/2719)) ([c59ec23](https://github.com/Canner/WrenAI/commit/c59ec230d2a117bb85313efeb24a5107342322c0))

## [0.13.4](https://github.com/Canner/WrenAI/compare/wren-v0.13.3...wren-v0.13.4) (2026-09-02)


### Bug Fixes

* **context:** normalise model columns in load_models ([#2614](https://github.com/Canner/WrenAI/issues/2614)) ([d48498f](https://github.com/Canner/WrenAI/commit/d48498fd553e0aa6fd6066f127ff7732335f6d37))
* **context:** reject v1 view upgrades that map two views to the same target ([#2696](https://github.com/Canner/WrenAI/issues/2696)) ([992f1da](https://github.com/Canner/WrenAI/commit/992f1da21b94293c72881484135cbab88fb04b31))
* **cube:** load/validate like views; fail loud on mdl.json ([#2668](https://github.com/Canner/WrenAI/issues/2668)) ([5cf36cd](https://github.com/Canner/WrenAI/commit/5cf36cd7aad1caff2dba8e10252585026be48ef6))
* **memory:** validate imported query pair field types ([#2656](https://github.com/Canner/WrenAI/issues/2656)) ([2e87902](https://github.com/Canner/WrenAI/commit/2e87902ed6911c67bf9520478b594d56957923a5))
* **skills:** wrap generate-mdl SKILL.md's relationships.yml example under the required key ([#2676](https://github.com/Canner/WrenAI/issues/2676)) ([a8e8d04](https://github.com/Canner/WrenAI/commit/a8e8d04013ae64e3794aec0d4533e85c45f93fea))
* **wren:** accept only read-only SELECT statements in the query path ([#2679](https://github.com/Canner/WrenAI/issues/2679)) ([ce9513d](https://github.com/Canner/WrenAI/commit/ce9513d68ae73887ce858940d58fe26b4dda12b7))
* **wren:** connect with autocommit so a failed statement cannot poison the connection ([#2683](https://github.com/Canner/WrenAI/issues/2683)) ([5e01777](https://github.com/Canner/WrenAI/commit/5e01777e7cd7f025466b958d82494882cdc14eb2))
* **wren:** mark truncated values in the skipped-row report ([#2675](https://github.com/Canner/WrenAI/issues/2675)) ([11184dc](https://github.com/Canner/WrenAI/commit/11184dc69d4a9f72a6ee8db2263f82231b8f14ac))
* **wren:** preserve wide MySQL and Doris decimals ([#2657](https://github.com/Canner/WrenAI/issues/2657)) ([7ca6c77](https://github.com/Canner/WrenAI/commit/7ca6c77118dd87ba29ccbc973c756e5bdd5f0bf0))
* **wren:** report a validation error for non-scalar model/view names ([#2681](https://github.com/Canner/WrenAI/issues/2681)) ([56e007d](https://github.com/Canner/WrenAI/commit/56e007da9b70f4554c32c0831576410a8b811b32))

## [0.13.3](https://github.com/Canner/WrenAI/compare/wren-v0.13.2...wren-v0.13.3) (2026-08-18)


### Bug Fixes

* **context:** filter non-mapping entries in _load_views_v1 ([#2604](https://github.com/Canner/WrenAI/issues/2604)) ([9bdae39](https://github.com/Canner/WrenAI/commit/9bdae39c99a818faa91229bd4a3972c00643f041))
* **context:** harden description checks for bad MDL rows ([#2616](https://github.com/Canner/WrenAI/issues/2616)) ([b56d4da](https://github.com/Canner/WrenAI/commit/b56d4da16b5a05125448827d0154777c2c3692a4))
* **context:** harden relationships load + validate like views ([#2613](https://github.com/Canner/WrenAI/issues/2613)) ([d234608](https://github.com/Canner/WrenAI/commit/d23460893dfbda63097a5da889432230208eca79))
* **genbi:** harden non-dict apps.yml entries in list/get/register ([#2587](https://github.com/Canner/WrenAI/issues/2587)) ([dae7076](https://github.com/Canner/WrenAI/commit/dae7076ccc3335615b61e61cd938637f17146f5e))
* **genbi:** reject non-object Vercel API JSON ([#2582](https://github.com/Canner/WrenAI/issues/2582)) ([4cd4bf8](https://github.com/Canner/WrenAI/commit/4cd4bf8d7ee1e3f27c2deca4d9f1eabb799ae99a))
* **memory:** reject non-list relationship models in schema_indexer ([#2605](https://github.com/Canner/WrenAI/issues/2605)) ([73c1255](https://github.com/Canner/WrenAI/commit/73c1255439795ac9cf538b706ec4c208d6d3f25b))
* **memory:** skip non-dict rows in extract_schema_items/describe ([#2586](https://github.com/Canner/WrenAI/issues/2586)) ([32d76bf](https://github.com/Canner/WrenAI/commit/32d76bfdab57260e24ebb4cd12d22ab4111e090d))
* **memory:** skip unnamed cubes/measures/dimensions in schema_indexer ([#2665](https://github.com/Canner/WrenAI/issues/2665)) ([f29b5b0](https://github.com/Canner/WrenAI/commit/f29b5b0a01e31db07f7e1a4c0dbdc258d48deca3))
* **spark:** apply limit via DataFrame.limit before toPandas ([#2574](https://github.com/Canner/WrenAI/issues/2574)) ([4483ce8](https://github.com/Canner/WrenAI/commit/4483ce8c7eaccf7a8ebc454586884b4d4869f206))
* **wren-cli:** surface skipped non-mapping rows in parse/translate-types ([#2570](https://github.com/Canner/WrenAI/issues/2570)) ([fc4ebf0](https://github.com/Canner/WrenAI/commit/fc4ebf01130040623abaf2defc500e53a98baee1))
* **wren:** bound the session-context cache to 32 LRU entries ([#2628](https://github.com/Canner/WrenAI/issues/2628)) ([f92e681](https://github.com/Canner/WrenAI/commit/f92e681fd5731f477dadfed963b63397cf95a283))
* **wren:** classify bare TimeoutError as DatabaseTimeoutError in WrenEngine ([#2654](https://github.com/Canner/WrenAI/issues/2654)) ([7f7370e](https://github.com/Canner/WrenAI/commit/7f7370e4e9b05a51dbde918cd5c9ecbedafe3d20))
* **wren:** preserve unconstrained PostgreSQL NUMERIC precision ([#2655](https://github.com/Canner/WrenAI/issues/2655)) ([2c264e5](https://github.com/Canner/WrenAI/commit/2c264e56ee2409fe6d426380fbda6b56950c3ac4))
* **wren:** prevent context upgrade path traversal ([#2649](https://github.com/Canner/WrenAI/issues/2649)) ([6db8bed](https://github.com/Canner/WrenAI/commit/6db8bed56a9063944f149b3ff3dd6eb54b3c1897))
* **wren:** validate import paths before force cleanup ([#2580](https://github.com/Canner/WrenAI/issues/2580)) ([60ee894](https://github.com/Canner/WrenAI/commit/60ee8947670661e0a3faeafbb464e217921f7f6b))

## [0.13.2](https://github.com/Canner/WrenAI/compare/wren-v0.13.1...wren-v0.13.2) (2026-07-28)


### Bug Fixes

* **ask:** guided template's recall step uses a valid CLI option ([#2565](https://github.com/Canner/WrenAI/issues/2565)) ([f242be4](https://github.com/Canner/WrenAI/commit/f242be4689a93d2da6f214c38c414352d07ebdaf))
* **athena:** strip trailing semicolon on unlimited query path ([#2535](https://github.com/Canner/WrenAI/issues/2535)) ([06e4c42](https://github.com/Canner/WrenAI/commit/06e4c42ddeed6a7c78c178ffb0a7a086783364c0))
* **bigquery:** push LIMIT into SQL and strip trailing semicolon ([#2465](https://github.com/Canner/WrenAI/issues/2465)) ([0a25df3](https://github.com/Canner/WrenAI/commit/0a25df3eaba8d40ece29061c6970c63a46717178))
* **duckdb:** strip trailing semicolon on unlimited query path ([#2489](https://github.com/Canner/WrenAI/issues/2489)) ([3d1be24](https://github.com/Canner/WrenAI/commit/3d1be241e8cc625b7bb7df17cc871365edfbab9f))
* **mcp:** apply default row cap in list_stored_queries markdown fallback ([#2526](https://github.com/Canner/WrenAI/issues/2526)) ([86fac4f](https://github.com/Canner/WrenAI/commit/86fac4fcb2fdadeb5b7f5939539c19df24f8644c))
* **memory:** skip non-dict columns in seed query generation ([#2514](https://github.com/Canner/WrenAI/issues/2514)) ([a3de389](https://github.com/Canner/WrenAI/commit/a3de389752f5cfc5c01de9333bbf9f0c1e252597))
* **memory:** skip non-dict models/relationships/views in schema_indexer ([#2533](https://github.com/Canner/WrenAI/issues/2533)) ([50493ab](https://github.com/Canner/WrenAI/commit/50493ab2f965d2febb1a850c6ca37ad5e67eb1d1))
* **mssql:** preserve outer CTEs and ORDER BY when flattening pagination wrap ([#2579](https://github.com/Canner/WrenAI/issues/2579)) ([a93184d](https://github.com/Canner/WrenAI/commit/a93184dc1d9584a8c4d33b08e3e9183e85445a57))
* **mssql:** strip trailing semicolons before sqlglot LIMIT rewrite ([#2476](https://github.com/Canner/WrenAI/issues/2476)) ([2e2d0a9](https://github.com/Canner/WrenAI/commit/2e2d0a9346319f0d871c84048fdc08687b8c1ba4))
* **oracle:** strip trailing semicolon on unlimited query path ([#2534](https://github.com/Canner/WrenAI/issues/2534)) ([78b5b93](https://github.com/Canner/WrenAI/commit/78b5b934792b8869c185bdb15796d2fdcf32c0ab))
* **profile:** exclude connection_url from selectable datasources ([#2527](https://github.com/Canner/WrenAI/issues/2527)) ([62712f2](https://github.com/Canner/WrenAI/commit/62712f21d9264578bfb34fd439b6cf5486b161fb))
* **profile:** mask secrets nested under kwargs and settings in profile debug ([#2525](https://github.com/Canner/WrenAI/issues/2525)) ([682e829](https://github.com/Canner/WrenAI/commit/682e829bb52f3fbcd4d2a203664f371ba2442f7b))
* **redshift:** strip trailing semicolon on unlimited query path ([#2482](https://github.com/Canner/WrenAI/issues/2482)) ([812e802](https://github.com/Canner/WrenAI/commit/812e80289687715460304469a5af01cecfcaf1ad))
* **redshift:** use public strip_trailing_semicolon on unlimited path ([#2560](https://github.com/Canner/WrenAI/issues/2560)) ([50e710d](https://github.com/Canner/WrenAI/commit/50e710deea6df466bce23c5915ccfd148d5f1113))
* **spark:** strip trailing semicolon before sql/dry_run ([#2464](https://github.com/Canner/WrenAI/issues/2464)) ([f4b45ed](https://github.com/Canner/WrenAI/commit/f4b45eddab3bd19919045c3f3bee16c85a8f7ebf))


### Documentation

* set an explicit contribution bar for agent-authored PRs ([#2602](https://github.com/Canner/WrenAI/issues/2602)) ([b590b65](https://github.com/Canner/WrenAI/commit/b590b6503d7634a36d9c0cace477bff145376e37))

## [0.13.1](https://github.com/Canner/WrenAI/compare/wren-v0.13.0...wren-v0.13.1) (2026-07-20)


### Bug Fixes

* **athena:** push LIMIT into SQL and strip trailing semicolon on wrap ([#2457](https://github.com/Canner/WrenAI/issues/2457)) ([79af489](https://github.com/Canner/WrenAI/commit/79af489464431c4bdaf1ff44a28050f0086376c9))
* **canner:** strip trailing semicolon on unlimited query path ([#2488](https://github.com/Canner/WrenAI/issues/2488)) ([c7e7462](https://github.com/Canner/WrenAI/commit/c7e7462e30bee1ba356861f885f7554fe8fefa3d))
* **clickhouse:** catch SqlglotError in type string parsing ([#2523](https://github.com/Canner/WrenAI/issues/2523)) ([e99d5ee](https://github.com/Canner/WrenAI/commit/e99d5eef086896152b29a0e5af30fa51e1bd765c))
* **connector:** use public strip_trailing_semicolon in dry_run paths ([#2550](https://github.com/Canner/WrenAI/issues/2550)) ([4e0c4f3](https://github.com/Canner/WrenAI/commit/4e0c4f35db1024cd5361b8b7156d878dd600630d))
* **context:** guard `wren context show`/`validate` against null relationship models ([#2494](https://github.com/Canner/WrenAI/issues/2494)) ([30f045d](https://github.com/Canner/WrenAI/commit/30f045d327f72d2acf5ed7749d831c7d5a86edce))
* **databricks:** strip trailing semicolon before query execute ([#2477](https://github.com/Canner/WrenAI/issues/2477)) ([7aebe4e](https://github.com/Canner/WrenAI/commit/7aebe4e7e28523cd34944e611f1d1981e694fa1d))
* **datafusion:** strip trailing semicolon before dry_run ([#2463](https://github.com/Canner/WrenAI/issues/2463)) ([fc5949f](https://github.com/Canner/WrenAI/commit/fc5949fde786653ba67e404b9592283d8f0b2fcd))
* **memory:** guard schema indexing against null relationship models ([#2493](https://github.com/Canner/WrenAI/issues/2493)) ([e19677f](https://github.com/Canner/WrenAI/commit/e19677fbe3fcc3249b7f24dfb45c7dcc01261c56))
* **postgres:** strip trailing semicolon on unlimited query path ([#2490](https://github.com/Canner/WrenAI/issues/2490)) ([7e4cfca](https://github.com/Canner/WrenAI/commit/7e4cfca9b40fc9b4055137b1a73718ef79358a6c))
* **profile:** mask all registry-sensitive fields in `wren profile debug` ([#2492](https://github.com/Canner/WrenAI/issues/2492)) ([68cf17b](https://github.com/Canner/WrenAI/commit/68cf17bd3b26a1a508694b44ce3f0a057eb60bde))
* **snowflake:** strip trailing semicolon before dry_run describe ([#2487](https://github.com/Canner/WrenAI/issues/2487)) ([724c9bd](https://github.com/Canner/WrenAI/commit/724c9bd2fce3d7b6cc1fbb53b7cf83f08fbefd9e))
* **trino:** coerce verify=false URL/kwargs for SSL connections ([#2481](https://github.com/Canner/WrenAI/issues/2481)) ([243eec8](https://github.com/Canner/WrenAI/commit/243eec883e12657791bcf911f4c2f2de6638bfa8))
* **trino:** fall back on Sqlglot TokenError for type strings ([#2505](https://github.com/Canner/WrenAI/issues/2505)) ([82ad7a1](https://github.com/Canner/WrenAI/commit/82ad7a1c473f8b28fd8df32d5e35b9955bc30b61))
* **trino:** sanitize bracketed userinfo and URL-decode credentials ([#2472](https://github.com/Canner/WrenAI/issues/2472)) ([769e222](https://github.com/Canner/WrenAI/commit/769e222a1366e4c2eaff8177a10065f2fb295efa))
* **type_mapping:** skip non-dict rows in parse/translate_types ([#2508](https://github.com/Canner/WrenAI/issues/2508)) ([aab727f](https://github.com/Canner/WrenAI/commit/aab727fa240f362547d2f21f56bc54bd2c17bdde))
* **wren:** align MCP handlers with ServeContext and query limits ([#2500](https://github.com/Canner/WrenAI/issues/2500)) ([55c128a](https://github.com/Canner/WrenAI/commit/55c128ab20a27ad20b2bce2320fa3bafd883be05))
* **wren:** bump transitive deps to clear security advisories ([#2529](https://github.com/Canner/WrenAI/issues/2529)) ([9b2c362](https://github.com/Canner/WrenAI/commit/9b2c362f42c4f05651d8d2adbc128fadbb043a93))
* **wren:** treat non-string SQL as not exploratory ([#2509](https://github.com/Canner/WrenAI/issues/2509)) ([cba94ad](https://github.com/Canner/WrenAI/commit/cba94ad1476ba4583695fed2aa3da31ddbbf59f3))


### Performance Improvements

* **wren:** defer memory model initialization ([#2513](https://github.com/Canner/WrenAI/issues/2513)) ([736175c](https://github.com/Canner/WrenAI/commit/736175c83f562e842b0e906279962cedfe9908bd))


### Documentation

* **wren:** fix cube hierarchy YAML examples ([#2502](https://github.com/Canner/WrenAI/issues/2502)) ([d0c6a46](https://github.com/Canner/WrenAI/commit/d0c6a46b348be785e3fbbc41270a4aadefbfb42a))

## [0.13.0](https://github.com/Canner/WrenAI/compare/wren-v0.12.0...wren-v0.13.0) (2026-07-13)


### Features

* **wren:** serve project capabilities over MCP ([#2438](https://github.com/Canner/WrenAI/issues/2438)) ([a38bfd7](https://github.com/Canner/WrenAI/commit/a38bfd7fb1deb7df675816cea97ebaec75890dd9))


### Bug Fixes

* **clickhouse:** sanitize brackets in connection-URL userinfo before parse ([#2454](https://github.com/Canner/WrenAI/issues/2454)) ([ef0a824](https://github.com/Canner/WrenAI/commit/ef0a824d3d39bc689d0aaec71949d4faf1228fcc))
* **clickhouse:** use unquote (not unquote_plus) for URL credentials; decode database ([#2436](https://github.com/Canner/WrenAI/issues/2436)) ([d9ba1a1](https://github.com/Canner/WrenAI/commit/d9ba1a13087b2438217623f3d6832189877cd401))
* **deps:** patch idna, cryptography, and pytest security advisories ([#2458](https://github.com/Canner/WrenAI/issues/2458)) ([8c72492](https://github.com/Canner/WrenAI/commit/8c724925aae679281e30a872469ecf20d85a854c))
* **mssql:** sanitize brackets in connection-URL userinfo before parse ([#2447](https://github.com/Canner/WrenAI/issues/2447)) ([5d94aaa](https://github.com/Canner/WrenAI/commit/5d94aaa4fbdfd64e626fbba14c9de55310563202))
* **oracle:** sanitize brackets in connection-URL userinfo before parse ([#2448](https://github.com/Canner/WrenAI/issues/2448)) ([89b1ec7](https://github.com/Canner/WrenAI/commit/89b1ec7f039451bffe4e384d9a4e9e5ff1a8c6d9))
* **oracle:** URL-decode credentials from connection_url ([#2434](https://github.com/Canner/WrenAI/issues/2434)) ([7db2651](https://github.com/Canner/WrenAI/commit/7db2651726efaeda4a38e05cae3a4c4b8a7b06ff))
* **sdk:** URL-decode ClickHouse connection-URL credentials and database ([#2444](https://github.com/Canner/WrenAI/issues/2444)) ([f178cfe](https://github.com/Canner/WrenAI/commit/f178cfefded33e3de60407f81940258ddb1ea1f0))
* **snowflake:** push LIMIT into SQL and strip trailing semicolon on wrap ([#2456](https://github.com/Canner/WrenAI/issues/2456)) ([4348f7a](https://github.com/Canner/WrenAI/commit/4348f7a0a91762e4e9386f845478ad9b29e45890))
* **trino:** URL-decode credentials and identifiers from connection URL ([#2435](https://github.com/Canner/WrenAI/issues/2435)) ([51ed348](https://github.com/Canner/WrenAI/commit/51ed34885e1946cd3f20d38e60c36c3add3e614a))
* **type-mapping:** fall back on sqlglot TokenError, not just ParseError ([#2433](https://github.com/Canner/WrenAI/issues/2433)) ([b7cecc7](https://github.com/Canner/WrenAI/commit/b7cecc77643b7c30a084802c9057a99c0aae26e8))

## [0.12.0](https://github.com/Canner/WrenAI/compare/wren-v0.11.0...wren-v0.12.0) (2026-07-06)


### Features

* **memory:** add 'wren memory watch' to auto-reindex on source changes ([#2418](https://github.com/Canner/WrenAI/issues/2418)) ([d5911c5](https://github.com/Canner/WrenAI/commit/d5911c5fb3352a8e7652d90db645b5d487084c37))
* **policy:** govern data-reading TVFs in all positions + structure source-func allowlist ([#2419](https://github.com/Canner/WrenAI/issues/2419)) ([5ff51e4](https://github.com/Canner/WrenAI/commit/5ff51e4a0f941761b3e12c9975b88c77e0e3d892))
* **wren:** add cross-dialect type translation to type_mapping ([#2410](https://github.com/Canner/WrenAI/issues/2410)) ([e124ff5](https://github.com/Canner/WrenAI/commit/e124ff538f512716a4d4779d495c6f4e38e3e072))


### Bug Fixes

* **athena:** strip trailing semicolon before EXPLAIN in dry_run ([#2421](https://github.com/Canner/WrenAI/issues/2421)) ([830dfbe](https://github.com/Canner/WrenAI/commit/830dfbeb7896e7321d63c799de73b71120d2d127))
* **athena:** treat DECIMAL(p) as scale 0, not a default non-zero scale ([#2403](https://github.com/Canner/WrenAI/issues/2403)) ([22d3125](https://github.com/Canner/WrenAI/commit/22d3125ced39c4e463ebff4d6c05bbeac1ea6209))
* **clickhouse:** default port-less clickhouse+https URLs to 8443, not 8123 ([#2412](https://github.com/Canner/WrenAI/issues/2412)) ([06a51a8](https://github.com/Canner/WrenAI/commit/06a51a81b002434365acacdf33d138599386df8f))
* **clickhouse:** reconcile default port when `secure` is toggled via kwargs or query params ([#2426](https://github.com/Canner/WrenAI/issues/2426)) ([f28b886](https://github.com/Canner/WrenAI/commit/f28b8867fc7f534668742a3d003a67342fecc170))
* **context:** preserve leading underscores in _snake_to_camel key conversion ([#2414](https://github.com/Canner/WrenAI/issues/2414)) ([0cf9fa3](https://github.com/Canner/WrenAI/commit/0cf9fa3ece85141ce5dcf51f0eba1908a6d547ce))
* **databricks:** strip trailing semicolon before subquery-wrapping in dry_run ([#2422](https://github.com/Canner/WrenAI/issues/2422)) ([35abf74](https://github.com/Canner/WrenAI/commit/35abf747873bc0e9097bd299438c6bb3b31e5d7b))
* **datafusion:** strip trailing semicolon before subquery-wrapping in query ([#2430](https://github.com/Canner/WrenAI/issues/2430)) ([8929764](https://github.com/Canner/WrenAI/commit/8929764310b51c2b59e4e67fbadd8ae41c1e2c3f))
* **duckdb:** case-insensitive .duckdb discovery, deterministic attach aliases, and single-statement SQL hardening ([#2411](https://github.com/Canner/WrenAI/issues/2411)) ([cfbd209](https://github.com/Canner/WrenAI/commit/cfbd209d906497d0f2c0b481ffba08c9756d991c))
* finish wren-engine → wrenai rename cleanup ([#2425](https://github.com/Canner/WrenAI/issues/2425)) ([0733d37](https://github.com/Canner/WrenAI/commit/0733d379e15f041235bd7ff7449ecc421834a7f4))
* **genbi:** normalise null apps/schema_version in app index ([#2406](https://github.com/Canner/WrenAI/issues/2406)) ([0c031d6](https://github.com/Canner/WrenAI/commit/0c031d60b0fdbb28925970622434721f3fd631db))
* **memory:** guard seed-query generation against null relationship models/condition ([#2424](https://github.com/Canner/WrenAI/issues/2424)) ([f96e978](https://github.com/Canner/WrenAI/commit/f96e9785cdc71655d7fbe5b6507f2f0b09720261))
* **oracle:** strip trailing semicolon before subquery-wrapping ([#2423](https://github.com/Canner/WrenAI/issues/2423)) ([fe92e5b](https://github.com/Canner/WrenAI/commit/fe92e5b2a2870f9b40c763507e3a90e4a584bbde))
* **osi:** skip empty expressions when picking a dialect expression ([#2413](https://github.com/Canner/WrenAI/issues/2413)) ([bcf78d1](https://github.com/Canner/WrenAI/commit/bcf78d19aa3dba61a79d633321f929f8a77ec740))
* **policy:** block table-valued functions reached via JOIN in strict mode ([#2405](https://github.com/Canner/WrenAI/issues/2405)) ([a2a37b3](https://github.com/Canner/WrenAI/commit/a2a37b39556f05e2aaa1a9550540cec1ed0a1aed))
* **postgres:** strip trailing semicolon before subquery-wrapping ([#2407](https://github.com/Canner/WrenAI/issues/2407)) ([3122f4f](https://github.com/Canner/WrenAI/commit/3122f4fbeda1175de21078296f7aaa4cf38b87cb))
* **redshift:** strip trailing semicolon before subquery-wrapping ([#2420](https://github.com/Canner/WrenAI/issues/2420)) ([a60a14a](https://github.com/Canner/WrenAI/commit/a60a14a868e47162943b9634c6121b449cfe4cf6))
* **trino:** treat DECIMAL(p) as scale 0, not a default non-zero scale ([#2404](https://github.com/Canner/WrenAI/issues/2404)) ([1be4baa](https://github.com/Canner/WrenAI/commit/1be4baaeba6f6a54febda73a5850bb47f25c6f40))

## [0.11.0](https://github.com/Canner/WrenAI/compare/wren-v0.10.1...wren-v0.11.0) (2026-06-26)


### Features

* **wren:** add v5 project layout (schema_version 5) ([#2386](https://github.com/Canner/WrenAI/issues/2386)) ([d50b9bc](https://github.com/Canner/WrenAI/commit/d50b9bcc58d4242e39b3d728c328b446e074997d))
* **wren:** case-aware column & model binding in the CTE rewriter ([#2400](https://github.com/Canner/WrenAI/issues/2400)) ([58f3f51](https://github.com/Canner/WrenAI/commit/58f3f5113ef2da7189541e4ad2b89182e6f86a48))
* **wren:** v5 project layout — knowledge/ first-class, memory decoupled from LanceDB ([#2399](https://github.com/Canner/WrenAI/issues/2399)) ([3e34906](https://github.com/Canner/WrenAI/commit/3e34906e4b690f454e0435e57fda8ec60a1b1595))


### Bug Fixes

* **wren:** run full unit suite in CI and fix upgrade tests for schema_version 5 ([#2388](https://github.com/Canner/WrenAI/issues/2388)) ([c36e56e](https://github.com/Canner/WrenAI/commit/c36e56ebd285c0c07444ce7deb900055fe7cf538))

## [0.10.1](https://github.com/Canner/WrenAI/compare/wren-v0.10.0...wren-v0.10.1) (2026-06-22)


### Bug Fixes

* disable transformers progress bar on Windows ([#2368](https://github.com/Canner/WrenAI/issues/2368)) ([f91529b](https://github.com/Canner/WrenAI/commit/f91529b62c6367440f0a6a87f894d3765663127f))

## [0.10.0](https://github.com/Canner/WrenAI/compare/wren-v0.9.0...wren-v0.10.0) (2026-06-18)


### Features

* **wren-core:** support composite (multi-column) primary keys ([#2345](https://github.com/Canner/WrenAI/issues/2345)) ([d33917f](https://github.com/Canner/WrenAI/commit/d33917f046f4ac0abddbbce9ce6c9c10b5adb10a))
* **wren:** GenBI app build & deploy — semantic layer → shareable web app ([#2348](https://github.com/Canner/WrenAI/issues/2348)) ([67257bf](https://github.com/Canner/WrenAI/commit/67257bf2a867df8271c52e0aa352e9b4c3ae155e))


### Bug Fixes

* ensure UTF-8 encoding for YAML file operations on Windows ([#2357](https://github.com/Canner/WrenAI/issues/2357)) ([322bd79](https://github.com/Canner/WrenAI/commit/322bd798da9e50945af6bc2132622b908073ce7c))
* **memory:** avoid identifier columns in aggregation seed queries ([#2358](https://github.com/Canner/WrenAI/issues/2358)) ([d5e7879](https://github.com/Canner/WrenAI/commit/d5e78790b95fe188e5e208cc7b794bdf550a44e8))
* **mysql:** handle brackets in connection URLs ([#2367](https://github.com/Canner/WrenAI/issues/2367)) ([8850abe](https://github.com/Canner/WrenAI/commit/8850abe74d9442062354953d06136dfc3823955a))
* **wren:** load cubes from folder-per-entity layout ([#2350](https://github.com/Canner/WrenAI/issues/2350)) ([6f2542e](https://github.com/Canner/WrenAI/commit/6f2542e117cd4d7b0631745cd400cbf3f5a948d7))


### Performance Improvements

* **cli:** use find_spec instead of eager import to detect memory extra ([#2352](https://github.com/Canner/WrenAI/issues/2352)) ([81d15fa](https://github.com/Canner/WrenAI/commit/81d15faa3cadc7c5bfeb716f1a241e16cac25c04))


### Documentation

* **wren:** document macOS memory first-run scan ([#2354](https://github.com/Canner/WrenAI/issues/2354)) ([40b1a97](https://github.com/Canner/WrenAI/commit/40b1a97caadd95dd5273519916c98578a210edda))
* **wren:** fix cube quickstart and align YAML/CLI examples with implementation ([#2359](https://github.com/Canner/WrenAI/issues/2359)) ([be69509](https://github.com/Canner/WrenAI/commit/be69509f06506ad89f299af1eaf9025a90ca50c6))

## [0.9.0](https://github.com/Canner/WrenAI/compare/wren-v0.8.1...wren-v0.9.0) (2026-06-04)


### Features

* **wren:** query MDL views in the SDK rewriter and strict mode ([#2334](https://github.com/Canner/WrenAI/issues/2334)) ([731c9c0](https://github.com/Canner/WrenAI/commit/731c9c0d92e665254afb2eff129f9e061a932fd2))
* **wren:** serve agent skills and reference docs from the CLI ([#2329](https://github.com/Canner/WrenAI/issues/2329)) ([cbd10cd](https://github.com/Canner/WrenAI/commit/cbd10cd0ae31876e9dc8a0d113c482b29b6f5ad2))


### Bug Fixes

* **wren:** support Databricks catalog ([#2340](https://github.com/Canner/WrenAI/issues/2340)) ([5e58ef6](https://github.com/Canner/WrenAI/commit/5e58ef633fe3e657f99e512a3fdd33b61d03dbdd))

## [0.8.1](https://github.com/Canner/WrenAI/compare/wren-v0.8.0...wren-v0.8.1) (2026-05-28)


### Dependencies

* clear 5 high-severity Dependabot alerts on main ([#2330](https://github.com/Canner/WrenAI/issues/2330)) ([cee71e6](https://github.com/Canner/WrenAI/commit/cee71e6444025599d0949b8761e9fdf23abf2c04))

## [0.8.0](https://github.com/Canner/WrenAI/compare/wren-v0.7.0...wren-v0.8.0) (2026-05-26)


### Features

* **wren:** add dbt import workflow ([#2279](https://github.com/Canner/WrenAI/issues/2279)) ([0bd16b8](https://github.com/Canner/WrenAI/commit/0bd16b8a95c7f599488177f9a56e232c17760e25))
* **wren:** build MDL manifests from OSI semantic models ([#2322](https://github.com/Canner/WrenAI/issues/2322)) ([983cf8b](https://github.com/Canner/WrenAI/commit/983cf8bff589b5028b611bcb1ef89834990f9517))


### Bug Fixes

* **wren:** honor SQL identifier case across policy, extract, and CTE rewriter ([#2310](https://github.com/Canner/WrenAI/issues/2310)) ([9b5fe22](https://github.com/Canner/WrenAI/commit/9b5fe22ee35209ec23ec3bd4fe2b04133407a8bc))

## [0.7.0](https://github.com/Canner/WrenAI/compare/wren-v0.6.0...wren-v0.7.0) (2026-05-22)


### ⚠ BREAKING CHANGES

* **wren:** rename PyPI package from wren-engine to wrenai ([#2315](https://github.com/Canner/WrenAI/issues/2315))

### Features

* **wasm:** full Cube support — validate, translate, PyO3, CLI, WASM, docs ([#2282](https://github.com/Canner/WrenAI/issues/2282)) ([026111e](https://github.com/Canner/WrenAI/commit/026111e54ec31e7165f9fd79c5c998070e66626c))


### Documentation

* **wren:** rebrand README to Wren AI and expand rename migration note ([#2316](https://github.com/Canner/WrenAI/issues/2316)) ([f3a00eb](https://github.com/Canner/WrenAI/commit/f3a00eb971a27186824954eff64b32f7e290db3c))


### Miscellaneous Chores

* **wren:** rename PyPI package from wren-engine to wrenai ([#2315](https://github.com/Canner/WrenAI/issues/2315)) ([20cffa9](https://github.com/Canner/WrenAI/commit/20cffa904f2d47c048c9247a77687b3fdfe24416))

## [0.6.0](https://github.com/Canner/WrenAI/compare/wren-v0.5.0...wren-v0.6.0) (2026-05-13)


### Features

* **context:** bind a connection profile to a project ([#2251](https://github.com/Canner/WrenAI/issues/2251)) ([41fbe41](https://github.com/Canner/WrenAI/commit/41fbe411fd1f1bb7a4080fbcedc7c886678276d1))

## [0.5.0](https://github.com/Canner/WrenAI/compare/wren-v0.4.0...wren-v0.5.0) (2026-05-05)


### Features

* **core:** import wren-engine into core/ ([cc9b67f](https://github.com/Canner/WrenAI/commit/cc9b67f593bf94c7418e0abb0ed46aa4a21613c3))
* **core:** import wren-engine into core/ ([#2209](https://github.com/Canner/WrenAI/issues/2209)) ([8b8a1a3](https://github.com/Canner/WrenAI/commit/8b8a1a3c5bf2a43d56ea1587782a0d5d853803b2))

## [0.4.0](https://github.com/Canner/wren-engine/compare/wren-v0.3.0...wren-v0.4.0) (2026-04-30)


### Features

* **wren:** .env-driven profile secrets, auto connection validation, and wren-install-guide skill ([#1588](https://github.com/Canner/wren-engine/issues/1588)) ([38ceaf1](https://github.com/Canner/wren-engine/commit/38ceaf1f73a91bf123e609aa6e402d5b971d3340))

## [0.3.0](https://github.com/Canner/wren-engine/compare/wren-v0.2.0...wren-v0.3.0) (2026-04-20)


### Features

* add MDL layout versioning and dialect field on Model and View ([#1556](https://github.com/Canner/wren-engine/issues/1556)) ([0384931](https://github.com/Canner/wren-engine/commit/03849312d5934c606c0e43d0bd41d091892b4454))
* add wren-core-wasm module with browser WASM support ([#1568](https://github.com/Canner/wren-engine/issues/1568)) ([4f9201b](https://github.com/Canner/wren-engine/commit/4f9201b7f98ce34fba9069b10da7a52b2c338b8b))
* **wren-core:** add refSql model support ([#1555](https://github.com/Canner/wren-engine/issues/1555)) ([bdaddf2](https://github.com/Canner/wren-engine/commit/bdaddf25bb9c10287b7f2062e727c26ac0e76303))
* **wren:** add `wren docs connection-info` CLI command ([#1507](https://github.com/Canner/wren-engine/issues/1507)) ([87efbfd](https://github.com/Canner/wren-engine/commit/87efbfdb91aece1c46999a3cc1bae72b77de778b))
* **wren:** add LanceDB-backed memory layer for schema and query retrieval ([#1494](https://github.com/Canner/wren-engine/issues/1494)) ([dfdff01](https://github.com/Canner/wren-engine/commit/dfdff010371f649abfa999b9fd08a729b81b15f2))
* **wren:** add memory list, forget, dump & load commands ([#1531](https://github.com/Canner/wren-engine/issues/1531)) ([de424e8](https://github.com/Canner/wren-engine/commit/de424e8b08d4125456895935e99dfd79ddd21f3f))
* **wren:** add profile management for named connection profiles ([#1509](https://github.com/Canner/wren-engine/issues/1509)) ([b086576](https://github.com/Canner/wren-engine/commit/b086576fbc0ead4ce46af915403a5c7268eac525))
* **wren:** add standalone wren Python SDK package ([#1471](https://github.com/Canner/wren-engine/issues/1471)) ([41f3f21](https://github.com/Canner/wren-engine/commit/41f3f21f97aba6418b087c1d6437183fdd30f2b3))
* **wren:** CLI 0.2.0 — context management, profiles, strict mode & memory ([#1522](https://github.com/Canner/wren-engine/issues/1522)) ([fbec650](https://github.com/Canner/wren-engine/commit/fbec650d4e44a62a3ed7fa3a943c74af83d63402))
* **wren:** CTE-based SQL planning with per-model expansion ([#1479](https://github.com/Canner/wren-engine/issues/1479)) ([fca2b11](https://github.com/Canner/wren-engine/commit/fca2b11bb4d2d45d883803f75605f0b84571188f))
* **wren:** extend standalone CLI with MySQL support and auto-discovery ([#1476](https://github.com/Canner/wren-engine/issues/1476)) ([6a78c12](https://github.com/Canner/wren-engine/commit/6a78c1210e0bd36e34984f85ae7e240a70b5ef0f))
* **wren:** generate AGENTS.md during `wren context init` ([#1526](https://github.com/Canner/wren-engine/issues/1526)) ([40bf46f](https://github.com/Canner/wren-engine/commit/40bf46f636d38f39f01fc005583d71c1679a2507))
* **wren:** preserve SELECT * in CTE rewriter ([#1536](https://github.com/Canner/wren-engine/issues/1536)) ([ed03388](https://github.com/Canner/wren-engine/commit/ed03388f7534a4f85b85a4fd3b6fc8a36179425e))


### Bug Fixes

* **oracle:** replace ibis[oracle] with native oracledb cursor connector ([#1495](https://github.com/Canner/wren-engine/issues/1495)) ([2e3c1de](https://github.com/Canner/wren-engine/commit/2e3c1def9645dcab3e0105bfa7053e740d162f83))
* **wren:** address CodeRabbit review feedback ([9c46f55](https://github.com/Canner/wren-engine/commit/9c46f554d0e25ce1000be11a496718289092e81d))
* **wren:** fix CLI 0.2.0 docs — description placement, install extras, CLI flags ([#1523](https://github.com/Canner/wren-engine/issues/1523)) ([536988e](https://github.com/Canner/wren-engine/commit/536988edeb1055620e0204f25243cbc70ee25f8a))
* **wren:** suppress model-loading noise and improve memory CLI error message ([#1529](https://github.com/Canner/wren-engine/issues/1529)) ([bd20444](https://github.com/Canner/wren-engine/commit/bd204445d81805e3b54cb9f441177f06c5e45eb8))


### Dependencies

* **wren:** bump transitive deps for security patches ([53c16c4](https://github.com/Canner/wren-engine/commit/53c16c4a36eb7dbe1bb467c4cb05b0b64b6ec902))
