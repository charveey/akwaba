#!/bin/sh
# Installe ou met à jour l'agent Akwaba : utilisateur dédié, code en lecture seule, règle sudoers, unité
# systemd. Ne remplace jamais agent.ini ni never-block s'ils existent. N'active ni ne démarre rien.   Usage : sudo sh install.sh CHEMIN/vers/akwaba_agent
set -eu

[ "$(id -u)" -eq 0 ] || { echo "à lancer en root (sudo)"; exit 1; }
SRC="${1:-}"
if ! { [ -d "$SRC" ] && [ -f "$SRC/__main__.py" ]; }; then
  echo "usage : sudo sh deploy/agent/install.sh agent/akwaba_agent   (depuis la racine du dépôt)"
  echo "attendu : le dossier du paquet akwaba_agent, celui qui contient __main__.py"
  if [ -n "$SRC" ] && [ -d "$SRC" ]; then echo "reçu : $SRC, qui contient :"; ls "$SRC"; fi
  exit 1
fi
HERE="$(cd "$(dirname "$0")" && pwd)"
CT="$(command -v conntrack)" || { echo "conntrack introuvable"; exit 1; }
[ -x /usr/bin/python3 ] || { echo "/usr/bin/python3 introuvable"; exit 1; }

if ! id -u akwaba-agent >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --home-dir /nonexistent \
          --shell /usr/sbin/nologin akwaba-agent
fi

install -d -m 0755 -o root -g root /opt/akwaba-agent
rm -rf /opt/akwaba-agent/akwaba_agent
cp -r "$SRC" /opt/akwaba-agent/akwaba_agent
find /opt/akwaba-agent -name __pycache__ -type d -prune -exec rm -rf {} +
chown -R root:root /opt/akwaba-agent
chmod -R u=rwX,go=rX /opt/akwaba-agent

# La règle (seules commandes autorisées) est identique partout. Les deux lignes Defaults ne font que
# réduire le bruit des journaux : sudo-rs (défaut d'Ubuntu 25.10+) les refuse, elles sont alors omises.
# V2c : l'assistant de blocage, deux commandes exactes (apply, clear), en mode isolé (-I). Il ne touche que
# la table nftables « inet akwaba ».
HELPER="/usr/bin/python3 -I /opt/akwaba-agent/akwaba_agent/enforcer/nft_helper.py"
RULE="akwaba-agent ALL=(root) NOPASSWD: $CT -L -f ipv4, $CT -L -f ipv6, $HELPER apply, $HELPER clear"
command -v nft >/dev/null 2>&1 || echo "attention : nft introuvable — ce noeud ne pourra pas bloquer (apt install nftables)"
TMP="$(mktemp)"
printf 'Defaults:akwaba-agent !requiretty\nDefaults:akwaba-agent !log_allowed\n%s\n' "$RULE" > "$TMP"
if ! visudo -cf "$TMP" >/dev/null 2>&1; then
  printf '%s\n' "$RULE" > "$TMP"
  visudo -cf "$TMP" >/dev/null || { echo "règle sudoers invalide, abandon"; rm -f "$TMP"; exit 1; }
  echo "sudo-rs détecté : règle installée sans les options de journalisation (Defaults)"
fi
install -m 0440 -o root -g root "$TMP" /etc/sudoers.d/akwaba-agent
rm -f "$TMP"

install -d -m 0755 -o root -g root /etc/akwaba-agent
[ -f /etc/akwaba-agent/agent.ini ] || install -m 0644 -o root -g root "$HERE/agent.ini" /etc/akwaba-agent/agent.ini
[ -f /etc/akwaba-agent/never-block ] || install -m 0644 -o root -g root "$HERE/never-block" /etc/akwaba-agent/never-block

install -m 0644 -o root -g root "$HERE/akwaba-agent.service" /etc/systemd/system/akwaba-agent.service
systemctl daemon-reload

echo "installé. Rien n'est activé ni démarré."
