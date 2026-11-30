"""V2c : application de la liste de blocage servie par le backend (une étape par cycle de l'agent).

- Le backend décide QUI (logins) et le MODE (simulate / enforce). L'agent trouve tous les appareils de ces
  logins dans `tailscale status` (par identifiant d'utilisateur, puis par login) et fait appliquer leurs
  adresses par l'assistant root (nft_helper.py), seulement si elles changent ou toutes les 10 minutes.
- Troisième clé, locale : `enforce_allowed` (agent.ini). À `no`, l'agent ne bloque jamais, quoi que dise le
  backend, et le signale (erreur enforce_not_allowed).
- Backend injoignable : la dernière liste reçue (enregistrée sur disque) continue d'être appliquée, y compris
  après un redémarrage. L'arrêt de l'agent laisse la table en place (coupure locale : nft_helper.py clear).
- En simulate : rien n'est bloqué ; si une table avait été posée, elle est retirée. Le journal indique combien
  de logins seraient bloqués, seulement quand ce nombre change. Aucun login n'est écrit dans le journal.
- Le rapport au backend ne contient que des versions, des comptes et une catégorie d'erreur.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Set, Tuple

from akwaba_agent.heartbeat import write_atomic

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nft_helper.py")
HELPER_PYTHON = "/usr/bin/python3"
REAPPLY_SECONDS = 600
MAX_ENTRIES = 10_000
_VERSION_RE = re.compile(r"^[0-9a-f]{64}$")
_CATEGORY_RE = re.compile(r"^[a-z0-9_]{1,40}$")
MODES = ("simulate", "enforce")


@dataclass(frozen=True)
class Entry:
    login_name: str
    tailscale_user_id: Optional[int]


@dataclass(frozen=True)
class Blocklist:
    mode: str
    version: str
    entries: Tuple[Entry, ...]
    held: bool = False

    def to_json(self) -> dict:
        return {"mode": self.mode, "version": self.version, "held": self.held,
                "entries": [{"login_name": e.login_name, "tailscale_user_id": e.tailscale_user_id}
                            for e in self.entries]}


def parse_blocklist(data) -> Optional[Blocklist]:
    """Réponse du backend (ou état enregistré). Toute anomalie : None, la liste précédente reste en vigueur."""
    if not isinstance(data, dict):
        return None
    mode, version, entries, held = data.get("mode"), data.get("version"), data.get("entries"), data.get("held", False)
    if mode not in MODES or not isinstance(version, str) or not _VERSION_RE.match(version):
        return None
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES or not isinstance(held, bool):
        return None
    out = []
    for e in entries:
        if not isinstance(e, dict):
            return None
        login, uid = e.get("login_name"), e.get("tailscale_user_id")
        if not isinstance(login, str) or not 0 < len(login) <= 256:
            return None
        if uid is not None and (not isinstance(uid, int) or isinstance(uid, bool)):
            return None
        out.append(Entry(login, uid))
    return Blocklist(mode, version, tuple(out), held)


def resolve(entries, status) -> Set[str]:
    """Toutes les adresses de tous les appareils des logins listés (identifiant d'utilisateur, puis login)."""
    wanted_ids: Set[int] = set()
    by_login: Dict[str, Set[int]] = {}
    for uid, login in status.users.items():
        by_login.setdefault(login.lower(), set()).add(uid)
    for e in entries:
        if e.tailscale_user_id is not None:
            wanted_ids.add(e.tailscale_user_id)
        wanted_ids |= by_login.get(e.login_name.lower(), set())
    ips: Set[str] = set()
    for peer in status.peers:
        if peer.user_id is not None and peer.user_id in wanted_ids:
            ips.update(peer.ips)
    return ips


def run_helper(command: str, payload: Optional[dict] = None, run: Callable = subprocess.run) -> dict:
    """Lance l'assistant root par sudo (règle exacte). Renvoie {"ok": ...} ou {"ok": False, "error": cat}."""
    cmd = ["sudo", "-n", HELPER_PYTHON, "-I", HELPER, command]
    try:
        proc = run(cmd, input=json.dumps(payload) if payload is not None else "", stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL, universal_newlines=True, timeout=60)
    except FileNotFoundError:
        return {"ok": False, "error": "helper_missing"}
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "error": "helper_failed"}
    lines = (proc.stdout or "").strip().splitlines()
    try:
        out = json.loads(lines[-1]) if lines else None
    except ValueError:
        out = None
    if not isinstance(out, dict) or not isinstance(out.get("ok"), bool):
        return {"ok": False, "error": "helper_failed"}
    if not out["ok"]:
        err = out.get("error")
        return {"ok": False, "error": err if isinstance(err, str) and _CATEGORY_RE.match(err) else "helper_failed"}
    return out


class Enforcer:
    def __init__(self, sender, status: Callable, state_path: Optional[str], enforce_allowed: bool = True,
                 helper: Callable = run_helper, mono: Callable[[], float] = time.monotonic,
                 log: Callable[[str], object] = print) -> None:
        self._sender, self._status, self._path = sender, status, state_path
        self.enforce_allowed = enforce_allowed
        self._helper, self._mono, self._log = helper, mono, log
        self.blocklist: Optional[Blocklist] = None
        self.applied_version: Optional[str] = None
        self.applied_mode: Optional[str] = None
        self.applied_count: Optional[int] = None
        self.error: Optional[str] = None
        self.table_present = False             # une table a pu être posée (persisté : survit au redémarrage)
        self._applied_ips: Optional[Set[str]] = None   # jamais appliqué dans ce processus : None
        self._last_apply: Optional[float] = None
        self._last_log: Optional[tuple] = None
        self._load()

    # ------------------------------------------------------------------ état sur disque
    def _load(self) -> None:
        if not self._path or not os.path.exists(self._path):
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError, UnicodeDecodeError):
            self._log("blocage : état illisible, ignoré")
            return
        if isinstance(data, dict):
            self.blocklist = parse_blocklist(data.get("blocklist"))
            self.table_present = data.get("table_present") is True
            applied = data.get("applied")
            if isinstance(applied, dict) and applied.get("mode") in MODES \
                    and isinstance(applied.get("version"), str) and _VERSION_RE.match(applied["version"]) \
                    and isinstance(applied.get("count"), int) and not isinstance(applied.get("count"), bool):
                # Premier rapport après un redémarrage : l'état réellement en place (la table survit).
                self.applied_version, self.applied_mode = applied["version"], applied["mode"]
                self.applied_count = applied["count"]

    def _save(self) -> None:
        if not self._path:
            return
        try:
            applied = None if self.applied_version is None else {
                "version": self.applied_version, "mode": self.applied_mode, "count": self.applied_count}
            write_atomic(self._path, {"blocklist": self.blocklist.to_json() if self.blocklist else None,
                                      "table_present": self.table_present, "applied": applied})
        except OSError:
            self.error = self.error or "state_write_failed"

    def report(self) -> dict:
        return {"schema": 1, "applied_version": self.applied_version, "applied_mode": self.applied_mode,
                "applied_count": self.applied_count, "error": self.error}

    # ------------------------------------------------------------------ cycle
    def step(self) -> None:
        data, _fail = self._sender.blocklist(self.report())
        if data is not None:
            received = parse_blocklist(data)
            if received is None:
                self._note("blocage : réponse du backend invalide, liste précédente conservée")
            elif received != self.blocklist:
                self.blocklist = received
                self._save()
        lst = self.blocklist
        if lst is None:
            return                              # jamais reçu de liste : rien n'a pu être posé
        if lst.mode == "enforce" and self.enforce_allowed:
            self._enforce(lst)
        else:
            self._simulate(lst, refused=lst.mode == "enforce")

    def _enforce(self, lst: Blocklist) -> None:
        status = self._status()
        if not getattr(status, "ok", False):
            self.error = "status_failed"        # la table en place reste : on ne débloque pas à l'aveugle
            return
        ips = resolve(lst.entries, status)
        now = self._mono()
        due = self._applied_ips is None or ips != self._applied_ips or self._last_apply is None \
            or now - self._last_apply >= REAPPLY_SECONDS
        if due:
            out = self._helper("apply", {"addresses": sorted(ips)})
            if not out.get("ok"):
                self.error = out.get("error", "helper_failed")
                self._note("blocage : ÉCHEC de l'application (%s), table précédente conservée" % self.error)
                return
            if self._applied_ips != ips:
                self._note("blocage RÉEL : %d login(s), %d adresse(s) bloquée(s), %s exclue(s), version %s"
                           % (len(lst.entries), out.get("count", 0), out.get("excluded", 0), lst.version[:12]))
            self._applied_ips, self._last_apply = ips, now
            if not self.table_present:
                self.table_present = True
                self._save()
        self._set_applied(lst.version, "enforce", len(lst.entries))
        self.error = None

    def _simulate(self, lst: Blocklist, refused: bool) -> None:
        if self.table_present:
            out = self._helper("clear", None)
            if not out.get("ok"):
                self.error = out.get("error", "helper_failed")
                self._note("blocage : ÉCHEC du retrait de la table (%s)" % self.error)
                return
            self.table_present, self._applied_ips = False, None
            self._save()
            self._note("blocage : table retirée, plus aucun blocage réel")
        self._set_applied(lst.version, "simulate", len(lst.entries))
        self.error = "enforce_not_allowed" if refused else None
        key = ("simulate", len(lst.entries), refused)
        if key != self._last_log:
            self._last_log = key
            self._log("simulation : bloquerait %d login(s)%s" % (
                len(lst.entries), " (enforce demandé par le backend, refusé : enforce_allowed = no)" if refused else ""))

    def _set_applied(self, version: str, mode: str, count: int) -> None:
        if (version, mode, count) != (self.applied_version, self.applied_mode, self.applied_count):
            self.applied_version, self.applied_mode, self.applied_count = version, mode, count
            self._save()

    def _note(self, line: str) -> None:
        self._last_log = None
        self._log(line)
