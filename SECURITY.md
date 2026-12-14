# Security policy

Stoplog is a security control: it decides which SQL an AI agent may run on a data warehouse. A bug that lets a query through that the policy should block, returns data that was not audited, or lets spend past a cap is a vulnerability, and we want to hear about it.

## Reporting a vulnerability

Please report privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability** ([direct link](https://github.com/kovallent/stoplog/security/advisories/new)). Do not open a public issue, pull request or discussion for a suspected vulnerability.

Include what you can of:

- the Stoplog version (`stoplog --version`) and adapter;
- the policy (or the relevant part) and the SQL or request;
- what Stoplog did, and what it should have done.

A bypass that you found with SQL alone, against the default policy, is the most valuable kind of report. You do not need a live warehouse: most guard bypasses reproduce with `stoplog demo`'s DuckDB database.

## What to expect

- We aim to acknowledge a report within 3 working days and to give a first assessment within 10.
- We fix confirmed bypasses before other work, add the case to the test corpus, and publish a GitHub security advisory with credit (unless you prefer not to be named) when the fix is released.
- Stoplog is pre-1.0. Fixes go into the latest release only.

## In scope

- Anything that makes Stoplog fail open: a write, a blocked table or column, a blocked function or an over-cap query that runs; a parse or estimate failure that does not block; rows returned without an audit record.
- Approval bypasses (self-approval, reuse, approval of different SQL).
- Budget or cap evasion.
- Authentication bypass on the streamable HTTP server.

## Out of scope

- Agents that reach the warehouse without going through Stoplog, and deployments where the agent can write Stoplog's own files. See [`docs/THREAT_MODEL.md`](docs/THREAT_MODEL.md) for the assumptions.
- Cost estimates that are only less precise than they could be. An estimate *below* the real cost where the docs say it is an upper bound is in scope.
- Denial of service by a client that already holds the HTTP token.

## Safe harbor

Test against your own warehouse accounts and data. We will not pursue good-faith research that follows this policy.
