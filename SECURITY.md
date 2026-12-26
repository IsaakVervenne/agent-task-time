# Security

Please report a security problem privately, with **Report a vulnerability** on the
[Security tab](https://github.com/IsaakVervenne/agent-task-time/security) of this repository. Do not open an issue
for it. This is a project of one person, so an answer can take a week or two. Only the latest version gets fixes.

What the tool promises, and what would therefore be a security problem:

- It opens no connection to another computer.
- The page is served on `127.0.0.1` only, and a website you visit cannot read it.
- It does not copy prompts, answers, command output or file contents. A thread title or a short text inside a command,
  such as a commit message, can repeat a few words of them.
- Secrets in command lines are removed before the command is stored, and so are the prompts of the agents it knows. This
  works with patterns, so an unusual form can get through. Report one that does, with an invented value.

Known limits: every program and every user on the same computer can open the page while it runs, because it has no
login. The database is only readable for your own user account on Linux and macOS. On Windows it has the permissions of
your local app data folder.
