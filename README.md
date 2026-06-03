# congress-mcp

Python MCP server. Extracted from the `whitehouse-rke2` monorepo — the
Kubernetes manifests remain there and deploy the image this repo builds.

Image: `ghcr.io/robertdwhite/congress-mcp` (multi-arch amd64+arm64, built by CI on
push to `main`). The GitOps repo pins a specific digest.

## High-value tools

- `trade_dossier(trade_id)`: one-call research dossier with provenance, member profile,
  ticker context, price bars, SEC events, policy context, and a transparent conflict score.
- `conflict_score(trade_id)`: compact 0-100 context/conflict score with reasons.
- `unusual_activity(...)`: ranks recent trades by signals, size, conviction, first-observed
  ticker activity, and member-size outliers.
- `alert_candidates(...)`: proposes notification-worthy trades without persisting alert rules.
- `ticker_research_brief(symbol)`: ticker-level congressional trading, SEC, policy, price,
  and unusual-trade context.
- `policy_event_search(...)`: Congress.gov context with event-type filters such as
  `member_house_vote`, `house_vote`, `hearing`, `committee_meeting`, `bill`, and `amendment`.

All outputs are informational context only, not investment advice or evidence of causality.
