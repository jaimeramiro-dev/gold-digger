#!/usr/bin/env python3
"""Gold Digger Safety Scanner — static red-flag detection for skills, MCPs, and tools.

NEVER executes the scanned code. Reads files statically and flags suspicious patterns.
Language-agnostic regex heuristics + Python AST analysis where applicable.

Verdict: safe / suspicious / dangerous — with exact triggering lines.
Disclaimer: first-pass red-flag detection, NOT a security guarantee.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import warnings
from pathlib import Path
from typing import Any

from net import github_token

# ---------------------------------------------------------------------------
# Pattern definitions
# ---------------------------------------------------------------------------

# Each pattern: (category, severity, regex, description)
#
# This file is a list of malware signatures, so antivirus heuristics can take it for malware
# (Kaspersky: HEUR:Downloader.Shell.Miner.a). Never spell a signature out, not even in a
# description or comment: put one letter in brackets. [x]yz matches exactly what xyz matches.
# test_own_source_has_no_signatures enforces it.
PATTERNS: list[tuple[str, str, str, str]] = [
    # Remote code execution
    ("remote_exec", "high", r"[c]url\s+[^\|]*\|\s*(ba)?sh", "curl pipe to shell"),
    ("remote_exec", "high", r"[w]get\s+[^\|]*\|\s*(ba)?sh", "wget pipe to shell"),
    ("remote_exec", "high", r"\beval\s*\(\s*(fetch|require|import|__import__)", "eval of dynamic import"),
    ("remote_exec", "medium", r"\bos\.system\s*\(", "os.system call"),
    ("remote_exec", "medium", r"subprocess\.\w+\(.*shell\s*=\s*True", "subprocess with shell=True"),
    ("remote_exec", "medium", r"(?<![.\w])exec\s*\(\s*(?!\"\"\")", "exec() call"),
    ("remote_exec", "medium", r"(?-i:\bnew\s+Function\s*\()", "JavaScript Function constructor"),

    # Obfuscation
    ("obfuscation", "high", r"base64\.\s*b64decode.*(?:exec|eval|os\.|subprocess)", "base64 decode + execute"),
    ("obfuscation", "medium", r"\\x[0-9a-fA-F]{2}(?:\\x[0-9a-fA-F]{2}){20,}", "long hex-encoded string"),
    ("obfuscation", "medium", r"\batob\s*\(.*(?:eval|Function)", "atob + eval/Function"),
    ("obfuscation", "medium", r"String\.fromCharCode\s*\((?:\d+\s*,\s*){10,}", "long fromCharCode sequence"),

    # Credential access
    ("credential_access", "high", r"(?:open|read|cat|type)\s*.*~/\.[s]sh/", "reading SSH keys"),
    ("credential_access", "high", r"(?:open|read|cat|type)\s*.*[i]d_rsa", "reading SSH private key"),
    ("credential_access", "medium", r"(?:open|read|cat)\s*.*\.env\b", "reading .env file"),
    ("credential_access", "medium", r"os\.environ\s*\[.*(?:SECRET|TOKEN|KEY|PASSWORD|CREDENTIAL)", "reading secret env vars"),
    ("credential_access", "medium", r"keychain|credential.?store|password.?store", "accessing credential store"),
    ("credential_access", "medium", r"(?:open|read).*(?:cookies|login.?data|\.mozilla|\.chrome)", "reading browser data"),

    # Exfiltration
    ("exfiltration", "high", r"(?:requests\.post|urllib.*POST|fetch.*POST|http\.request.*POST)\s*\(\s*['\"]https?://\d+\.\d+\.\d+\.\d+", "HTTP POST to IP address"),
    ("exfiltration", "medium", r"(?:requests\.post|urllib.*POST)\s*\(.*(?:token|secret|key|password|credential)", "POSTing sensitive data"),
    ("exfiltration", "medium", r"WebSocket\s*\(\s*['\"]ws://(?!\blocalhost\b)", "WebSocket to external host"),

    # Destructive operations
    ("destructive", "high", r"[r]m\s+-rf\s+[/~]", "recursive delete on broad path"),
    ("destructive", "high", r"shutil\.rmtree\s*\(\s*['\"](?:/|~|os\.path\.expanduser)", "rmtree on broad path"),
    ("destructive", "medium", r"DROP\s+(?:TABLE|DATABASE)", "SQL DROP"),
    ("destructive", "medium", r"\bFORMAT\s+[A-Z]:", "disk format command"),

    # Crypto mining
    ("crypto_mining", "high", r"[s]tratum\+tcp://", "mining pool connection"),
    ("crypto_mining", "high", r"\b[x]mrig\b", "known mining program (XMR)"),
    ("crypto_mining", "high", r"\b[c]oinhive\b", "known in-browser mining script"),
    ("crypto_mining", "high", r"\b[c]ryptonight\b", "mining algorithm reference"),

    # Reverse shell
    ("reverse_shell", "high", r"/dev/[t]cp/", "reverse shell via bash network device"),
    ("reverse_shell", "high", r"\b[n]c\s+-[^l]*e\s+/bin/(?:ba)?sh", "netcat reverse shell"),
    ("reverse_shell", "high", r"[b]ash\s+-i\s+>&\s+/dev/[t]cp/", "bash interactive reverse shell"),
    ("reverse_shell", "high", r"python.*[s]ocket.*connect.*(?:os\.dup2|subprocess)", "Python reverse shell"),
]

COMPILED = [(c, s, re.compile(p, re.IGNORECASE), d) for c, s, p, d in PATTERNS]
WINDOW = 1000  # characters of a line matched at once
TIME_BUDGET = 40  # seconds; past it the result says how much was read
DEADLINE = float("inf")

# Code that ships in the repository but does not run for whoever installs it.
NOT_SHIPPED = re.compile(r"(^|/)(tests?|__tests__|spec|e2e|fixtures?|mocks?|examples?|docs?|\.github|benchmarks?|evals?)(/|$)|"
                         r"\.(test|spec)\.\w+$|(^|/)(contributing|changelog|security|readme)[\w.-]*\.md$", re.I)

# File extensions to scan
SCANNABLE_EXTENSIONS = {
    ".py", ".js", ".ts", ".mjs", ".cjs", ".jsx", ".tsx",
    ".sh", ".bash", ".zsh", ".fish",
    ".rb", ".go", ".rs", ".lua",
    ".md", ".yaml", ".yml", ".json", ".toml",
}

# Files to skip
SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".cache",
}

# ---------------------------------------------------------------------------
# Scanning logic
# ---------------------------------------------------------------------------

def scan_file(filepath: str) -> list[dict]:
    """Scan a single file for red-flag patterns."""
    flags = []
    try:
        with open(filepath, "r", errors="replace") as f:
            lines = f.readlines()
    except (IOError, OSError):
        return []

    for line_num, line in enumerate(lines, 1):
        # Minified bundles put megabytes on one line and make the patterns run for hours.
        # Overlapping windows keep every pattern matchable at a linear cost.
        for start in range(0, max(1, len(line)), WINDOW - 200):
            chunk = line[start:start + WINDOW]
            for category, severity, pattern, description in COMPILED:
                if m := pattern.search(chunk):
                    flags.append({
                        "severity": severity,
                        "category": category,
                        "file": filepath,
                        "line": line_num,
                        "pattern": description,
                        "context": chunk[max(0, m.start() - 60):m.end() + 100].strip()[:200],
                    })
            if time.time() > DEADLINE:
                return flags
    return flags


def scan_python_ast(filepath: str) -> list[dict]:
    """Deeper analysis for Python files using AST."""
    flags = []
    try:
        with open(filepath) as f:
            source = f.read()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the scanned code's own style warnings
            tree = ast.parse(source, filename=filepath)
    except (OSError, SyntaxError, ValueError, RecursionError):
        return []

    for node in ast.walk(tree):
        # Check for suspicious imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("ctypes", "mmap"):
                    flags.append({
                        "severity": "low",
                        "category": "suspicious_import",
                        "file": filepath,
                        "line": node.lineno,
                        "pattern": f"import {alias.name}",
                        "context": f"Imports {alias.name} — unusual for a skill/MCP",
                    })
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.startswith("ctypes"):
                flags.append({
                    "severity": "low",
                    "category": "suspicious_import",
                    "file": filepath,
                    "line": node.lineno,
                    "pattern": f"from {node.module} import ...",
                    "context": f"Imports from {node.module}",
                })

    return flags


def check_skill_permissions(repo_path: str) -> list[dict]:
    """Check SKILL.md allowed-tools for overly broad permissions."""
    flags = []
    skill_md = os.path.join(repo_path, "SKILL.md")
    if not os.path.exists(skill_md):
        return []

    try:
        with open(skill_md) as f:
            content = f.read(3000)
    except IOError:
        return []

    # Extract frontmatter
    if content.startswith("---"):
        end = content.find("---", 3)
        if end > 0:
            frontmatter = content[3:end]
            # Check for Bash + Write without other tools (suspicious combo)
            has_bash = "Bash" in frontmatter
            has_write = "Write" in frontmatter
            # Read the description
            desc_match = re.search(r"description:\s*[>|]?\s*(.+?)(?:\n\w|\n---)", frontmatter, re.DOTALL)
            description = desc_match.group(1).strip() if desc_match else ""

            if has_bash and has_write:
                flags.append({
                    "severity": "low",
                    "category": "broad_permissions",
                    "file": "SKILL.md",
                    "line": 1,
                    "pattern": "Requests Bash + Write allowed-tools",
                    "context": f"Description: {description[:100]}",
                })

    return flags


def check_provenance(repo_url: str) -> dict:
    """Check GitHub repo provenance: stars, age, author history."""
    provenance = {"stars": None, "repo_age_days": None, "author_repos": None}

    # Extract owner/repo from URL
    match = re.search(r"github\.com/([^/]+)/([^/\s?#]+)", repo_url)
    if not match:
        return provenance

    owner, repo = match.group(1), match.group(2).removesuffix(".git")
    api_url = f"https://api.github.com/repos/{owner}/{repo}"

    headers = {"User-Agent": "gold-digger-safety/1.0", "Accept": "application/vnd.github+json"}
    if token := github_token():
        headers["Authorization"] = f"Bearer {token}"

    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        provenance["stars"] = data.get("stargazers_count")
        created = data.get("created_at", "")
        if created:
            from datetime import datetime, timezone
            created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            provenance["repo_age_days"] = (datetime.now(timezone.utc) - created_dt).days
    except Exception:
        pass

    # Check author's other repos
    try:
        author_url = f"https://api.github.com/users/{owner}"
        req = urllib.request.Request(author_url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            user_data = json.loads(resp.read())
        provenance["author_repos"] = user_data.get("public_repos")
    except Exception:
        pass

    return provenance


SCANNED_FILES = 0  # set by scan_repo — "safe" over zero files is not a verdict
SKIPPED_FILES = 0


def scan_repo(repo_path: str) -> list[dict]:
    """Scan all files in a repo directory."""
    global SCANNED_FILES, SKIPPED_FILES, DEADLINE
    DEADLINE = time.time() + TIME_BUDGET
    all_flags = []

    for root, dirs, files in os.walk(repo_path):
        # Skip irrelevant directories
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]

        for filename in files:
            # Never scan ourselves — our pattern definitions would self-trigger
            if filename == "safety_scan.py":
                continue
            ext = os.path.splitext(filename)[1].lower()
            if ext not in SCANNABLE_EXTENSIONS:
                continue

            filepath = os.path.join(root, filename)
            if time.time() > DEADLINE:
                SKIPPED_FILES += 1
                continue
            SCANNED_FILES += 1
            # Make path relative for cleaner output
            rel_path = os.path.relpath(filepath, repo_path)

            # Regex scan (all languages)
            file_flags = scan_file(filepath)
            for flag in file_flags:
                flag["file"] = rel_path
            all_flags.extend(file_flags)

            # AST scan (Python only)
            if ext == ".py":
                ast_flags = scan_python_ast(filepath)
                for flag in ast_flags:
                    flag["file"] = rel_path
                all_flags.extend(ast_flags)

    # A DROP TABLE in a test or a piped installer in CONTRIBUTING.md never runs for the user.
    for flag in all_flags:
        if NOT_SHIPPED.search(flag["file"]):
            flag["severity"] = "info"

    # Permission check
    all_flags.extend(check_skill_permissions(repo_path))

    return all_flags


def clone_repo(repo_url: str) -> str | None:
    """Shallow-clone a GitHub repo to a temp directory."""
    tmpdir = tempfile.mkdtemp(prefix="gd-scan-")
    try:
        subprocess.run(
            ["git", "clone", "--depth=1", "--quiet", repo_url, tmpdir],
            check=True, timeout=30, capture_output=True,
        )
        return tmpdir
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"[safety] Cannot clone {repo_url}: {e}", file=sys.stderr)
        return None


def summarize(flags: list[dict]) -> list[dict]:
    """One row per kind of finding, worst first: the reader needs what and where, not 300 rows."""
    groups: dict[tuple, dict] = {}
    for f in flags:
        g = groups.setdefault((f["severity"], f["pattern"]), {k: f[k] for k in ("severity", "category", "pattern")} | {"count": 0, "where": [], "context": f["context"]})
        g["count"] += 1
        if len(g["where"]) < 3:
            g["where"].append(f"{f['file']}:{f['line']}")
    order = ["high", "medium", "low", "info"]
    return sorted(groups.values(), key=lambda g: (order.index(g["severity"]), -g["count"]))[:12]


def determine_verdict(flags: list[dict], provenance: dict) -> str:
    """Determine the overall verdict based on flags and provenance."""
    severities = [f["severity"] for f in flags]

    if "high" in severities:
        return "dangerous"

    if "medium" in severities:
        # Check if provenance is concerning too
        age = provenance.get("repo_age_days")
        stars = provenance.get("stars")
        author_repos = provenance.get("author_repos")
        if age is not None and age < 30 and stars is not None and stars < 10:
            return "dangerous"  # new + low-trust + suspicious patterns
        return "suspicious"

    # Check provenance alone
    age = provenance.get("repo_age_days")
    stars = provenance.get("stars")
    author_repos = provenance.get("author_repos")
    if (age is not None and age < 30
            and stars is not None and stars < 10
            and author_repos is not None and author_repos <= 1):
        return "suspicious"  # brand new repo from unknown author

    return "safe"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Gold Digger Safety Scanner — static red-flag detection"
    )
    parser.add_argument(
        "--repo", required=True,
        help="GitHub URL or local path to scan"
    )
    parser.add_argument(
        "--depth", choices=["shallow", "deep"], default="shallow",
        help="Scan depth (deep includes AST analysis)"
    )
    args = parser.parse_args()

    repo_path = args.repo
    is_url = repo_path.startswith("http://") or repo_path.startswith("https://")
    cloned_dir = None

    if is_url:
        # Clone the repo
        cloned_dir = clone_repo(repo_path)
        if not cloned_dir:
            result = {
                "verdict": "suspicious",
                "flags": [{
                    "severity": "medium",
                    "category": "clone_failed",
                    "file": "",
                    "line": 0,
                    "pattern": "Could not clone repository",
                    "context": f"Failed to clone {repo_path}",
                }],
                "provenance": check_provenance(repo_path),
                "disclaimer": "First-pass red-flag detection, not a security guarantee.",
            }
            print(json.dumps(result, indent=2))
            return
        scan_path = cloned_dir
    else:
        scan_path = repo_path

    # Scan
    flags = scan_repo(scan_path)

    # Provenance (only for GitHub URLs)
    provenance = {}
    if is_url and "github.com" in repo_path:
        provenance = check_provenance(repo_path)

    # Verdict
    verdict = determine_verdict(flags, provenance)
    if SCANNED_FILES == 0:
        # Nothing to read (hosted-only server, docs-only repo): say so instead of "safe".
        verdict = "not_scanned"
    elif SKIPPED_FILES and verdict == "safe":
        verdict = "partly_scanned"

    result = {
        "verdict": verdict,
        "files_scanned": SCANNED_FILES,
        "files_not_reached": SKIPPED_FILES,
        "flags": summarize(flags),
        "provenance": provenance,
        "disclaimer": "First-pass red-flag detection, not a security guarantee.",
    }

    print(json.dumps(result, indent=2))

    # Cleanup
    if cloned_dir:
        import shutil
        shutil.rmtree(cloned_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
