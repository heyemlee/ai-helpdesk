"""
Is the environment the suite runs in still the one production runs?

    backend/.venv/bin/python -m customer_eval.parity

`parity.json` holds the settings that shape an answer, with the values production had on
the day it was read. The temporary environment is started from that file. This module
reads the same settings back from the running production containers and lists what
changed since.

Secrets never reach this process: the names in parity.json are sent into the container,
and only their values come back. Everything here is read-only.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys

from customer_eval.truth import PARITY, documents

SECRET = re.compile(r"(KEY|SECRET|PASSWORD|TOKEN|DSN|URL|LOGIN)$", re.I)

# What the console saved wins over the environment, as it does in the service
SUPPORT_SETTINGS = """
import json, os, sys
names = json.load(sys.stdin)
found = {name: os.environ.get(name) for name in names}
try:
    page = json.load(open(os.environ.get("AI_HELPDESK_MODEL_SETTINGS_PATH", "")))
except FileNotFoundError:
    page = {}
chat = (page.get("chat") or {}).get("values")
if chat:
    found["LLM_PROVIDER"], found["OPENAI_MODEL"] = chat["provider"], chat["model"]
    found["OPENAI_API_MODE"] = chat.get("api_mode") or "chat"
vectors = (page.get("embedding") or {}).get("values")
if vectors:
    found["EMBEDDING_MODEL"], found["EMBEDDING_DIM"] = vectors["model"], str(vectors["dim"])
    found["EMBEDDING_QUERY_PREFIX"] = vectors.get("query_prefix") or None
print(json.dumps({"release": os.environ.get("AI_HELPDESK_RELEASE", ""), "settings": {n: found[n] for n in names}}))
"""
SQL_SETTINGS = """
import json, os, sys
from ai_sql_agent.core import get_settings
settings = get_settings()
print(json.dumps({"release": os.environ.get("AI_SQL_RELEASE", ""),
                  "settings": {name: getattr(settings, name, None) for name in json.load(sys.stdin)}}))
"""
DOCUMENTS = """
SET default_transaction_read_only = on;
SELECT coalesce(json_agg(json_build_object('title', title, 'md5', md5(content), 'category', category,
                                           'policy', policy)), '[]') FROM policy_documents;
"""


class Unreachable(RuntimeError):
    """Production isn't running here, so there is nothing to compare with."""


def expected() -> dict:
    values = json.loads(PARITY.read_text(encoding="utf-8"))
    if secret := [n for part in ("support", "sql") for n in values[part] if SECRET.search(n)]:
        raise ValueError(f"parity.json must not name secrets: {secret}")
    return values


def _inside(container: str, command: list[str], stdin: str = "") -> str:
    try:
        result = subprocess.run(["docker", "exec", "-i", container, *command], input=stdin,
                                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unreachable(f"{container}: {type(exc).__name__}") from None
    if result.returncode:
        # The output could quote a setting, so only the exit code is reported
        raise Unreachable(f"{container}: exit code {result.returncode}")
    return result.stdout


def production() -> dict:
    want = expected()
    support = json.loads(_inside("ai-helpdesk-app", ["python", "-c", SUPPORT_SETTINGS], json.dumps(list(want["support"]))))
    sql = json.loads(_inside("ai-helpdesk-sql-agent", ["python", "-c", SQL_SETTINGS], json.dumps(list(want["sql"]))))
    docs = json.loads(_inside("ai-helpdesk-postgres", [
        "sh", "-c", 'psql -q -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'], DOCUMENTS))
    return {"releases": {"support": support["release"], "sql": sql["release"]},
            "support": support["settings"], "sql": sql["settings"], "documents": docs}


def differences(want: dict, got: dict) -> list[str]:
    """One line per setting or document that isn't what parity.json says."""
    found = [f"{part}.{name}: parity.json has {value!r}, found {got[part].get(name)!r}"
             for part in ("support", "sql") if part in got
             for name, value in want[part].items() if got[part].get(name) != value]
    return found + (_document_differences(got["documents"]) if "documents" in got else [])


def _document_differences(rows: list[dict]) -> list[str]:
    dates = ("status", "version", "effective_at", "expires_at", "product", "region", "audience")

    def summary(doc: dict, digest: str) -> dict:
        policy = {"product": "*", "region": "*", "audience": "*", "expires_at": None, **doc["policy"]}
        return {"content": digest, "category": doc["category"], **{key: policy.get(key) for key in dates}}

    want = {d["title"]: summary(d, hashlib.md5(d["content"].encode()).hexdigest()) for d in documents()}
    have = {d["title"]: summary(d, d["md5"]) for d in rows}
    found = [f"document “{title}”: not in the knowledge base" for title in sorted(want.keys() - have.keys())]
    found += [f"document “{title}”: not one of ours" for title in sorted(have.keys() - want.keys())]
    for title in sorted(want.keys() & have.keys()):
        if changed := [key for key, value in want[title].items() if have[title][key] != value]:
            found.append(f"document “{title}”: different {', '.join(changed)}")
    return found


def compare_with_production() -> dict:
    """What a report says about production: checked or not, its releases, and every difference."""
    try:
        got = production()
    except Unreachable as exc:
        return {"checked": False, "why": str(exc), "differences": []}
    return {"checked": True, "releases": got["releases"], "differences": differences(expected(), got)}


def main() -> int:
    result = compare_with_production()
    if not result["checked"]:
        print("production could not be read:", result["why"])
        return 2
    print("production runs", json.dumps(result["releases"]))
    for line in result["differences"]:
        print("DIFFERS", line)
    print(f"{len(result['differences'])} differences from parity.json")
    return 1 if result["differences"] else 0


if __name__ == "__main__":
    sys.exit(main())
