# Contributing

Suggestions and bug reports are welcome as [issues](https://github.com/IsaakVervenne/agent-usage-stats/issues). Pull
requests are not accepted for now: part of the code is shared with a private tool, and changes start there.

- **Bug:** say what you did, what you expected and what happened, with your operating system, Python version and
  T3 Code version. `agent-usage-stats collect --verbose` prints what each step did. That text can hold folder names, so
  read it before you post it.
- **Private data:** please never attach your database, transcripts or a screenshot of your own page. When it can be
  seen in the demo, a screenshot of the demo is enough.
- **Security problem:** see [SECURITY.md](SECURITY.md).

To run the checks yourself, with [uv](https://docs.astral.sh/uv/) for the linter:

```sh
python3 -m unittest discover -t . -s tests
uvx ruff@0.17.8 check .
uvx ruff@0.17.8 format --check .
```
