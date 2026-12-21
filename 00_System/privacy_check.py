#!/usr/bin/env python3
"""Check the Git index for disallowed paths and common disclosure patterns."""
import argparse
import re
import subprocess
from pathlib import PurePosixPath

ROOT_FILES = {"AGENTS.md", ".github/FUNDING.yml", ".gitignore", "README.md", "LICENSE", "requirements-mcp.txt",
              "00_System/default_domains.json",
              "Ariadne Identity Kernel v1.0.0.md", "00_System/evaluation/retrieval_cases.json",
              "docs/INSTALL.md", "docs/ARCHITECTURE.md", "docs/INTEGRATION.md", "docs/VALIDATION.md",
              "docs/TRANSITION.md", ".github/workflows/privacy.yml"}

PATTERNS = {
    "private key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    "access key": re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "token": re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{15,})"),
    "authenticated URL": re.compile(rb"(?i)https?://[^/\s:@]+:[^/\s@]+@"),
    "signed URL": re.compile(rb"(?i)[?&](?:AWSAccessKeyId|X-Amz-Signature|X-Amz-Security-Token)="),
    "machine path": re.compile(rb"(?i)[A-Z]:[\\/](?:Users|Downloads|Projects|Work|Repos)[\\/]"),
    "private address": re.compile(rb"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"),
}

def allowed(path):
    p = PurePosixPath(path)
    return path in ROOT_FILES or (len(p.parts) == 2 and p.parts[0] == "00_System"
                                  and p.suffix in {".py", ".ps1", ".html"})

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=".")
    parser.add_argument("--staged", action="store_true", help="Check the full index, including staged changes")
    args = parser.parse_args()
    def git(*a):
        return subprocess.check_output(["git", "-C", args.repo, *a])
    paths = [p.decode("utf8") for p in git("ls-files", "-z").split(b"\0") if p]
    issues = []
    for path in paths:
        if not allowed(path):
            issues.append((path, "disallowed path"))
            continue
        data = git("show", ":" + path)
        for label, pattern in PATTERNS.items():
            if pattern.search(path.encode("utf-8")):
                issues.append((path, "filename " + label))
        if b"\0" in data:
            issues.append((path, "binary content"))
        for label, pattern in PATTERNS.items():
            if pattern.search(data):
                issues.append((path, label))
    for path, label in issues:
        print(f"{path}: {label}")
    print(f"Checked {len(paths)} indexed files, {len(issues)} findings.")
    return int(bool(issues))

if __name__ == "__main__":
    raise SystemExit(main())
