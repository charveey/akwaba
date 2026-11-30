"""V2c : assistant root du blocage (nft_helper.py). Validation, script nft, et vrai nftables en espace réseau isolé."""
import io
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from akwaba_agent.enforcer import nft_helper as h

HELPER = Path(h.__file__)
OWN = "100.99.61.87\nfd7a:115c:a1e0::99\n"


class Proc:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout = rc, out


def fake_run(calls, nft_rc=0, own=OWN, own_rc=0):
    def run(cmd, **kw):
        calls.append((cmd, kw.get("input"), kw.get("env")))
        if cmd[0] == "tailscale":
            return Proc(own_rc, own)
        return Proc(nft_rc)
    return run


def ips(*xs):
    return [ipaddress.ip_address(x) for x in xs]


# ------------------------------------------------------------------ validation

def test_only_tailscale_addresses_are_accepted():
    assert h.parse_addresses({"addresses": ["100.70.1.3", "100.70.1.2", "100.70.1.2", "fd7a:115c:a1e0::5"]}) == \
        ips("100.70.1.2", "100.70.1.3", "fd7a:115c:a1e0::5")
    for bad, cat in [("8.8.8.8", "not_tailnet_address"), ("192.168.1.10", "not_tailnet_address"),
                     ("100.128.0.1", "not_tailnet_address"), ("2001:db8::1", "not_tailnet_address"),
                     ("100.70.1.0/24", "invalid_address"), ("pas-une-ip", "invalid_address"), (5, "invalid_address")]:
        with pytest.raises(h.HelperError) as exc:
            h.parse_addresses({"addresses": ["100.70.1.2", bad]})        # une seule mauvaise : tout est refusé
        assert exc.value.category == cat, bad


@pytest.mark.parametrize("raw", [[], {"addresses": "100.70.1.2"}, {"addresses": [], "extra": 1}, {}, None])
def test_malformed_input_is_refused(raw):
    with pytest.raises(h.HelperError) as exc:
        h.parse_addresses(raw)
    assert exc.value.category == "invalid_input"


def test_size_limit():
    many = ["100.70.%d.%d" % (i // 250, i % 250 + 1) for i in range(h.MAX_ADDRESSES + 1)]
    with pytest.raises(h.HelperError) as exc:
        h.parse_addresses({"addresses": many})
    assert exc.value.category == "too_many"


def test_never_block_file(tmp_path):
    f = tmp_path / "never-block"
    assert h.read_never_block(str(f)) == set()
    f.write_text("# commentaire\n100.126.200.88   # Oracle\n\n100.95.202.15\n")
    assert h.read_never_block(str(f)) == set(ips("100.126.200.88", "100.95.202.15"))
    f.write_text("100.126.200.88\nn'importe quoi\n")
    with pytest.raises(h.HelperError) as exc:
        h.read_never_block(str(f))
    assert exc.value.category == "never_block_invalid"


def test_own_addresses_are_required():
    for kw in ({"own_rc": 1}, {"own": ""}, {"own": "garbage"}):
        with pytest.raises(h.HelperError) as exc:
            h.own_addresses(fake_run([], **kw))
        assert exc.value.category == "tailscale_ip_failed"


# ------------------------------------------------------------------ apply / clear

def test_apply_excludes_own_and_never_block_addresses(tmp_path):
    nb = tmp_path / "never-block"
    nb.write_text("100.126.200.88\n100.95.202.15\n100.85.214.5\n")
    calls = []
    out = h.apply(json.dumps({"addresses": ["100.70.1.2", "100.99.61.87", "100.95.202.15", "fd7a:115c:a1e0::99",
                                            "fd7a:115c:a1e0::7"]}), fake_run(calls), str(nb))
    assert out == {"ok": True, "count": 2, "excluded": 3}
    script = calls[-1][1]
    assert calls[-1][0] == ["nft", "-f", "-"]
    assert "100.70.1.2" in script and "fd7a:115c:a1e0::7" in script
    assert "100.99.61.87" not in script and "100.95.202.15" not in script and "fd7a:115c:a1e0::99" not in script
    assert calls[-1][2] == {"PATH": h.SAFE_PATH, "LC_ALL": "C"}          # environnement maîtrisé


def test_script_only_touches_its_own_table():
    script = h.build_script(ips("100.70.1.2", "fd7a:115c:a1e0::7"))
    lines = [line.strip() for line in script.splitlines() if line.strip()]
    assert lines[:2] == ["table inet akwaba", "delete table inet akwaba"]
    tables = {line.rstrip(" {").split()[-1] for line in lines if line.startswith(("table ", "delete table "))}
    assert tables == {"akwaba"}
    assert "flush ruleset" not in script and "ip filter" not in script
    assert 'iifname "tailscale0" ip saddr @blocked4 ip daddr != 100.64.0.0/10 counter drop' in script
    assert 'iifname "tailscale0" ip6 saddr @blocked6 ip6 daddr != fd7a:115c:a1e0::/48 counter drop' in script


def test_empty_list_and_clear_remove_the_table():
    assert h.build_script([]) == "table inet akwaba\ndelete table inet akwaba\n"
    calls = []
    assert h.clear(fake_run(calls)) == {"ok": True, "count": 0}
    assert calls[-1][1] == "table inet akwaba\ndelete table inet akwaba\n"


def test_nft_failure_is_reported():
    with pytest.raises(h.HelperError) as exc:
        h.apply('{"addresses": ["100.70.1.2"]}', fake_run([], nft_rc=1), "/nonexistent")
    assert exc.value.category == "nft_failed"


@pytest.mark.parametrize("argv,stdin,expected", [
    (["apply"], '{"addresses": ["100.70.1.2"]}', {"ok": True, "count": 1, "excluded": 0}),
    (["clear"], "", {"ok": True, "count": 0}),
    (["apply"], "{", {"ok": False, "error": "invalid_input"}),
    (["apply"], '{"addresses": ["8.8.8.8"]}', {"ok": False, "error": "not_tailnet_address"}),
    (["flush"], "", {"ok": False, "error": "usage"}),
    ([], "", {"ok": False, "error": "usage"}),
    (["apply", "extra"], "", {"ok": False, "error": "usage"}),
])
def test_main_prints_one_json_line(capsys, argv, stdin, expected):
    rc = h.main(argv, io.StringIO(stdin), fake_run([]), "/nonexistent")
    assert json.loads(capsys.readouterr().out) == expected
    assert rc == (0 if expected["ok"] else 1)


def test_the_helper_is_self_contained_and_python39_compatible():
    """Lancé seul en `python3 -I` : bibliothèque standard seulement, aucun import du paquet, syntaxe 3.9."""
    import ast
    src = HELPER.read_text()
    tree = ast.parse(src, feature_version=(3, 9))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert imported <= {"ipaddress", "json", "os", "subprocess", "sys"}, imported
    res = subprocess.run([sys.executable, "-I", str(HELPER), "nope"], capture_output=True, text=True)
    assert res.returncode == 1 and json.loads(res.stdout) == {"ok": False, "error": "usage"}


# ------------------------------------------------------------------ vrai nftables (espace réseau isolé)

def _can_netns():
    if os.geteuid() != 0 or not shutil.which("nft") or not shutil.which("ip"):
        return False
    name = "akp" + uuid.uuid4().hex[:6]
    ok = subprocess.run(["ip", "netns", "add", name], capture_output=True).returncode == 0
    if ok:
        subprocess.run(["ip", "netns", "del", name], capture_output=True)
    return ok


netns = pytest.mark.skipif(not _can_netns(), reason="root, nft et ip netns requis")


class Topology:
    """client(s) ── tailscale0 [routeur] wan0 ── internet, comme un Exit Node."""

    def __init__(self):
        tag = uuid.uuid4().hex[:5]
        self.r, self.w, self.c1, self.c2 = ("ak%s%s" % (n, tag) for n in "rwab")
        self.ns = [self.r, self.w, self.c1, self.c2]
        for ns in self.ns:
            self.sh(["ip", "netns", "add", ns])
        self.sh(["ip", "link", "add", "brx" + tag, "type", "bridge"], self.r)
        bridge = "brx" + tag
        # Les deux clients arrivent par la même interface « tailscale0 » du routeur (un pont).
        self.sh(["ip", "link", "set", bridge, "name", "tailscale0"], self.r)
        for ns, ip in ((self.c1, "100.70.1.2"), (self.c2, "100.70.1.3")):
            self.sh(["ip", "link", "add", "eth0", "type", "veth", "peer", "name", "p" + ns[-6:]], ns)
            self.sh(["ip", "link", "set", "p" + ns[-6:], "netns", self.r], ns)
            self.sh(["ip", "link", "set", "p" + ns[-6:], "master", "tailscale0", "up"], self.r)
            self.sh(["ip", "addr", "add", ip + "/10", "dev", "eth0"], ns)
            self.sh(["ip", "link", "set", "eth0", "up"], ns)
            self.sh(["ip", "link", "set", "lo", "up"], ns)
            self.sh(["ip", "route", "add", "default", "via", "100.64.0.1"], ns)
        self.sh(["ip", "addr", "add", "100.64.0.1/10", "dev", "tailscale0"], self.r)
        self.sh(["ip", "link", "set", "tailscale0", "up"], self.r)
        self.sh(["ip", "link", "add", "wan0", "type", "veth", "peer", "name", "eth0"], self.r)
        self.sh(["ip", "link", "set", "eth0", "netns", self.w], self.r)
        self.sh(["ip", "addr", "add", "198.51.100.1/24", "dev", "wan0"], self.r)
        self.sh(["ip", "link", "set", "wan0", "up"], self.r)
        self.sh(["ip", "addr", "add", "198.51.100.2/24", "dev", "eth0"], self.w)
        self.sh(["ip", "link", "set", "eth0", "up"], self.w)
        self.sh(["ip", "route", "add", "100.64.0.0/10", "via", "198.51.100.1"], self.w)
        self.sh(["sysctl", "-qw", "net.ipv4.ip_forward=1"], self.r)
        for ns in (self.r, self.w):
            self.sh(["ip", "link", "set", "lo", "up"], ns)
        # Écouteurs TCP : « internet » (198.51.100.2) et le noeud lui-même sur le tailnet (100.64.0.1).
        self.servers = [self._listen(self.w, "198.51.100.2"), self._listen(self.r, "100.64.0.1")]

    def _listen(self, ns, ip):
        code = ("import socket\ns=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
                "s.bind((%r,8080));s.listen(16)\nwhile True:\n c,_=s.accept();c.close()\n" % ip)
        proc = subprocess.Popen(["ip", "netns", "exec", ns, sys.executable, "-c", code])
        for _ in range(50):
            if self.sh(["ss", "-ltn"], ns, check=False).stdout.count(":8080"):
                break
            import time
            time.sleep(0.05)
        return proc

    def sh(self, cmd, ns=None, check=True, **kw):
        full = (["ip", "netns", "exec", ns] if ns else []) + cmd
        return subprocess.run(full, check=check, capture_output=True, text=True, **kw)

    def ping(self, ns, dst="198.51.100.2"):
        """Connexion TCP réelle (pas de `ping` dans tous les environnements)."""
        code = "import socket;socket.create_connection((%r,8080),timeout=1).close()" % dst
        return self.sh([sys.executable, "-c", code], ns, check=False).returncode == 0

    def run_in_router(self, cmd, **kw):
        if cmd[0] == "tailscale":
            return Proc(0, "100.64.0.1\n")
        return self.sh(cmd, self.r, check=False, input=kw.get("input"))

    def close(self):
        for proc in getattr(self, "servers", []):
            proc.kill()
            proc.wait()
        for ns in self.ns:
            subprocess.run(["ip", "netns", "del", ns], capture_output=True)


@pytest.fixture
def topo():
    t = Topology()
    yield t
    t.close()


@netns
def test_real_nftables_blocks_exit_traffic_of_listed_clients_only(topo):
    # Une table « Tailscale » préexistante, qui doit survivre intacte.
    topo.sh(["nft", "-f", "-"], topo.r, input="table ip filter {\n chain ts-forward {\n }\n}\n")
    assert topo.ping(topo.c1) and topo.ping(topo.c2)

    out = h.apply('{"addresses": ["100.70.1.2"]}', topo.run_in_router, "/nonexistent")
    assert out == {"ok": True, "count": 1, "excluded": 0}
    assert not topo.ping(topo.c1), "le client bloqué ne doit plus sortir par l'Exit Node"
    assert topo.ping(topo.c2), "un client non listé n'est pas touché"
    assert topo.ping(topo.c1, "100.64.0.1"), "le tailnet (le noeud lui-même) reste joignable"
    tables = topo.sh(["nft", "list", "tables"], topo.r).stdout
    assert "table ip filter" in tables and "table inet akwaba" in tables
    assert "ts-forward" in topo.sh(["nft", "list", "table", "ip", "filter"], topo.r).stdout

    h.apply('{"addresses": ["100.70.1.3"]}', topo.run_in_router, "/nonexistent")     # remplacement atomique
    assert topo.ping(topo.c1) and not topo.ping(topo.c2)

    h.clear(topo.run_in_router)
    assert topo.ping(topo.c1) and topo.ping(topo.c2)
    tables = topo.sh(["nft", "list", "tables"], topo.r).stdout
    assert "akwaba" not in tables and "table ip filter" in tables


@netns
def test_real_nftables_never_blocks_the_node_or_never_block_entries(topo, tmp_path):
    nb = tmp_path / "never-block"
    nb.write_text("100.70.1.2\n")
    out = h.apply('{"addresses": ["100.70.1.2", "100.64.0.1"]}', topo.run_in_router, str(nb))
    assert out == {"ok": True, "count": 0, "excluded": 2}
    assert topo.ping(topo.c1)
    assert "akwaba" not in topo.sh(["nft", "list", "tables"], topo.r).stdout
