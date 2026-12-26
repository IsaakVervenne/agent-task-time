import unittest

from agent_task_time.redact import MAX_COMMAND, clean_stored, redact_tokens, sanitize_command

# Synthetic values, built so that no scanner takes this file for a leak.
HEX = "0123456789abcdef" * 3
OPAQUE = "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z"
SECRET = "hunter2" + "Zz"


class RedactTest(unittest.TestCase):
    def clean(self, command, *hidden):
        result = sanitize_command(command)
        for text in hidden:
            self.assertNotIn(text, result.text)
            self.assertNotIn(text, result.programs)
        return result

    def test_secret_values_are_removed(self):
        for command in (
            f"API_KEY={SECRET} node run.js",
            f"export DB_PASSWORD='{SECRET} and more'",
            f'TOKEN="{SECRET}"tail node x',
            f"tool --password {SECRET} --verbose",
            f"tool --password={SECRET}",
            f"tool --auth-token '{SECRET}'",
            f"mysql -u root -p{SECRET} db",
            f"mongosh --port 27017 -u me -p {SECRET}",
            f"curl -s 'http://h/a|b' -u me:{SECRET} http://h",
            f"curl -H 'Authorization: Bearer {SECRET}' http://h",
            f"curl -H 'x-api-key: {SECRET}' http://h",
            f'curl -H "Cookie: a=1; session={SECRET}" http://h',
            f"git clone https://me:{SECRET}@example.com/a/b.git",
            f"git clone https://{SECRET}@example.com/a/b.git",
            f"curl 'http://h/?a=1&access_token={SECRET}&b=2'",
            f"""curl -d '{{"password": "{SECRET}"}}' http://h""",
            f'curl -d "{{\\"password\\":\\"{SECRET}\\"}}" http://h',
            f"ssh host 'mysql -p{SECRET} db'",
            f"ssh host 'PASSWORD={SECRET} ./run'",
            f"echo {SECRET} | docker login --password-stdin",
            f"sshpass -p {SECRET} ssh host",
            f"echo {SECRET} | sudo -S true",
            f"redis-cli -a {SECRET} ping",
            f"openssl enc -pass pass:{SECRET} -in a",
            f"curl -su me:{SECRET} http://h",
            f"curl -fsSLu me:{SECRET} -b a={SECRET} http://h",
            f"curl -XPUT -u me:{SECRET} http://h",
            f"curl --cookie {SECRET} --user me:{SECRET} http://h",
            f"ssh host 'curl -sSu me:{SECRET} http://h'",
            f"gh secret set X --body {SECRET}",
            f"echo {SECRET} | gh secret set X",
            f"fly secrets set A={SECRET}",
            f"twine upload -u me -p {SECRET} dist/x",
            f"sqlcmd -S h -U sa -P {SECRET}",
            f"ldapsearch -x -w {SECRET} -b dc=x",
            f"aws configure set aws_secret_access_key {SECRET}",
            f"npm config set //registry.example/:_authToken {SECRET}",
            f"DB_PW={SECRET} ./run",
            f"export SMTP_PSWD={SECRET}",
            f"openssl enc -aes256 -k {SECRET} -in a",
            f"ssh-keygen -t ed25519 -N {SECRET} -f k",
            f"vault login {SECRET}",
            f"vault kv put secret/a x={SECRET}",
            f"bw unlock {SECRET}",
            f"heroku config:set X={SECRET}",
            f"curl -d a=b https://hooks.slack.com/services/T0/B0/{SECRET}",
            f"curl https://discord.com/api/webhooks/123/{SECRET}",
            f"curl 'https://example.webhook.office.com/webhookb2/{SECRET}/IncomingWebhook/1'",
            f"curl https://api.telegram.org/bot123:{SECRET}/getMe",
        ):
            with self.subTest(command=command):
                self.clean(command, SECRET)

    def test_token_shapes_are_removed_without_a_name(self):
        for token in (
            "ghp_" + OPAQUE,
            "github_pat_" + OPAQUE,
            "sk-" + OPAQUE,
            "AKIA" + "ABCDEFGH12345678",
            HEX,
            OPAQUE,
        ):
            with self.subTest(token=token):
                self.assertEqual(sanitize_command(f"tool {token} x").text, "tool <redacted> x")
                self.assertNotIn(token, redact_tokens(f"Look at {token}"))

    def test_a_token_is_redacted_before_the_text_is_cut(self):
        padding = "a " * ((MAX_COMMAND - 10) // 2)
        result = self.clean(f"echo {padding}ghp_{OPAQUE}", "ghp_", OPAQUE[:6])
        self.assertEqual(result.form, "truncated")
        self.assertEqual(len(result.text), MAX_COMMAND)

    def test_ordinary_commands_stay_as_they_are(self):
        for command in (
            "git log --oneline -10 | head -5",
            "cd /home/me/.t3/worktrees/project/t3-0a1b2c3d && uv run pytest tests/test_api.py -x 2>&1 | tail -20",
            "rg -n 'class Foo' src > /tmp/out.txt",
            "mkdir -p a/b && cp -p x y",
            "docker run -p 80:80 nginx",
            "ls 12345678-1234-1234-1234-123456789abc",
            "upward=3 httpwait=4 tool --npwd2x",
            "cat ~/.claude/notes.md && npm test -- tests/claude/a.test.ts",
        ):
            with self.subTest(command=command):
                self.assertEqual(sanitize_command(command)[:2], (command, "full"))
        self.assertEqual(redact_tokens("Fix auth: login page"), "Fix auth: login page")

    def test_heredocs_scripts_and_prompts(self):
        prompt = "You are the reviewer. Read the plan and report every problem you find"
        result = self.clean(f"cat > brief.md <<'EOF'\n{prompt}\nTOKEN={SECRET}\nEOF", prompt[:20], SECRET)
        self.assertEqual(result.text, "cat > brief.md <heredoc 2 lines>")
        result = self.clean(f"git commit -m \"$(cat <<'EOF'\nfix: x\n\n{prompt}\nEOF\n)\" && git push", prompt[:20])
        self.assertEqual(result[:3], ('git commit -m "$(cat <heredoc 3 lines>)" && git push', "full", "git cat"))
        self.assertEqual(sanitize_command(f"python3 -c '{'x = 1; ' * 20}'").text, "python3 -c <script 140 chars>")
        self.assertEqual(sanitize_command("python3 -c 'print(1)'").text, "python3 -c 'print(1)'")
        self.clean(f"claude -p '{prompt}'", "reviewer")
        self.clean(f"echo 'short {prompt[:30]}' | claude -p", "reviewer")
        self.clean(f'gh issue comment 5 --body "{prompt} {prompt}"', "reviewer")
        self.clean(f"ls # {prompt}", "reviewer")

    def test_the_arguments_of_a_prompt_tool_are_dropped(self):
        for command, text in (
            ("codex exec -m x read the letter > out && ls", "codex exec -m <text> > <text> && ls"),
            ("aider --message 'the letter' a.py", "aider --message <text>"),
            ("claude -p --model=x the letter | jq .y", "claude -p --model=<text> <text> | jq .y"),
            ("timeout 60 codex review letter", "timeout 60 codex review <text>"),
            ("npx @openai/codex@latest exec letter", "npx @openai/codex@latest exec <text>"),
            ("echo the letter | claude -p", "echo <text> | claude -p"),
            ("LETTER=letter claude", "LETTER=<text> claude"),
            ("ssh host claude -p 'the letter'", "ssh host claude -p <text>"),
            ("ssh host \"cd x && claude -p 'a letter'\" letter", "ssh host <text>"),
            ("docker exec -e A=letter dev codex exec 'a letter'", "docker exec -e A=<text> dev codex exec <text>"),
            ("docker run --env=A=letter x claude letter", "docker run --env=<text> x claude <text>"),
            ("tmux new -d \"claude -p 'letter'\"", "tmux new -d <text>"),
            ("tmux send-keys -t x 'letter' Enter", "tmux send-keys -t <text>"),
            ("script -c \"claude 'letter'\"", "script -c <text>"),
            ("watch claude -p letter", "watch claude -p <text>"),
            ("parallel claude -p ::: 'letter' b", "parallel claude -p <text>"),
            ("while true; do claude -p letter; done", "while true; do claude -p <text>; done"),
            ("cat <<< letter | claude", "cat <<< <text> | claude"),
            ("jq '.letter' a | claude.exe -p letter", "jq <text 7 chars> a | claude.exe -p <text>"),
            ("cat $(claude letter)", "cat <text>"),
            ("A=claude; $A -p letter", "A=<text>; $A -p <text>"),
            ("git commit -m 'a letter for claude' && npm test", "git commit -m <text> && npm test"),
            ("npx vitest run claude.test.ts", "npx vitest run claude.test.ts"),
            ("grep claude README.md", "grep claude README.md"),
        ):
            with self.subTest(command=command):
                self.assertEqual(sanitize_command(command).text, text)

    def test_a_stored_command_gets_the_rules_of_now(self):
        for stored, programs, text in (
            ("ssh host claude -p 'the letter'", "ssh", "ssh host claude -p <text>"),
            (f"DB_PW={SECRET} ./run", "run", "DB_PW=<redacted> ./run"),
            # What was good stays the same, with the marks and also when the text was cut in the middle of a quote.
            ("codex exec -m <text> > <text> && ls", "codex ls", "codex exec -m <text> > <text> && ls"),
            ("API_KEY=<redacted> python3 -c <script 140 chars>", "python3", None),
            ('git commit -m "$(cat <heredoc 3 lines>)" && git push', "git cat", None),
            ("npm test -- 'a", "npm", None),
        ):
            with self.subTest(stored=stored):
                self.assertEqual(clean_stored(stored, programs), text or stored)
        self.assertIsNone(clean_stored("ssh host 'claude -p the letter", "ssh"))
        self.assertIsNone(clean_stored(f"vault login {SECRET}", "vault"))

    def test_what_cannot_be_read_keeps_only_the_program(self):
        self.assertEqual(sanitize_command("echo 'open").text, "echo")
        self.assertEqual(sanitize_command("cat <<EOF\nno end")[:3], ("cat", "program", "cat"))
        self.assertEqual(sanitize_command(f"X={SECRET} 'open").text, "?")
        result = sanitize_command(f"cd /x\nnpm test -- {SECRET}\n")
        self.assertEqual(result[:3], ("cd", "program", "cd npm"))
        self.assertEqual(sanitize_command("")[:3], ("", "full", ""))

    def test_programs(self):
        for command, programs, timeout_s in (
            ("cd /x && example-remote test | tail -5", "cd example-remote tail", None),
            ("timeout 590 bash -c 'until test -f done; do sleep 5; done'", "timeout bash until test sleep", 590),
            ("timeout -k 5 10m nice -n 19 ./run.sh", "timeout nice run.sh", 600),
            ("A=1 B=$(git rev-parse HEAD) env C=2 node x.js", "git env node", None),
            ("for i in 1 2; do curl -s h; sleep 3; done", "for curl sleep", None),
            ("while ! grep -q ok log; do sleep 2; done", "while grep sleep", None),
            ("/bin/bash -lc \"rg -n 'a' . | head\"", "bash rg head", None),
            ("echo 'example-remote test'; echo sleep", "echo", None),
            ("x=`date` && (cd a; ls) 2>/dev/null", "date cd ls", None),
            ("diff <(sort a) <(uniq b)", "diff sort uniq", None),
            ('echo "it\'s $(hostname)"', "echo hostname", None),
            ('rg "<(div|p)>" $((n + 2))', "rg", None),
            ("$TOOL/bin/thing --x", "thing", None),
            ("sudo -u me systemctl status", "sudo systemctl", None),
        ):
            with self.subTest(command=command):
                result = sanitize_command(command)
                self.assertEqual(
                    (sorted(result.programs.split()), result.timeout_s), (sorted(programs.split()), timeout_s)
                )

    def test_hostile_input_ends(self):
        for command in ("(" * 5000, "$(" * 5000, "a-key" * 5000, "'" + '"$(' * 3000, "\\", "`", "$'"):
            sanitize_command(command)


if __name__ == "__main__":
    unittest.main()
