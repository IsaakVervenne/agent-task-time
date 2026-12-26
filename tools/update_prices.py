"""Make agent_usage_stats/prices.json from a downloaded copy of LiteLLM's price table.

    curl -L -o table.json https://raw.githubusercontent.com/BerriAI/litellm/<commit>/model_prices_and_context_window.json
    python tools/update_prices.py table.json <commit> <date of the commit, as 2026-12-26>

Only the models that Claude Code and Codex can name, and only the fields that agent_usage_stats/pricing.py reads."""

import json
import re
import sys
from pathlib import Path

TARGET = Path(__file__).resolve().parent.parent / "agent_usage_stats" / "prices.json"
FIELD = re.compile(
    r"(?:input_cost_per_token|output_cost_per_token|cache_read_input_token_cost|cache_creation_input_token_cost"
    r"|cache_creation_input_token_cost_above_1hr)(?:_above_\d+k_tokens)?"
)
OTHER_USE = re.compile(r"^ft:|audio|search|realtime|^gpt-3|^gpt-4|computer-use|container")


def excerpt(table: dict) -> dict:
    return {
        name: {field: value for field, value in entry.items() if FIELD.fullmatch(field)}
        for name, entry in sorted(table.items())
        if isinstance(entry, dict)
        and entry.get("litellm_provider") in ("anthropic", "openai")
        and entry.get("mode") in ("chat", "responses")
        and not OTHER_USE.search(name)
        and "input_cost_per_token" in entry
    }


def main() -> None:
    path, commit, date = sys.argv[1:]
    document = excerpt(json.loads(Path(path).read_bytes()))
    source = "https://github.com/BerriAI/litellm/blob/" + commit + "/model_prices_and_context_window.json"
    text = json.dumps({"source": source, "date": date, "document": document}, indent=1)
    TARGET.write_text(text + "\n", encoding="utf-8", newline="\n")
    print(f"{len(document)} models in {TARGET}")


if __name__ == "__main__":
    main()
