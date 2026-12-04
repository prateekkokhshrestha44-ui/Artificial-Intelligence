"""The whole design in one run: a LOCAL agent that may ask an EXTERNAL model, only through the privacy gateway.

Setup:   set DEEPSEEK_API_KEY=your-key       (never paste it into a chat or a file)
Usage:   python scripts/wire_demo.py [--model NAME] [--cpu] [--workspace DIR]
         [--oracle-url URL --oracle-model NAME [--oracle-key-env VAR]]   (any OpenAI-compatible provider)
         e.g. Ollama as the outside model, no key:  --oracle-url http://localhost:11434/v1 --oracle-model qwen2.5-coder:3b

The agent works locally. If it needs general knowledge it calls ask_external; the gateway removes anything
project-specific, YOU see and approve exactly what leaves, and the answer comes back labelled as untrusted.
Afterwards the audit log (.lattice/audit.jsonl) shows every attempt.
"""
import shutil
import sys
from pathlib import Path

from lattice import Agent, AuditLog, Gateway, OllamaBackend, Vocabulary, Workspace, build_default_tools, build_oracle_tool
from lattice.gateway import console_approver
from lattice.providers import build_oracle

argv = sys.argv[1:]
model, cpu, root = "qwen2.5-coder:3b", False, "./workspace_wire"
oracle_url = oracle_model = oracle_key_env = None
i = 0
while i < len(argv):
    if argv[i] == "--model":
        model, i = argv[i + 1], i + 2
    elif argv[i] == "--cpu":
        cpu, i = True, i + 1
    elif argv[i] == "--workspace":
        root, i = argv[i + 1], i + 2
    elif argv[i] == "--oracle-url":
        oracle_url, i = argv[i + 1], i + 2
    elif argv[i] == "--oracle-model":
        oracle_model, i = argv[i + 1], i + 2
    elif argv[i] == "--oracle-key-env":
        oracle_key_env, i = argv[i + 1], i + 2
    else:
        sys.exit(f"unknown option {argv[i]!r}. Options: --model NAME, --cpu, --workspace DIR, "
                 "--oracle-url URL, --oracle-model NAME, --oracle-key-env VAR")

try:
    oracle = build_oracle(oracle_url, oracle_model, oracle_key_env)
except ValueError as e:
    sys.exit(f"error: {e}")

shutil.rmtree(root, ignore_errors=True)
ws = Workspace(root)
Path(root, "billing.py").write_text("class PaymentProcessor:\n    pass\n")      # a private name the gateway should learn
gw = Gateway(oracle, vocabulary=Vocabulary.from_workspace(root), approver=console_approver, audit=AuditLog(".lattice/audit.jsonl"))
tools = {**build_default_tools(ws), **build_oracle_tool(gw)}
agent = Agent(OllamaBackend(model=model, num_gpu=0 if cpu else None), tools, workspace=ws, max_steps=8)

TASK = ("Use the ask_external tool to find out what an SQL index is for, then write a one-sentence summary "
        "of the answer to the file notes/index.md and finish.")
print("TASK:", TASK)
r = agent.run(TASK)
for m in r.transcript[2:]:
    print(f"  [{m['role']}] {m['content'][:300].replace(chr(10), ' | ')}")
print(f"\nfinished={r.finished} steps={r.steps} tool_calls={r.tool_calls}")
note = Path(root, "notes/index.md")
print("notes/index.md:", note.read_text().strip() if note.is_file() else "(not written)")
