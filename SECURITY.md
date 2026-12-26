# Security

Please report a security problem privately, with **Report a vulnerability** on the
[Security tab](https://github.com/IsaakVervenne/agent-usage-stats/security) of this repository. Do not open an issue
for it. This is a project of one person, so an answer can take a week or two. Only the latest version gets fixes.

What the tool promises, and what would therefore be a security problem:

- It opens no connection to another computer.
- The page is served on `127.0.0.1` only, and a website you visit cannot read it.
- It does not store prompts, answers, command output or file contents.
- Secrets in command lines are removed before the command is stored. This works with patterns, so an unusual form can
  get through. Report one that does, with an invented value.

Known limits: every program and every user on the same computer can open the page while it runs, because it has no
login. The database is only readable for your own user account on Linux and macOS. On Windows it has the permissions of
your local app data folder.
