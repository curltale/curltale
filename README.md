<h1 align="center">
  <picture>
    <source media="(max-width: 600px)" srcset="docs/images/banner-phone.webp">
    <img src="docs/images/banner.webp" alt="Curltale AI: give AI agents your business context">
  </picture>
</h1>

<p align="center">
  Curltale holds what your data means and what your documents say.<br>
  Your agents ask it first, and answer with proof.
</p>

<p align="center">
  <a href="https://curltale.com">Website</a> &nbsp;&nbsp;
  <a href="https://kb.curltale.com">Documentation</a> &nbsp;&nbsp;
  <a href="#quick-start">Quick start</a> &nbsp;&nbsp;
  <a href="#try-it-without-installing">Try it without installing</a> &nbsp;&nbsp;
  <a href="https://curltale.com/blog/">Blog</a>
</p>

## Your AI knows SQL. Does it know what "active customer" means?

It can read your tables. It can't see which status counts as active, which join doubles a total, or that the refund policy changed last week. That is spread over databases, documents and people's heads, so it guesses.

Curltale is the open-source context layer that puts it in one place: an **ontology** of what your data means and a **knowledge base** of verified facts. Agents query both through one MCP server, and people can check every answer.

<picture>
  <source media="(prefers-reduced-motion: reduce) and (max-width: 600px)" srcset="docs/images/answer-phone-still.webp">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/images/answer-still.webp">
  <source media="(max-width: 600px)" srcset="docs/images/answer-phone.webp">
  <img src="docs/images/answer.webp" alt="Which active customers with an overdue invoice qualify for a payment extension? The ontology says what active means, the policy gives the conditions, one read-only query finds the customers: four qualify. Open billing disputes still need a check, because they are not in the data.">
</picture>

<sub>A question our demo answered, shortened. Company names and data are made up.</sub>

## Quick start

You need Docker with Compose v2 and about 2 GB of memory for the app.

```sh
git clone https://github.com/curltale/curltale.git
cd curltale
cp docker-compose.example.yml docker-compose.yml
cp .env.example .env          # fill in the REQUIRED values
docker compose up -d          # the first start builds the image
```

Open `http://localhost:8080` and follow [Your first hour](https://kb.curltale.com/start/first-hour/). No database at hand? Load the [sample ontology](https://kb.curltale.com/downloads/curltale-sample-model.xlsx) and let Curltale generate demo data for it.

Alfred, the built-in assistant, and the writing and checking of documents need an AI model: any OpenAI-compatible one, hosted or your own.

## Try it without installing

Our documentation runs on Curltale. Connect your agent to it, with no account:

```sh
claude mcp add --transport http curltale-docs https://mcp.curltale.com/mcp \
  --header "Authorization: Bearer <public-token>"
```

Copy the command with the current token from [this page](https://kb.curltale.com/agents/docs-mcp/), then ask: *What happens when two documents disagree?*

## How it works

### Say what your data means

Describe a customer, an invoice or an open order once, from a spreadsheet or from your own database. Your agent then knows which customers count as active, how tables join, and which columns are off limits.

<picture>
  <source media="(max-width: 600px)" srcset="docs/images/definition-phone.webp">
  <img src="docs/images/definition.webp" alt="The Customer entity: what it is, its key, its other names and what not to confuse it with">
</picture>

### Turn documents into facts

Add your policies and procedures. Curltale writes a clear page for each subject and checks it against the original. Every fact keeps the exact sentence it came from, right beside it.

<picture>
  <source media="(max-width: 600px)" srcset="docs/images/facts-phone.webp">
  <img src="docs/images/facts.webp" alt="A page about payment extensions, with one of its facts and the exact quote beside it">
</picture>

### Stay current

A new price list arrives. Curltale finds the pages that still show the old price and corrects them. When it is not sure, it shows you both versions and waits for your decision.

<picture>
  <source media="(max-width: 600px)" srcset="docs/images/change-phone.webp">
  <img src="docs/images/change.webp" alt="The same page twice: published now with a basic service at 64 EUR, and as it would become, at 71 EUR from 19 January 2026">
</picture>

### See how it all connects

Customers, invoices and complaints are linked, and so are the documents about them. That is how a rule written in a policy can be applied to your real data.

<p align="center"><img src="docs/images/graph.webp" width="640" alt="A graph of business entities, such as customer, subscription, invoice and payment, and the links between them"></p>

## Connect your agent

Create a token in **Users & access > Tokens & MCP**, then, for example with Claude Code:

```sh
claude mcp add --transport http curltale https://<your-host>/mcp \
  --header "Authorization: Bearer <token>"
```

Any MCP client that supports streamable HTTP and a bearer header works the same way. Agents get [eighteen read-only tools](https://kb.curltale.com/agents/tools/).

## How it fits together

<p>
  <picture>
    <source media="(max-width: 600px)" srcset="docs/images/layers-phone.webp">
    <img src="docs/images/layers.webp" alt="Documents and data at the base, the context layer in the middle, AI agents and people on top">
  </picture>
</p>

- **Your data stays put.** PostgreSQL, MySQL, MariaDB, ClickHouse, SQLite and DuckDB are read on demand and never changed.
- **You run it.** Two containers to start, on your own servers. Embeddings are computed locally by default.
- **Everyone sees only their part.** Access is set column by column for data and collection by collection for documents.

More in [Concepts](https://kb.curltale.com/start/concepts/) and [Operations and security](https://kb.curltale.com/admin/operations/). What it doesn't do yet is in [Limits](https://kb.curltale.com/reference/limits/).

## Documentation

| You want to | Read |
|---|---|
| Describe your data | [The ontology](https://kb.curltale.com/ontology/model/) |
| Add documents | [The knowledge base](https://kb.curltale.com/library/overview/) |
| Compare it with other tools | [How it compares](https://kb.curltale.com/start/compare/) |
| Decide if it fits your organisation | [Adopting Curltale AI](https://kb.curltale.com/start/adopting/) |
| Fix a problem | [Troubleshooting](https://kb.curltale.com/help/troubleshooting/) |

## Contributing

Issues and pull requests are welcome: start with [CONTRIBUTING.md](CONTRIBUTING.md), which also has the development setup. The [roadmap](docs/roadmap.md) says where we are going, and [SECURITY.md](SECURITY.md) how to report a vulnerability.

## Licence

MIT. See [LICENSE](LICENSE). And [why a seahorse?](https://curltale.com/about/)
