# agent-task-time

A local web page that shows what your coding agents did: how long each task took and what that time went to, tokens,
cost at API prices, and which project filled your usage limits. It reads the files that [T3 Code](https://github.com/pingdotgg/t3code),
Claude Code and Codex already keep on your computer. It is for people who run several agents in T3 Code and want to know
why a task took four hours.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/tasks-dark.png">
  <img src="docs/tasks-light.png" alt="The Tasks view: every task with its time, a bar that splits the time into model, shell, tests, tools and waiting, and its tokens and cost">
</picture>

The screenshots show the demo, which has only invented data.

## Is this the tool for you?

T3 Code records when each run was asked for, started and ended, how long each command took, and which thread started a
subagent. This tool turns those records into time per task. Without T3 Code you only get tokens and cost, and other tools
do that better:

| You want | Look at |
|---|---|
| Tokens, cost and limits inside T3 Code, also of other agents and other computers | The **Usage** page of T3 Code itself |
| Reports in the terminal, for about 20 agents | [ccusage](https://github.com/ccusage/ccusage) |
| Cost per project and per kind of work, spending caps, desktop apps, for about 40 agents | [CodeBurn](https://github.com/getagentseal/codeburn) |
| To search and read old sessions, with their usage | [agentsview](https://github.com/kenn-io/agentsview) |
| Time per task in T3 Code, how much of it was tests or waiting, and each project's share of a limit | This tool |

These tools have far more users and maintenance than this one. The comparison was made on 26 December 2026.

## Try it

You need Python 3.10 or newer, and nothing else. The demo makes invented data in a temporary folder and reads nothing of
yours:

```sh
git clone https://github.com/IsaakVervenne/agent-task-time
cd agent-task-time
python3 -m agent_task_time demo --open
```

On Windows, write `py` instead of `python3`.

## Use it

```sh
python3 -m agent_task_time --open
```

This reads your files, shows the page on <http://127.0.0.1:8790/> and reads what is new every 15 minutes, until you press
Ctrl+C. The first time takes from a few seconds to several minutes, depending on how much history you have.

To have the command `agent-task-time` everywhere, install it with [uv](https://docs.astral.sh/uv/) or
[pipx](https://pipx.pypa.io/):

```sh
uv tool install git+https://github.com/IsaakVervenne/agent-task-time
pipx install git+https://github.com/IsaakVervenne/agent-task-time
```

`agent-task-time collect` reads once without a page, for cron or the Task Scheduler. T3 Code erases the records of a
thread that you delete, and Claude Code removes transcripts after 30 days by default. What this tool read before that
stays in its own database, so run it regularly if you want a long history.

## What the page shows

**Overview** has the totals, the days, the projects and the models, and splits the agent time and the cost into parts.

**Tasks** lists every task: a main thread with all its subagents. *Task time* counts the time in which the main thread ran
or waited for its own work, or a subagent ran. Parallel work inside a task counts once, and your own pauses do not count. *Agent
time* adds up all agents. The totals on the Overview and per project add up the tasks, so two tasks that ran at the same
time both count in full.

**Limits** divides each 5-hour and weekly limit over the projects. This is an estimate: when the percentage rises, the rise
goes to the requests made since the previous rise, by their cost. A rise without any request on this computer is shown
as such.

**Findings** ranks what you could change, such as long contexts, context that was cached again after a pause, or subagents
that ran one after the other. Each one gives its evidence, how sure it is, and the most it could save.

![The Overview: totals, agent time and cost per day, and where the time went](docs/overview.png)

## What it reads and stores

| Reads | For |
|---|---|
| `~/.t3/userdata/statev2.sqlite` | Runs, steps, subagents and projects of T3 Code |
| `~/.t3/caches/*.json` | The last limit readings that T3 Code made |
| `~/.t3/userdata/usage-model-rates.json` | Prices, when newer than the ones in this package |
| `~/.claude*/projects/` | Tokens of Claude Code |
| `~/.codex/sessions/`, `~/.codex/archived_sessions/`, `~/.t3/userdata/usage/codex-samples/` | Tokens and limits of Codex |
| The System event log, on Windows only | When the computer slept |

It also runs `git remote get-url origin` in your project folders, to see which folders are the same project.

**It sends nothing.** The program opens no connection to another computer, and the page only loads its own files. A test
runs the whole collection and fails when Python opens a connection.

**It stores** its results in one SQLite file: times, token counts, project folders, thread titles, branches, pull request
links, paths of changed files, and command lines of at most 500 characters. Secrets in a command line are removed first.
That works with patterns, so it can miss an unusual one. Prompts, answers, command output and file contents are not
copied, but two things can repeat a few words of them: a thread title, and a short text inside a command, such as a
commit message.

A command that names an agent, such as `codex exec …` or `ssh host claude -p …`, can hold a prompt. After the name of the
agent, only the names of options and a known subcommand such as `exec` are kept. In the rest of that command line, quoted
texts, values after `=` and what `echo` prints are dropped; other words stay. `tmux`, `screen` and `zellij` are treated
like an agent, because they can type into one. The names are a
[list in the code](agent_task_time/redact.py) (`_PROMPT_TOOLS`): a prompt for an agent that is not on it, or that a script
of yours starts under another name, is kept like any other text in a command. When a new version removes more, its first
run also cleans the commands and titles that were stored before.

The file is in:

- Linux: `~/.local/share/agent-task-time/`
- macOS: `~/Library/Application Support/agent-task-time/`
- Windows: `%LOCALAPPDATA%\agent-task-time\`

Delete that folder to remove everything. There is no automatic clean-up yet, so the file grows with your history.

**Only this computer can open the page.** It is served on `127.0.0.1`, and requests under another host name are refused,
so a website cannot reach it through your browser. There is no login: other users of the same computer can open the page
while it runs.

**It does not write in the folders of your agents**, with one exception that SQLite causes: when T3 Code is not running,
reading its database can leave two small helper files next to it (`statev2.sqlite-shm` and `-wal`). T3 Code uses files
with the same names itself.

## Settings

No settings are needed. To change something, put a `settings.json` in the folder of the database. Every key is optional:

```json
{
  "account_names": { "claudeAgent": "Work", "~/.claude-private": "Private" },
  "projects": { "~/code/old-name": "new-name" },
  "t3_dir": "~/.t3",
  "claude_dirs": ["~/.claude"],
  "codex_dirs": ["~/.codex"]
}
```

`account_names` takes the id of a provider instance in T3 Code or a config folder. `projects` puts a folder, with
everything below it, in the project you name. Without these settings, the folder in the environment variable
`CLAUDE_CONFIG_DIR` is read besides `~/.claude*`, and the one in `CODEX_HOME` instead of `~/.codex`. `--port`,
`--data-dir` and `--verbose` are explained by `--help`.

## Limits of the numbers

- **T3 Code's database has no documented format** and changes often. Before each reading the tool checks the tables, keys
  and values that it needs. When something differs, it stops reading T3 Code, keeps what it had and says so at the top of
  the page. It was tested up to database migration 187, of 26 December 2026.
- **Cost** is what the tokens would cost at API list prices, not what a subscription charges you. A model without a known
  price, and requests in a fast mode, count as tokens only. The page says how many there are.
- **Tokens** come from Claude Code and Codex only. Of other agents in T3 Code you see the time. Rollouts that Codex has
  compressed (`.jsonl.zst`) are skipped, because older Python versions cannot read them.
- **Another format of the transcripts.** When a request in them has no usable token counts, the page says how many lines
  that were and that the numbers may be too low. It looks for the names of the counts it knows. It cannot notice a
  renamed cache count, or a format in which nothing looks like a request any more.
- **A run that is still going** is not counted yet. Its time appears when it ends.
- **Sleep** of the computer is only known on Windows. On Linux and macOS, a run that was open while the computer slept
  looks longer than it was.
- **One computer.** The page does not combine several.
- **Limit history** depends on how often the tool runs, because T3 Code only keeps its last reading.

The tests pass on Linux, Windows and macOS with Python 3.10 and 3.14. The tool has read real data on Linux only, so a report
from Windows or macOS is welcome.

## How it was built

This is a small version of a private tool that I use for my own agents. AI coding agents wrote most of the code. I
decided what it should do and reviewed the results. [docs/design.md](docs/design.md) explains what was left out and why.

The prices come from [LiteLLM](https://github.com/BerriAI/litellm), see [THIRD_PARTY.md](THIRD_PARTY.md). The code is
published under the [MIT licence](LICENSE). Bugs and ideas are welcome as issues, see [CONTRIBUTING.md](CONTRIBUTING.md).
