"""Make command text safe to store. Every writer of text uses this module, before it truncates.

sanitize_command() keeps a command readable but drops what may hold a secret or a prompt: secret values, heredoc
bodies, inline scripts and long quoted text. When the command cannot be read safely it keeps only the program name.
Either way it also returns the programs the command runs, taken from the whole command, so a later step can still
classify a command whose text was dropped.

The rules lean towards removing too much. This is not a shell parser; what it does not understand is dropped.

After a change that removes more, raise RULES: t3db.py then cleans the commands that it stored before.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from typing import NamedTuple

RULES = 2
MAX_COMMAND = 500
MAX_PROGRAMS = 30
# A longer quoted argument is a script, a message or a prompt, not something a statistic needs.
MAX_QUOTED = 80
MAX_WORD = 300
# The patterns below are slow on very long text, and only the first MAX_COMMAND characters are kept anyway. The text is
# cut between words, so this cut never leaves half a secret behind.
MAX_REDACTED = 4000
REDACTED = "<redacted>"
DROPPED = "<text>"

_SECRET_WORD = r"(?:key|secret|pass|pwd|pswd|token|auth|credential|(?<![a-z])pw|pw(?![a-z]))"
_SHELL_WORD = r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|\\.|[^\s"'\\])+"""

# Order matters: the specific shapes first, then names that announce a secret.
_TOKEN_RULES = [
    (re.compile(r"://[^\s/@\"']*@"), f"://{REDACTED}@"),
    (re.compile(r"://[^\s/@:\"']*:[^\s@\"']*@"), f"://{REDACTED}@"),
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:(?:gh[pousr]_|github_pat_|glpat-|sk-|xox[a-z]-|AKIA|ASIA|AIza|tskey-|eyJ)[\w.-]{6,}"
            r"|(?:npm_|hf_|[spr]k_(?:live|test)_)[A-Za-z0-9]{16,})"
        ),
        REDACTED,
    ),
    (re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9])"), REDACTED),
    # Who knows the address of a webhook can post to it: Slack, Discord, Teams and others have "hook" in it.
    (
        re.compile(r"(?i)(://[^\s/\"']{0,200}hook[^\s/\"']*/|://[^\s\"']{0,200}?/[^\s/\"']*hook[^\s/\"']*/)[^\s\"']+"),
        rf"\1{REDACTED}",
    ),
    (re.compile(r"(/bot)\d+:[\w-]+"), rf"\1{REDACTED}"),  # Telegram
]
_OPAQUE_RUN = re.compile(r"[A-Za-z0-9+/_-]{24,}={0,2}")
_NAMED_RULES = [
    (
        re.compile(r"(?i)((?:authorization|[\w-]*api-?key|[\w-]*token|cookie)\s*:\s*)[^\"'\n]+"),
        rf"\1{REDACTED}",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+[^\s\"']+"), rf"\1 {REDACTED}"),
    (
        re.compile(
            rf"(?i)(?<![\w.-])([\w.-]*{_SECRET_WORD}[\w.-]*\\?[\"']?\s*[=:]\s*)"
            r"(?:\\\"[^\"]*\"|\"(?:\\.|[^\"\\])*\"|'[^']*'|(?:\\.|[^\s\"'\\;&|])+)"
        ),
        rf"\1{REDACTED}",
    ),
    (re.compile(rf"(?i)(?<![\w.-])(--?[\w-]*{_SECRET_WORD}[\w-]*\s+)(?!--[a-z]){_SHELL_WORD}"), rf"\1{REDACTED}"),
    # `.*?` may run into the next program (`mysql … | mkdir -p x`). That hides a harmless word, never shows a secret.
    (re.compile(rf"(\b(?:mysql|mariadb|mongo)\w*\b.*?\s-p\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\bredis-cli\b.*?\s-a\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\b(?:docker|podman|npm|az)\s+login\b.*?\s-p\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\b(?:zip|unzip)\b.*?\s-P\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\b7za?\b.*?\s-p){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\b(?:twine|psftp|plink|pscp)\b.*?\s-(?:p|pw)\s+){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\b(?:sqlcmd|bcp|mosquitto_\w+)\b.*?\s-P\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\bldap\w+\b.*?\s-w\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\b(?:https?|xh)\s.*?(?<=\s)-a\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\blftp\b.*?\s-u\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\bopenssl\b.*?\s-[kK]\s+){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\bssh-keygen\b.*?\s-[NP]\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    (re.compile(rf"(\bsmbclient\b.*?\s-U\s*){_SHELL_WORD}"), rf"\1{REDACTED}"),
    # `aws configure set aws_secret_access_key X`, `npm config set //host/:_authToken X`
    (
        re.compile(
            rf"(?i)(\b(?:set|config|configure)\s(?:[^\n;|&]*?\s)?[\w.:/@-]*{_SECRET_WORD}[\w.:/-]*\s+){_SHELL_WORD}"
        ),
        rf"\1{REDACTED}",
    ),
]
# curl can carry several of these, also at the end of a group of short options: `-fsSLu me:secret`. The group stops at
# an option that takes a value itself, such as the X of `-XPUT`.
_CURL = re.compile(r"\bcurl\b[^\n]*")
_CURL_SECRET = re.compile(
    rf"(\s(?:-[afgGiIjJklLMnNOpqRsSvVZ#0-9]*[uUb]|--(?:user|proxy-user|cookie|oauth2-bearer)\b)[\s=]*){_SHELL_WORD}"
)
# The secret sits in a place no pattern can point at, e.g. `echo X | docker login --password-stdin`.
_UNSAFE = re.compile(
    r"-stdin\b|\bsshpass\b|passwd\b|\bsudo\s+(?:-\w+\s+)*-\w*S|\bpass\s+insert\b|-----BEGIN"
    # Stores of secrets: `gh secret set`, `fly secrets set A=b`, `echo X | vercel env add`.
    r"|\bsecrets?\s+(?:[\w-]+\s+)?(?:set|put|create|add|import)\b|\bcreate\s+secret\b|\benv\s+add\b|\bconfig:set\b"
    r"|\bvault\s+(?:login|write|kv\s+\w+)\b|\bbw\s+(?:login|unlock)\b"
)
_NAMED_WORD = re.compile(rf"(?i)^[\"']?-{{0,2}}[\w.-]*{_SECRET_WORD}[\w.-]*\+?=")
_NAMED_FLAG = re.compile(rf"(?i)^--?[\w-]*{_SECRET_WORD}[\w-]*$")

_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([A-Za-z_]\w*))")
_HEREDOC_MARK = re.compile("\x01(\\d+)\x01")
_PLAIN = re.compile(r"[^\s\"'\\$`;|&<>()]+")
_REDIRECT = re.compile(r"\d*(?:&>>?|>>|>&|>\||<&|<<<|<>|[<>])")
_CONTROL = re.compile(r"&&|\|\||\|&|;;|[;|&()\n]")
_SPACE = re.compile(r"(?:[^\S\n]|\\\n)+")
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*\+?=")
_PREFIX = re.compile(r"^-{0,2}[\w-]+=")
_PROGRAM = re.compile(r"^(?:\[\[?|(?=.*[A-Za-z])[A-Za-z0-9_.+@-]{1,60})$")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")

_KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "!", "{", "}", "esac", "while", "until", "in"}
_LOOPS = {"while", "until", "for"}  # kept in the program list: `until … sleep` is how a poll loop is recognised
_NO_PROGRAM_FOLLOWS = {"for", "case", "select", "function"}
# Programs that run another program, with their options that take a separate value.
_WRAPPERS = {
    "sudo": {"-u", "-g"},
    "env": {"-u", "-C"},
    "timeout": {"-s", "-k"},
    "xargs": {"-I", "-d", "-E", "-a"},
    "systemd-run": {"-p", "-u"},
    "nice": {"-n"},
    "ionice": {"-c", "-n"},
    "stdbuf": set(),
    "nohup": set(),
    "setsid": set(),
    "time": set(),
    "exec": set(),
    "command": set(),
}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_INTERPRETERS = _SHELLS | {"python", "python3", "node", "perl", "ruby", "deno", "bun", "php", "pwsh", "uv"}
_EVAL_FLAG = re.compile(r"^(?:-[a-zA-Z]*[ce]|--eval|-p|--print|-Command)$")
# fmt: off
_PROMPT_TOOLS = {
    "claude", "claude-code", "agy", "codex", "gemini", "gemini-cli", "opencode", "aider", "cursor-agent", "goose",
    "amp", "crush", "qwen", "copilot", "droid", "kiro-cli", "llm", "ollama",
    "tmux", "screen", "zellij",  # they type a text into a terminal, where an agent can be running
}
# With one of these, a word that names a prompt tool is only something to look at: `grep claude README.md`.
_READERS = {
    "cat", "cd", "diff", "egrep", "fgrep", "file", "grep", "head", "less", "ls", "mkdir", "readlink", "realpath", "rg",
    "rm", "stat", "tail", "test", "touch", "wc", "which",
}
_PROMPT_COMMANDS = {
    "exec", "e", "run", "resume", "review", "mcp", "login", "config", "update",
    "new", "new-session", "new-window", "split-window", "send-keys", "capture-pane", "kill-session", "ls", "attach",
}
# fmt: on
_PRINTERS = {"echo", "printf"}  # what they print can go to a prompt tool
# The name of a prompt tool, also in the middle of a text: `ssh host 'cd x && claude -p …'`.
_PROMPT_TOOL = re.compile(
    rf"(?<![\w.-])(?:{'|'.join(sorted(_PROMPT_TOOLS, key=len, reverse=True))})(?:\.(?:exe|cmd|bat|ps1))?(?![\w/\\-]|\.\w)"
)
_MARK = re.compile(r"<(?:redacted|text(?: \d+ chars)?|script \d+ chars|heredoc \d+ lines)>")
_HIDDEN_MARK = re.compile("\x02(\\d+)\x02")


class Unparsable(ValueError):
    """The command has a shape this module does not read."""


class Command(NamedTuple):
    text: str
    form: str  # full, truncated, or program (only the program name was kept)
    programs: str  # in order, without repeats, separated by spaces
    timeout_s: float | None  # the largest `timeout N` in the command


class _Piece(NamedTuple):
    kind: str  # word, control, redirect or space
    text: str


def _is_opaque(run: str) -> bool:
    def mixed(text: str) -> bool:
        return bool(re.search(r"\d", text) and re.search(r"[a-z]", text) and re.search(r"[A-Z]", text))

    if mixed(run) and ("+" in run or run.endswith("=")):
        return True
    for chunk in re.split(r"[-_/+=]", run):
        if len(chunk) >= 12 and mixed(chunk):
            return True
        if len(chunk) >= 32 and re.search(r"\d", chunk):
            return True
    return False


def redact_tokens(text: str) -> str:
    """Remove values that look like a secret by themselves. For titles and paths, where `auth: x` is plain prose."""
    for pattern, replacement in _TOKEN_RULES:
        text = pattern.sub(replacement, text)
    return _OPAQUE_RUN.sub(lambda match: REDACTED if _is_opaque(match[0]) else match[0], text)


def redact_text(text: str) -> str:
    """redact_tokens(), plus values that a name, flag or header announces as secret."""
    for pattern, replacement in _NAMED_RULES:
        text = pattern.sub(replacement, text)
    text = _CURL.sub(lambda call: _CURL_SECRET.sub(rf"\1{REDACTED}", call[0]), text)
    return redact_tokens(text)


def _drop_heredocs(command: str) -> str:
    """Replace every heredoc by \\x01<lines>\\x01, also inside "$(cat <<EOF …)"."""
    lines = command.replace("\x01", "").split("\n")
    kept = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        for match in list(_HEREDOC.finditer(line)):
            end = match[2] or match[3] or match[4]
            start = index
            while index < len(lines) and (lines[index].lstrip("\t") if match[1] else lines[index]) != end:
                index += 1
            if index == len(lines):
                raise Unparsable("heredoc without an end")
            line = line.replace(match[0], f"\x01{index - start}\x01", 1)
            index += 1
            # `$(cat <<EOF … EOF` is closed on the next line; pull that up, or the newline would cost us the command.
            if index < len(lines) and lines[index].lstrip().startswith(")"):
                line += lines[index].lstrip()
                index += 1
        kept.append(line)
    return "\n".join(kept)


def _skip_double(text: str, at: int) -> int:
    at += 1
    while at < len(text):
        char = text[at]
        if char == '"':
            return at + 1
        if char == "\\":
            at += 2
        elif char == "`" or text.startswith("$(", at):
            at = _skip_expansion(text, at)
        else:
            at += 1
    raise Unparsable("unbalanced double quote")


def _skip_expansion(text: str, at: int) -> int:
    """Skip `…`, $(…), <(…) or >(…) that starts at `at`."""
    if text[at] == "`":
        end = re.compile(r"(?:\\.|[^`\\])*`", re.DOTALL).match(text, at + 1)
        if not end:
            raise Unparsable("unbalanced backtick")
        return end.end()
    at += 2
    depth = 1
    while at < len(text):
        char = text[at]
        if char == "(":
            depth += 1
            at += 1
        elif char == ")":
            depth -= 1
            at += 1
            if not depth:
                return at
        else:
            at = _skip_atom(text, at)
    raise Unparsable("unbalanced parenthesis")


def _skip_atom(text: str, at: int) -> int:
    char = text[at]
    if char == '"':
        return _skip_double(text, at)
    if char == "'":
        end = text.find("'", at + 1)
        if end < 0:
            raise Unparsable("unbalanced single quote")
        return end + 1
    if char == "\\":
        return min(at + 2, len(text))
    if text.startswith("$'", at):
        end = re.compile(r"(?:\\.|[^'\\])*'", re.DOTALL).match(text, at + 2)
        if not end:
            raise Unparsable("unbalanced $' quote")
        return end.end()
    if char == "`" or text.startswith(("$(", "<(", ">("), at):
        return _skip_expansion(text, at)
    plain = _PLAIN.match(text, at)
    return plain.end() if plain else at + 1


def _scan(text: str) -> list[_Piece]:
    pieces = []
    at = 0
    while at < len(text):
        if match := _SPACE.match(text, at):
            kind = "space"
        elif text.startswith(("<(", ">("), at):
            match = None
        elif match := _REDIRECT.match(text, at):
            kind = "redirect"
        elif match := _CONTROL.match(text, at):
            kind = "control"
        if match:
            pieces.append(_Piece(kind, match[0]))
            at = match.end()
            continue
        if text[at] == "#":  # a comment: prose, not part of the command
            end = text.find("\n", at)
            at = len(text) if end < 0 else end
            continue
        start = at
        while at < len(text) and not text[at].isspace() and text[at] not in ";|&()":
            if text[at] in "<>" and not text.startswith(("<(", ">("), at):
                break
            if text.startswith("\\\n", at):
                break
            at = _skip_atom(text, at)
        pieces.append(_Piece("word", text[start:at]))
    return pieces


def _unquote(word: str) -> str:
    if not re.search(r"[\"'\\]", word):
        return word
    try:
        return "".join(shlex.split(word))
    except ValueError:
        return ""


def _expansions(word: str) -> Iterator[str]:
    """The commands inside `…` and $(…) of a word, one level deep."""
    at = 0
    quoted = False
    while at < len(word):
        if word[at] == '"':
            quoted = not quoted
            at += 1
        elif word[at] == "`" or word.startswith("$(" if quoted else ("$(", "<(", ">("), at):
            end = _skip_expansion(word, at)
            if word.startswith("$((", at):  # arithmetic
                at = end
                continue
            yield word[at + (1 if word[at] == "`" else 2) : end - 1]
            at = end
        elif word[at] == "'" and quoted or quoted and word[at] in "<>":
            at += 1
        else:
            at = _skip_atom(word, at)


def _program_name(word: str) -> str:
    name = re.split(r"[/\\]", word)[-1]
    return name if _PROGRAM.match(name) and redact_tokens(name) == name else "?"


def _find_programs(pieces: list[_Piece], programs: list[str], timeouts: list[float]) -> None:
    """Append the first word of every pipeline segment, looking through wrappers, subshells and `bash -c`."""
    expect = True
    current = wrapper = previous = ""
    skip = False
    for piece in pieces:
        if piece.kind == "control":
            expect, skip = True, False
            current = wrapper = previous = ""
            continue
        if piece.kind == "redirect":
            skip = True
            continue
        if piece.kind == "space":
            continue
        for inner in _expansions(piece.text):
            _find_programs(_scan(inner), programs, timeouts)
        if skip:
            skip = False
            continue
        word = piece.text
        if not expect:
            if current in _SHELLS and re.match(r"^-[a-z]*c$", previous):
                _find_programs(_scan(_unquote(word)), programs, timeouts)
            previous = word
            continue
        if _ASSIGNMENT.match(word) or "\x01" in word:
            continue
        word = _unquote(word)
        if word in _KEYWORDS or word in _NO_PROGRAM_FOLLOWS:
            if word in _LOOPS:
                programs.append(word)
            expect = word not in _NO_PROGRAM_FOLLOWS
            continue
        if wrapper:
            if word.startswith("-"):
                skip = word in _WRAPPERS[wrapper]
                continue
            if duration := _DURATION.match(word):
                if wrapper == "timeout":
                    unit = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[duration[2]]
                    timeouts.append(float(duration[1]) * unit)
                continue
        current = _program_name(word)
        programs.append(current)
        wrapper = current if current in _WRAPPERS else ""
        expect = bool(wrapper)


def _safe_word(word: str, program: str, previous: str, has_prompt_tool: bool) -> str:
    """Replace a word that holds a secret, a script or prose."""
    size = len(word.strip("\"'"))
    quoted = re.search(r"[\"'`]|\$\(", word)
    if not quoted and size > MAX_WORD:
        return f"<text {size} chars>"
    if named := _NAMED_WORD.match(word[:MAX_WORD]):
        return named[0].lstrip("\"'") + REDACTED
    if _NAMED_FLAG.match(previous[:MAX_WORD]) and not re.match(r"^--[a-z]", word):
        return REDACTED
    if has_prompt_tool and (assigned := _ASSIGNMENT.match(word) or _PREFIX.match(word)):
        return assigned[0] + DROPPED
    if not quoted and not (has_prompt_tool and "\\" in word):
        return word
    prefix = match[0] if (match := _PREFIX.match(word)) else ""
    if size > MAX_QUOTED and program in _INTERPRETERS and _EVAL_FLAG.match(previous):
        return f"{prefix}<script {size} chars>"
    if size > MAX_QUOTED or "\n" in word or has_prompt_tool:
        return f"{prefix}<text {max(size - len(prefix), 0)} chars>"
    return word


def _is_prompt_tool(word: str) -> bool:
    name = _program_name(re.sub(r"(?<=.)@.*", "", _unquote(word)))
    return re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", name) in _PROMPT_TOOLS


def _names_prompt_tool(word: str) -> bool:
    return _is_prompt_tool(word) or bool(_PROMPT_TOOL.search(word))


def _prompt_word(word: str, previous: str) -> str:
    """One argument of a tool that takes a prompt. The names of its options stay, and a known subcommand."""
    if word.startswith("-"):
        name = re.match(r"[\w-]+", word)
        return name[0] + (f"={DROPPED}" if "=" in word else "") if name else DROPPED
    return word if word in _PROMPT_COMMANDS and _is_prompt_tool(previous) else DROPPED


def _rebuild(pieces: list[_Piece], has_prompt_tool: bool) -> tuple[str, bool]:
    """The text to store, and whether a prompt tool was found. When one is, the words before it need another look:
    call this again with `has_prompt_tool`."""
    parts: list[str] = []
    program = previous = redirect = ""
    prompt = False  # the words from here to the end of this command can be a prompt
    found = False
    size = 0
    for piece in pieces:
        before = len(parts)
        if piece.kind == "word":
            # The tool can be started by any other program: `ssh host claude …`, `docker exec x codex …`.
            looks = program in _READERS and not re.search(r"`|[$<>]\(", piece.text)
            named = not looks and _names_prompt_tool(piece.text)
            found |= named
            assigned = _ASSIGNMENT.match(piece.text)
            if prompt:
                word = _prompt_word(piece.text, previous)
                if word == DROPPED and parts[-2:] == [DROPPED, " "]:
                    parts.pop()  # a run of dropped words is one mark
                    before = len(parts)
                else:
                    parts.append(word)
            elif named and not assigned and not _is_prompt_tool(piece.text) or has_prompt_tool and redirect == "<<<":
                parts.append(DROPPED)
            else:
                parts.append(_safe_word(piece.text, program, previous, has_prompt_tool))
            # `timeout 60 x`, `nice -n 10 x`, `sudo -u me x`: these words belong to the wrapper, the program follows.
            of_wrapper = program in _WRAPPERS and (
                piece.text.startswith("-") or previous in _WRAPPERS[program] or _DURATION.match(piece.text)
            )
            previous = piece.text
            prompt = prompt or named and not assigned
            if not of_wrapper and not assigned and not redirect and (not program or program in _WRAPPERS):
                program = _program_name(_unquote(piece.text))
                # `$AGENT -p …`: which program that is cannot be seen.
                prompt = prompt or has_prompt_tool and (program in _PRINTERS or piece.text.lstrip('"').startswith("$"))
            redirect = ""
        else:
            parts.append(" " if piece.kind == "space" else piece.text)
            if piece.kind == "control":
                program = previous = redirect = ""
                prompt = False
            elif piece.kind == "redirect":
                redirect = piece.text
        if size > MAX_REDACTED:
            del parts[before:]  # only the search for a prompt tool goes on
        size += sum(map(len, parts[before:]))
    return "".join(parts), found


def _clean(pieces: list[_Piece], programs: list[str]) -> str:
    has_prompt_tool = any(map(_is_prompt_tool, programs))
    text, found = _rebuild(pieces, has_prompt_tool)
    return _rebuild(pieces, True)[0] if found and not has_prompt_tool else text


def clean_stored(text: str, programs: str) -> str | None:
    """The rules of now for a command that an older version stored, None when only its program may stay. What these
    rules do not touch comes back as it was."""
    marks: list[str] = []

    def hide(match: re.Match) -> str:
        marks.append(match[0])
        return f"\x02{len(marks) - 1}\x02"  # a mark holds spaces and redirects

    hidden = _MARK.sub(hide, text)
    if _UNSAFE.search(hidden):
        return None
    try:
        hidden = _clean(_scan(hidden), programs.split())
    except (Unparsable, RecursionError):  # often because the text was cut in the middle of a quote
        if _PROMPT_TOOL.search(hidden) or any(map(_is_prompt_tool, programs.split())):
            return None
    return _HIDDEN_MARK.sub(lambda match: marks[int(match[1])], redact_text(hidden))[:MAX_COMMAND]


def sanitize_command(command: str) -> Command:
    programs: list[str] = []
    timeouts: list[float] = []
    text = None
    try:
        pieces = _scan(_drop_heredocs(command.replace("\r\n", "\n")).strip())
        _find_programs(pieces, programs, timeouts)
        # A newline that is left separates commands or sits in an argument: the plan keeps only the program then.
        if not _UNSAFE.search(command) and not any(p.kind == "control" and p.text == "\n" for p in pieces):
            text = _clean(pieces, programs)
    except (Unparsable, RecursionError):
        if not programs and (words := command.split(None, 1)) and not _ASSIGNMENT.match(words[0]):
            programs.append(_program_name(words[0]))
    names = list(dict.fromkeys(programs))[:MAX_PROGRAMS]
    timeout_s = max(timeouts, default=None)
    if text is None:
        return Command(names[0] if names else "?", "program", " ".join(names), timeout_s)
    text = _HEREDOC_MARK.sub(lambda match: f"<heredoc {match[1]} lines>", redact_text(text))
    form = "truncated" if len(text) > MAX_COMMAND else "full"
    return Command(text[:MAX_COMMAND], form, " ".join(names), timeout_s)
