# Changelog

## [0.2.4](https://github.com/Canner/WrenAI/compare/wren-langchain-v0.2.3...wren-langchain-v0.2.4) (2026-12-18)


### Bug Fixes

* **langchain:** keep tool envelopes JSON-serializable for date and decimal rows ([#2816](https://github.com/Canner/WrenAI/issues/2816)) ([0612c3e](https://github.com/Canner/WrenAI/commit/0612c3e737f738458acf2a90bad4b3a8ceb3879f))
* **sdk:** include v5 business rules in agent prompts ([#2835](https://github.com/Canner/WrenAI/issues/2835)) ([5476670](https://github.com/Canner/WrenAI/commit/54766705472b5bcd3380d705bd88dff2659aefaf))
* **sdk:** resolve each project's .env secrets per toolkit ([#2840](https://github.com/Canner/WrenAI/issues/2840)) ([75035ad](https://github.com/Canner/WrenAI/commit/75035ad1588e7d9170e7939c61dfbac4e069a9a9))
* **sdk:** synchronize cold connector initialization ([#2820](https://github.com/Canner/WrenAI/issues/2820)) ([548eee3](https://github.com/Canner/WrenAI/commit/548eee3e864b11e7f11eee15ae82be178a295f22))


### Documentation

* **sdk:** document per-project .env resolution and tighten its test ([#2865](https://github.com/Canner/WrenAI/issues/2865)) ([68254e4](https://github.com/Canner/WrenAI/commit/68254e4eeb51c0c2d3a01b2e7e29afd92d64ddff))
* **sdk:** list the OpenAI package for the LangChain examples ([#2937](https://github.com/Canner/WrenAI/issues/2937)) ([ec8a7b9](https://github.com/Canner/WrenAI/commit/ec8a7b9bcafb3045061ba5574ee9f74b0cce14ea))

## [0.2.3](https://github.com/Canner/WrenAI/compare/wren-langchain-v0.2.2...wren-langchain-v0.2.3) (2026-10-19)


### Bug Fixes

* **sdk:** read project artifacts as UTF-8 ([#2764](https://github.com/Canner/WrenAI/issues/2764)) ([87b438a](https://github.com/Canner/WrenAI/commit/87b438a00af25a84e2c229538cae6cd0e58d5295))

## [0.2.2](https://github.com/Canner/WrenAI/compare/wren-langchain-v0.2.1...wren-langchain-v0.2.2) (2026-09-02)


### Bug Fixes

* **langchain:** forward session properties to the engine ([#2692](https://github.com/Canner/WrenAI/issues/2692)) ([a9bff62](https://github.com/Canner/WrenAI/commit/a9bff625f87433d69b026222612a156e0de8dc2d))

## [0.2.1](https://github.com/Canner/WrenAI/compare/wren-langchain-v0.2.0...wren-langchain-v0.2.1) (2026-07-29)


### Bug Fixes

* finish wren-engine → wrenai rename cleanup ([#2425](https://github.com/Canner/WrenAI/issues/2425)) ([0733d37](https://github.com/Canner/WrenAI/commit/0733d379e15f041235bd7ff7449ecc421834a7f4))
* **langchain:** coerce None in format_store_content ([#2524](https://github.com/Canner/WrenAI/issues/2524)) ([cfab2bd](https://github.com/Canner/WrenAI/commit/cfab2bd944a7d91fe6267d18d76710c8cef0dac2))
* **langchain:** skip non-dict rows in format helpers ([#2521](https://github.com/Canner/WrenAI/issues/2521)) ([aca6eda](https://github.com/Canner/WrenAI/commit/aca6eda1131980d2e29d66ac5de3313e93b66685))


### Dependencies

* **sdk:** raise the wrenai floor to 0.13.1 ([#2610](https://github.com/Canner/WrenAI/issues/2610)) ([3615a8d](https://github.com/Canner/WrenAI/commit/3615a8d734fd8a7e2aace050492d4a9f875a80b2))

## [0.2.0](https://github.com/Canner/WrenAI/compare/wren-langchain-v0.1.0...wren-langchain-v0.2.0) (2026-05-14)


### Features

* **sdk:** add wren-langchain package for langchain/langgraph integration ([#2247](https://github.com/Canner/WrenAI/issues/2247)) ([f2c3b2d](https://github.com/Canner/WrenAI/commit/f2c3b2d834235e085d28e8726b81fd089028f5fd))
