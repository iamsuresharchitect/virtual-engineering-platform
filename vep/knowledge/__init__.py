"""Versioned, SME-approved knowledge: role profile and runbook.

Only files whose sha256 is listed in approved_manifest.json load. Content is
reference material for the agent, never instructions with authority.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DIR = Path(__file__).parent


class UnapprovedKnowledge(Exception):
    pass


@dataclass(frozen=True)
class KnowledgeDoc:
    name: str
    text: str
    sha256: str

    @property
    def version_label(self) -> str:
        rid = re.search(r"Runbook ID:\s*(\S+)", self.text)
        ver = re.search(r"Version:\s*(\S+)", self.text)
        label = f"{rid.group(1)} v{ver.group(1)}" if rid and ver else self.name
        return f"{label} (sha256:{self.sha256[:12]})"


@dataclass(frozen=True)
class KnowledgePack:
    role_profile: KnowledgeDoc
    runbook: KnowledgeDoc


def load_knowledge(directory: Path | str | None = None, runbook: str = "runbook_ec2_start.md") -> KnowledgePack:
    d = Path(directory or DEFAULT_DIR)
    manifest = json.loads((d / "approved_manifest.json").read_text())["files"]

    def load(name: str) -> KnowledgeDoc:
        raw = (d / name).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if manifest.get(name) != digest:
            raise UnapprovedKnowledge(f"{name} does not match its approved version (sha256 {digest[:12]})")
        return KnowledgeDoc(name=name, text=raw.decode(), sha256=digest)

    return KnowledgePack(role_profile=load("role_profile.md"), runbook=load(runbook))
