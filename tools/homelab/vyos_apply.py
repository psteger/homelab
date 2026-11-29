"""Apply a rendered VyOS config to a live router safely (PLAN.md §8.1, Stage B).

  1. read the running config over SSH (automation key)
  2. full replace in a candidate session: keep interface hw-ids, delete every top-level
     node, set the whole render; `compare`; discard
  3. no diff → stop
  4. prepare: create container volume dirs, write rendered files, pre-pull missing images
  5. `commit-confirm N` (rollback action = reload, rendered in system config-management)
  6. health checks: WAN reachable from the router, Pi-hole answering, API reachable from here
  7. `confirm` + `save`. If this process dies or checks fail, VyOS rolls back by itself.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import ssl
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import render_vyos
from .config import ConfigError

# VYATTA_PAGER=cat: `compare` otherwise pipes into a pager, which hangs without a terminal.
HEADER = "export VYATTA_PAGER=cat\nsource /opt/vyatta/etc/functions/script-template\n"
MARK = "===HOMELAB==="


@dataclass
class Target:
    host: str
    key_file: Path
    port: int = 22
    user: str = "vyos"
    api_url: str | None = None          # e.g. https://10.10.30.1 (reachability check from the job)
    api_key: str | None = None
    known_hosts: Path = Path.home() / ".local/state/homelab/known_hosts"
    strict_host_key: bool = False       # True: the router's key must already be in known_hosts (cluster jobs)


@dataclass
class Result:
    changed: bool = False
    diff: str = ""
    steps: list[str] = field(default_factory=list)


class VyosApplier:
    def __init__(self, t: Target, confirm_minutes: int = 5, log=print):
        self.t = t
        self.confirm_minutes = confirm_minutes
        self.log = log
        if t.strict_host_key:
            if not t.known_hosts.is_file() or not t.known_hosts.read_text().strip():
                raise ConfigError(f"no pinned router host key in {t.known_hosts} "
                                  "(add it: ssh-keyscan -t ed25519 <router> >> that file, then commit)")
        else:
            t.known_hosts.parent.mkdir(parents=True, exist_ok=True)

    # -- transport -------------------------------------------------------------------

    def ssh(self, script: str, timeout: int = 600) -> str:
        cmd = ["ssh", "-i", str(self.t.key_file), "-p", str(self.t.port),
               "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15",
               "-o", f"UserKnownHostsFile={self.t.known_hosts}",
               "-o", f"StrictHostKeyChecking={'yes' if self.t.strict_host_key else 'accept-new'}",
               f"{self.t.user}@{self.t.host}", "vbash -s"]
        r = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout)
        if r.returncode not in (0, 1):   # vbash returns 1 after `exit discard`
            raise ConfigError(f"ssh to {self.t.host} failed ({r.returncode}): {r.stderr.strip()[-400:]}")
        return r.stdout

    def op(self, *commands: str, timeout: int = 600) -> str:
        return self.ssh(HEADER + "\n".join(f"run {c}" for c in commands) + "\n", timeout)

    @staticmethod
    def between(out: str, tag: str) -> str:
        m = re.search(rf"{MARK}{tag}-BEGIN\n(.*?){MARK}{tag}-END", out, re.S)
        return m.group(1) if m else ""

    # -- steps -----------------------------------------------------------------------

    def running(self) -> list[str]:
        out = self.ssh(HEADER + f"echo {MARK}CFG-BEGIN\nrun show configuration commands\necho {MARK}CFG-END\n")
        return [l.strip() for l in self.between(out, "CFG").splitlines() if l.startswith("set ")]

    def candidate_script(self, render: list[str], running: list[str], tail: str) -> str:
        top = sorted({l.split()[1] for l in running})
        hwids = [l for l in running if re.match(r"set interfaces ethernet \S+ hw-id ", l)]
        body = [f"delete {t}" for t in top] + hwids + render
        return (HEADER + "configure\n" + "\n".join(body) + "\n"
                + f"echo {MARK}CMP-BEGIN\ncompare\necho {MARK}CMP-END\n" + tail)

    def diff(self, render: list[str]) -> str:
        out = self.ssh(self.candidate_script(render, self.running(), "exit discard\n"))
        errs = [l for l in out.splitlines() if re.search(r"Invalid|is not valid|Set failed", l)]
        if errs:
            raise ConfigError("router rejected the render:\n  " + "\n  ".join(errs[:20]))
        d = self.between(out, "CMP").strip()
        return "" if d in ("", "No changes between working and active configurations.") else d

    def prepare(self, render: list[str], files: dict[str, str]) -> None:
        dirs = sorted({m.group(1) for c in render for m in [re.search(r" volume \S+ source '([^']+)'", c)] if m})
        script = "set -e\n" + "".join(f"sudo mkdir -p {shlex.quote(d)}\n" for d in dirs)
        for path, content in files.items():
            script += f"sudo mkdir -p {shlex.quote(os.path.dirname(path))}\n"
            script += f"sudo tee {shlex.quote(path)} >/dev/null <<'HOMELAB_EOF'\n{content.rstrip()}\nHOMELAB_EOF\n"
            if render_vyos.executable(path):
                script += f"sudo chmod 755 {shlex.quote(path)}\n"
        self.ssh(script)
        images = sorted({m.group(1) for c in render for m in [re.search(r"^set container name \S+ image '([^']+)'", c)] if m})
        for img in images:
            have = self.ssh(f"sudo podman image exists {shlex.quote(img)} && echo HAVE || echo MISSING\n")
            if "MISSING" in have:
                self.log(f"   pulling {img.split('@')[0]}")
                out = self.op(f"add container image {img}", timeout=900)
                if "Error" in out:
                    raise ConfigError(f"image pull failed, nothing committed: {img}\n{out.strip()[-300:]}")

    def commit_confirm(self, render: list[str]) -> None:
        out = self.ssh(self.candidate_script(render, self.running(),
                                             f"commit-confirm {self.confirm_minutes} no-prompt\nexit\n"), timeout=1200)
        if re.search(r"Commit failed|\[\[.*\]\] failed", out):
            # commit-confirm arms its reload timer before committing: disarm it (nothing applied)
            self.ssh(HEADER + "configure\nconfirm\nexit\n")
            raise ConfigError("commit failed (nothing applied):\n" + out.strip()[-1500:])

    def health(self, pihole: str) -> list[str]:
        problems = []
        out = self.ssh("/bin/ping -c2 -W3 1.1.1.1 >/dev/null 2>&1 && echo WAN-OK || echo WAN-FAIL\n"
                       f"(dig +short +time=3 +tries=2 @{pihole} one.one.one.one || "
                       f"nslookup one.one.one.one {pihole}) 2>/dev/null | grep -q '1\\.1\\.1\\.1' "
                       "&& echo DNS-OK || echo DNS-FAIL\n")
        if "WAN-OK" not in out:
            problems.append("router can't reach the internet")
        if "DNS-OK" not in out:
            problems.append(f"Pi-hole ({pihole}) not answering")
        if self.t.api_url and self.t.api_key:
            try:
                ctx = ssl.create_default_context()
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # self-signed router cert
                body = f"data={json.dumps({'op': 'showConfig', 'path': ['system', 'host-name']})}&key={self.t.api_key}"
                req = urllib.request.Request(f"{self.t.api_url}/retrieve", data=body.encode(), method="POST")
                with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                    if json.load(r).get("success") is not True:
                        problems.append("router API answered but not successfully")
            except Exception as e:  # noqa: BLE001
                problems.append(f"router API unreachable from here: {e}")
        return problems

    def confirm_and_save(self) -> None:
        out = self.ssh(HEADER + "configure\nconfirm\nsave\nexit\n")
        if re.search(r"error|failed", out, re.I):
            raise ConfigError("confirm/save reported a problem:\n" + out.strip()[-800:])

    # -- orchestration ---------------------------------------------------------------

    def apply(self, render: list[str], files: dict[str, str], pihole: str, dry_run: bool = False,
              health_retries: int = 6, health_wait: int = 10) -> Result:
        res = Result()
        res.diff = self.diff(render)
        res.changed = bool(res.diff)
        if not res.changed:
            res.steps.append("no diff")
            return res
        res.steps.append(f"diff: {len(res.diff.splitlines())} lines")
        if dry_run:
            res.steps.append("dry run: stopped before prepare/commit")
            return res
        self.prepare(render, files)
        res.steps.append("prepared")
        self.commit_confirm(render)
        res.steps.append(f"commit-confirm {self.confirm_minutes}")
        problems: list[str] = []
        for _ in range(health_retries):
            time.sleep(health_wait)
            problems = self.health(pihole)
            if not problems:
                break
        if problems:
            res.steps.append("health FAILED, not confirming: VyOS rolls back by itself: " + "; ".join(problems))
            raise ConfigError(res.steps[-1])
        self.confirm_and_save()
        res.steps.append("confirmed + saved")
        return res
