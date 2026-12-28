---
sidebar_label: AtomCode
---

# Install Wren AI with AtomCode

AtomGit's open-source terminal coding agent. Uses the shared `.agents/skills/` directory.

## Prerequisites

- [AtomCode](https://atomcode.atomgit.com) installed and authenticated.

## Install Wren skills

```bash
npx skills add Canner/WrenAI --agent universal
```

The `universal` target installs into `.agents/skills/`, which AtomCode reads.

## Run onboarding

```bash
atomcode
```

Then ask:

```text
Use the /wren skill to install and set up Wren AI.
```

The skill walks the agent through environment checks, profile creation, project scaffolding, and a first query.

## Next step

- [Quickstart with sample data](../quickstart) — walk through `jaffle_shop` end-to-end. The guide uses Claude Code; with AtomCode, install the skill with the command above and run `atomcode` instead of `claude`.
- [Connect your data](/oss/guides/connect) — point Wren AI at a real database
