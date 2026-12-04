"""Ask DeepSeek a general question THROUGH the privacy gateway. You approve exactly what is sent.

Setup (Windows cmd, in the same window you run this from; never paste the key into a chat or a file):
    set DEEPSEEK_API_KEY=your-key-here
Usage:
    python scripts/deepseek_demo.py "Why does PostgreSQL ignore my index?"
    python scripts/deepseek_demo.py --workspace ./workspace --term Falcon "Why does Falcon fail on host 10.1.2.3?"
    python scripts/deepseek_demo.py --model NAME ...     (default: deepseek-flash, or env DEEPSEEK_MODEL)
"""
import sys

from lattice import AuditLog, Gateway, Vocabulary
from lattice.gateway import console_approver
from lattice.providers import build_oracle

argv = sys.argv[1:]
workspace, terms, model, questions = None, [], None, []
oracle_url = oracle_key_env = None
i = 0
while i < len(argv):
    if argv[i] == "--workspace":
        workspace, i = argv[i + 1], i + 2
    elif argv[i] == "--term":
        terms.append(argv[i + 1]); i += 2
    elif argv[i] == "--model":
        model, i = argv[i + 1], i + 2
    elif argv[i] == "--oracle-url":
        oracle_url, i = argv[i + 1], i + 2
    elif argv[i] == "--oracle-key-env":
        oracle_key_env, i = argv[i + 1], i + 2
    elif argv[i].startswith("--"):
        sys.exit(f"unknown option {argv[i]!r}. Options: --workspace PATH, --term WORD, --model NAME, "
                 "--oracle-url URL (with --model), --oracle-key-env VAR")
    else:
        questions.append(argv[i]); i += 1
if not questions:
    sys.exit("give at least one question in quotes")

try:
    oracle = build_oracle(oracle_url, model, oracle_key_env)
except ValueError as e:
    sys.exit(f"error: {e}")

vocab = Vocabulary.from_workspace(workspace, extra=terms) if workspace else Vocabulary(terms)
gw = Gateway(oracle, vocabulary=vocab, approver=console_approver, audit=AuditLog(".lattice/audit.jsonl"))
for q in questions:
    print(f"\nYOU ASKED : {q}")
    r = gw.ask(q)
    print(f"STATUS    : {r.status}" + (f" ({r.detail})" if r.detail else ""))
    if r.answer:
        print(f"ANSWER (untrusted outside text):\n{r.answer}")
