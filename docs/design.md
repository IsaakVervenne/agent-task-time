# Design note: scope of the first public version

Written before the code, on 26 December 2026. It records what this version contains, what it leaves out, and why.

## Starting point

The project began as a private tool on the author's own machines. That tool collects token use, cost, usage limits,
time per task, remote test runs, CI timing and host load from several computers, and serves them on a page inside a
private network. About half of its code depends on that setup: test wrappers, host samplers, a self-hosted CI runner,
ssh transfers between computers, and systemd units.

## Who can use it

| Reader | What is on their disk | What this tool can tell them |
|---|---|---|
| Uses T3 Code on one computer | T3 Code's database, and the transcripts of the agents it runs | Time per task and what it went to, tokens, cost, limits per project, findings |
| Uses only Claude Code or Codex | Transcripts | Tokens and cost per project and session, findings about context and cache |

T3 Code records when each run was requested, started and ended, what each command did, and which thread started a
subagent. A transcript has the requests and their tokens. The time model needs the T3 Code records, so it is the reason
to use this tool, and T3 Code users are its main audience.

For only Claude Code or Codex, established tools do more. They support more agents and get more maintenance. This tool
still works there, because token counting does not need T3 Code. The README says which tool fits better.

## In this version

- **Sources:** T3 Code's database and its cached limit readings, Claude Code transcripts, Codex rollouts.
- **Page:** one local page with an overview, tasks, limits and findings, for today, 7, 30 or 90 days and per project.
- **Demo:** invented source files that go through the same collector as real ones. The demo is therefore also the
  end-to-end test, and all screenshots come from it.
- **Running:** one command that collects, serves the page on `127.0.0.1` and collects again every 15 minutes.
  T3 Code erases the records of a deleted thread, and Claude Code removes old transcripts, so what was read is kept in
  this tool's own database.

## Left out

| Left out | Reason |
|---|---|
| Remote test runs, host load, power and heat | They need wrappers and samplers that exist only on the author's machines |
| CI timing | It has to call the GitHub API. Without it the tool makes no network connection at all, which is easy to check |
| Several computers in one page | It needs ssh access and a transfer format. One computer covers the first use |
| Live limit readings | They need the login of each account. This version only reads what T3 Code and Codex already wrote to disk |
| Limit forecasts | They need frequent readings. The readings here are only as frequent as the tool runs |
| Tokens of agents other than Claude Code and Codex | Each has its own format. Their time in T3 Code is counted, and the page says that their tokens are missing |

## Decisions

**Standard library only.** The tool reads private data, so a short list of things to trust matters. There is nothing to
install besides Python 3.10 or newer.

**Prices in the package.** Without a network connection the price table has to come with the tool: an excerpt of
LiteLLM's table with its date. When T3 Code has a newer copy of that table on disk, that copy is used. A model without
a price stays unpriced and is shown as such.

**Unknown T3 Code versions.** T3 Code's database has no documented format and changes often: its migration number goes
up several times in a week. Refusing every unknown number would make the tool useless within days. Before each read the
tool therefore checks the tables, columns, indexes, JSON keys and values that it uses. When one differs, it stops
reading T3 Code, keeps what it had, and the page says so at the top. When the check passes on a migration number newer
than the last one tested, the page says that too.

**Localhost.** The server binds to `127.0.0.1` and has no option for another address. It also refuses requests with
another host name, so that a website cannot reach the page through DNS rebinding.

**Shared core.** The readers, the time model, attribution and redaction are the same files as in the private tool, copied
by a script there. The command line, the page, the findings and the demo belong to this repository.
