"""Assistant root du blocage (V2c). Seul programme que l'agent peut lancer en root pour bloquer.

Lancé UNIQUEMENT ainsi (règle sudoers exacte, mode isolé : aucune variable d'environnement ni fichier de
l'utilisateur n'est pris en compte) :

    sudo -n /usr/bin/python3 -I /opt/akwaba-agent/akwaba_agent/enforcer/nft_helper.py apply   < {"addresses": [...]}
    sudo -n /usr/bin/python3 -I /opt/akwaba-agent/akwaba_agent/enforcer/nft_helper.py clear

Coupure locale d'urgence, sur l'Exit Node (sans le backend) :
    sudo /usr/bin/python3 -I /opt/akwaba-agent/akwaba_agent/enforcer/nft_helper.py clear

Garanties :
- seules des adresses Tailscale (100.64.0.0/10, fd7a:115c:a1e0::/48) sont acceptées ; une seule adresse
  invalide fait refuser TOUTE la liste (rien n'est modifié) ;
- jamais les adresses de cet Exit Node (`tailscale ip`) ni celles de /etc/akwaba-agent/never-block ;
- au plus MAX_ADDRESSES adresses ;
- ne touche QUE la table `inet akwaba`, remplacée en une transaction nft atomique ; les règles de Tailscale
  (et toute autre table) ne sont ni lues, ni vidées, ni modifiées ;
- la table bloque le trafic de ces adresses entrant par tailscale0 vers l'extérieur du tailnet (usage de
  l'Exit Node), IPv4 et IPv6, connexions déjà ouvertes comprises. Le reste du tailnet n'est pas touché.

Sortie : une ligne JSON {"ok": true, ...} ou {"ok": false, "error": "<catégorie>"} ; code 0 ou 1.
Bibliothèque standard seulement, compatible Python 3.9 : ce fichier est exécuté seul (`python3 -I`).
"""
import ipaddress
import json
import os
import subprocess
import sys

TABLE = "akwaba"
IFACE = "tailscale0"
MAX_ADDRESSES = 1000
MAX_INPUT = 256 * 1024
TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
NEVER_BLOCK = "/etc/akwaba-agent/never-block"
SAFE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


class HelperError(Exception):
    def __init__(self, category):
        super().__init__(category)
        self.category = category


def _env():
    return {"PATH": SAFE_PATH, "LC_ALL": "C"}


def parse_addresses(raw):
    """Liste d'adresses Tailscale, dédoublonnées et triées. Toute anomalie refuse l'ensemble."""
    if not isinstance(raw, dict) or set(raw) != {"addresses"} or not isinstance(raw["addresses"], list):
        raise HelperError("invalid_input")
    if len(raw["addresses"]) > MAX_ADDRESSES:
        raise HelperError("too_many")
    out = set()
    for item in raw["addresses"]:
        if not isinstance(item, str):
            raise HelperError("invalid_address")
        try:
            ip = ipaddress.ip_address(item.strip())
        except ValueError:
            raise HelperError("invalid_address")
        if ip not in (TAILNET_V4 if ip.version == 4 else TAILNET_V6):
            raise HelperError("not_tailnet_address")
        out.add(ip)
    return sorted(out, key=lambda a: (a.version, int(a)))


def read_never_block(path=NEVER_BLOCK):
    """Adresses à ne jamais bloquer (une par ligne, # commentaire). Fichier absent : aucune."""
    if not os.path.exists(path):
        return set()
    out = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                text = line.split("#", 1)[0].strip()
                if text:
                    out.add(ipaddress.ip_address(text))
    except (OSError, ValueError, UnicodeDecodeError):
        raise HelperError("never_block_invalid")
    return out


def own_addresses(run=subprocess.run):
    """Adresses Tailscale de cet Exit Node. Illisibles : refus (on ne bloque pas à l'aveugle)."""
    try:
        proc = run(["tailscale", "ip"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   universal_newlines=True, timeout=15, env=_env())
    except (OSError, subprocess.SubprocessError):
        raise HelperError("tailscale_ip_failed")
    if proc.returncode != 0:
        raise HelperError("tailscale_ip_failed")
    try:
        out = {ipaddress.ip_address(x.strip()) for x in proc.stdout.split() if x.strip()}
    except ValueError:
        raise HelperError("tailscale_ip_failed")
    if not out:
        raise HelperError("tailscale_ip_failed")
    return out


def build_script(addresses):
    """Script nft : (re)crée la table d'un bloc, atomiquement. Liste vide : la table est supprimée."""
    lines = ["table inet %s" % TABLE, "delete table inet %s" % TABLE]
    if not addresses:
        return "\n".join(lines) + "\n"
    v4 = [str(a) for a in addresses if a.version == 4]
    v6 = [str(a) for a in addresses if a.version == 6]
    lines.append("table inet %s {" % TABLE)
    for name, kind, items in (("blocked4", "ipv4_addr", v4), ("blocked6", "ipv6_addr", v6)):
        lines.append("  set %s {" % name)
        lines.append("    type %s" % kind)
        if items:
            lines.append("    elements = { %s }" % ", ".join(items))
        lines.append("  }")
    lines += [
        "  chain forward {",
        "    type filter hook forward priority filter - 10; policy accept;",
        '    iifname "%s" ip saddr @blocked4 ip daddr != %s counter drop' % (IFACE, TAILNET_V4),
        '    iifname "%s" ip6 saddr @blocked6 ip6 daddr != %s counter drop' % (IFACE, TAILNET_V6),
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def run_nft(script, run=subprocess.run):
    try:
        proc = run(["nft", "-f", "-"], input=script, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                   universal_newlines=True, timeout=30, env=_env())
    except (OSError, subprocess.SubprocessError):
        raise HelperError("nft_failed")
    if proc.returncode != 0:
        raise HelperError("nft_failed")


def apply(stdin_text, run=subprocess.run, never_block_path=NEVER_BLOCK):
    if len(stdin_text) > MAX_INPUT:
        raise HelperError("invalid_input")
    try:
        raw = json.loads(stdin_text)
    except ValueError:
        raise HelperError("invalid_input")
    requested = parse_addresses(raw)
    protected = read_never_block(never_block_path) | own_addresses(run)
    kept = [a for a in requested if a not in protected]
    run_nft(build_script(kept), run)
    return {"ok": True, "count": len(kept), "excluded": len(requested) - len(kept)}


def clear(run=subprocess.run):
    run_nft(build_script([]), run)
    return {"ok": True, "count": 0}


def main(argv=None, stdin=None, run=subprocess.run, never_block_path=NEVER_BLOCK):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv == ["apply"]:
            result = apply((stdin or sys.stdin).read(MAX_INPUT + 1), run, never_block_path)
        elif argv == ["clear"]:
            result = clear(run)
        else:
            raise HelperError("usage")
    except HelperError as exc:
        print(json.dumps({"ok": False, "error": exc.category}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
