"""Lattice: a local-first agent with a deliberate knowledge boundary."""
from .agent import Agent, AgentResult
from .backends import ModelBackend, OllamaBackend, ScriptedBackend
from .gateway import AuditLog, FakeOracle, Gateway, LocalRewriter, Oracle, Rewriter, Vocabulary, build_oracle_tool
from .memory import Entry, Ledger, build_memory_tools
from .skills import DirectorySkillRegistry, Skill, SkillError, SkillRegistry
from .tools import Tool, ToolError, Workspace, build_default_tools
from .client import LatticeAPIError, LatticeClient
from .providers import DeepSeekOracle, OpenAICompatOracle
from .service import LatticeService
from .verify import Check, CheckResult, FileContains, FileEquals, FileExists, FileMatches, NoFile, Predicate, run_checks

__version__ = "0.2.0"

__all__ = [
    "DeepSeekOracle", "OpenAICompatOracle",
    "LatticeAPIError", "LatticeClient", "LatticeService", "__version__",
    "Agent", "AgentResult", "AuditLog", "Check", "CheckResult", "FileContains", "FileEquals", "FileExists", "FileMatches", "NoFile", "Predicate", "run_checks", "DirectorySkillRegistry", "Entry", "FakeOracle", "Gateway", "Ledger", "LocalRewriter",
    "ModelBackend", "OllamaBackend", "Oracle", "Rewriter", "ScriptedBackend", "Skill", "SkillError", "SkillRegistry", "Tool",
    "ToolError", "Vocabulary", "Workspace", "build_default_tools", "build_memory_tools", "build_oracle_tool",
]
