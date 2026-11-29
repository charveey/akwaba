#!/usr/bin/env bash
# AKWABA — vérification globale de non-régression, SUR LE SERVEUR (Phase 12d).
#
#     ./deploy/verify-all.sh
#
# STRICTEMENT EN LECTURE SEULE : aucune commande ne modifie les conteneurs, la base, Tailscale ni les
# fichiers. Lectures (docker compose ps/exec/logs, SELECT, alembic current/heads/check, sha256sum) et
# requêtes HTTP locales seulement. En cas d'échec, la commande de correction est AFFICHÉE, jamais lancée.
#
# 1. Reprend ./deploy/verify-11a.sh : conteneurs, ports, Nginx, CSP, backend direct, HMAC, heartbeat,
#    dry_run, Funnel 443, Serve 8443.
# 2. Ajoute :
#    - code servi = code du dépôt : frontend monté dans Nginx (un changement de branche peut laisser le
#      conteneur « web » sur un ancien dossier vide) et code de l'image backend ;
#    - Alembic à jour, une seule tête, aucun écart modèle/base ; déclencheurs d'immuabilité présents ;
#    - aucune décision appliquée ; agent et HMAC actifs (lots et identifiant utilisés récemment) ;
#    - V2 : pour chaque Exit Node, heartbeat, mode de blocage (simulate / enforce effectif), liste retenue par
#      le plafond, erreur signalée par l'agent, et en enforce : liste courante réellement appliquée ;
#    - aucun secret de .env dans les réponses publiques ni dans les journaux des conteneurs ;
#      .env non lisible par les autres utilisateurs et non suivi par git.
# shellcheck disable=SC2015  # « test && ok || ko » : ok() renvoie toujours 0.
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1
VERIFY_11A="${VERIFY_11A:-./deploy/verify-11a.sh}"
WEB_URL="${WEB_URL:-http://127.0.0.1:8080}"
WEB_ROOT=/usr/share/nginx/akwaba          # ./frontend monté en lecture seule (docker-compose.yml)
APP_ROOT=/srv                             # alembic.ini, alembic/ et app/ copiés dans l'image (backend/Dockerfile)
TRIGGERS=(audit_logs_no_truncate audit_logs_no_update_delete enforcement_decisions_no_truncate
          enforcement_decisions_no_update_delete expenses_guard payments_guard subscriptions_guard
          blocklist_versions_no_truncate blocklist_versions_no_update_delete)

PASS=0; FAILS=0
ok()   { printf '  \033[32mOK\033[0m     %s\n' "$*"; PASS=$((PASS+1)); }
ko()   { printf '  \033[31mÉCHEC\033[0m  %s\n' "$*"; FAILS=$((FAILS+1)); }
fix()  { printf '         \033[33m→ correction (à lancer soi-même) :\033[0m %s\n' "$*"; }
info() { printf '  \033[2m%s\033[0m\n' "$*"; }
env_value() { grep -E "^$1=" .env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"'"'"; }
TMP="$(mktemp -d)"; chmod 700 "$TMP"
trap 'rm -rf "$TMP"' EXIT

# ---------------------------------------------------------------------------------------------------- 1
printf '\033[1m######## Vérifications du lot 11a\033[0m\n'
"$VERIFY_11A"; rc11a=$?
echo
printf '\033[1m######## Vérifications globales (Phase 12)\033[0m\n'

pg_user="$(env_value POSTGRES_USER)"; pg_db="$(env_value POSTGRES_DB)"
sql() { docker compose exec -T postgres psql -U "$pg_user" -d "$pg_db" -At -v ON_ERROR_STOP=1 -c "$1" 2>/dev/null; }
# Empreinte d'une arborescence : chemins relatifs + contenus, ordre d'octets, sans cache Python.
TREE_DIGEST='find "$@" -type f ! -path "*/__pycache__/*" ! -name "*.pyc" | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -c1-16'

echo "== Code servi = code du dépôt"
host_front="$(cd frontend && sh -c "$TREE_DIGEST" _ .)"
nb_host="$(find frontend -type f | wc -l | tr -d ' ')"
nb_web="$(docker compose exec -T web sh -c "find $WEB_ROOT -type f | wc -l" 2>/dev/null | tr -d ' \r')"
web_front="$(docker compose exec -T web sh -c "cd $WEB_ROOT && $TREE_DIGEST" _ . 2>/dev/null | tr -d '\r')"
if [[ "${nb_web:-0}" == 0 ]]; then
  ko "frontend : le conteneur web ne voit AUCUN fichier ($nb_host dans ./frontend) — montage orphelin après un changement de branche"
  fix "docker compose up -d --force-recreate web"
elif [[ "$web_front" != "$host_front" ]]; then
  ko "frontend : fichiers servis par Nginx ($nb_web) ≠ ./frontend ($nb_host)"
  fix "docker compose up -d --force-recreate web"
else
  ok "frontend servi identique à ./frontend ($nb_host fichiers)"
fi
host_back="$(cd backend && sh -c "$TREE_DIGEST" _ alembic.ini alembic app)"
img_back="$(docker compose exec -T backend sh -c "cd $APP_ROOT && $TREE_DIGEST" _ alembic.ini alembic app 2>/dev/null | tr -d '\r')"
if [[ -n "$img_back" && "$img_back" == "$host_back" ]]; then ok "image backend construite depuis le code du dépôt"
else ko "image backend ≠ code du dépôt (branche changée sans reconstruction ?)"
     fix "docker compose build backend && docker compose up -d backend"; fi
branch="$(git rev-parse --abbrev-ref HEAD 2>/dev/null)"; head="$(git rev-parse --short HEAD 2>/dev/null)"
info "dépôt : branche ${branch:-?} @ ${head:-?}$( [[ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]] && echo ' (modifications locales non commitées)')"

echo "== Base de données et migrations"
alembic() { docker compose exec -T backend alembic "$@" 2>&1 | tr -d '\r'; }
current="$(alembic current | grep -oE '^[0-9a-z_]+( \(head\))?' | tail -n1)"
heads="$(alembic heads | grep -oE '^[0-9a-z_]+' )"
if [[ "$(wc -l <<<"$heads" | tr -d ' ')" != 1 || -z "$heads" ]]; then ko "Alembic : têtes multiples ou illisibles : $(tr '\n' ' ' <<<"$heads")"
elif [[ "$current" == "$heads (head)" ]]; then ok "Alembic à jour : révision $heads (tête unique)"
else ko "Alembic : base en ${current:-?}, code en $heads"; fix "./deploy/deploy-<lot>.sh (sauvegarde puis migration)"; fi
check="$(alembic check)"
if grep -q "No new upgrade operations detected" <<<"$check"; then ok "alembic check : modèles et base identiques"
else ko "alembic check : écart entre les modèles et la base"; info "$(tail -n 3 <<<"$check")"; fi
missing=()
for t in "${TRIGGERS[@]}"; do
  [[ "$(sql "SELECT count(*) FROM pg_trigger WHERE tgname = '$t' AND tgenabled <> 'D'")" == 1 ]] || missing+=("$t")
done
(( ${#missing[@]} == 0 )) && ok "déclencheurs d'immuabilité actifs (${#TRIGGERS[@]}) : paiements, dépenses, abonnements, audit, décisions, listes de blocage" \
  || ko "déclencheurs absents ou désactivés : ${missing[*]}"

echo "== Décisions du réconciliateur (toujours simulées ; le blocage réel passe par les listes ci-dessous)"
bad="$(sql "SELECT count(*) FROM enforcement_decisions WHERE mode <> 'dry_run' OR enforced")"
[[ "$bad" == 0 ]] && ok "toutes les décisions sont simulées (dry_run, enforced=false)" || ko "décisions appliquées ou hors dry_run : ${bad:-illisible}"
info "décisions simulées enregistrées : $(sql "SELECT count(*) FROM enforcement_decisions" || echo ?)"

echo "== Exit Nodes et blocage (V2)"
enforcer="$(docker compose exec -T backend sh -c 'echo "${ENFORCER_ENABLED:-false}"' 2>/dev/null | tr -d '\r')"
info "interrupteur général ENFORCER_ENABLED=${enforcer:-?} (blocage réel seulement pour un noeud en enforce)"
nodes="$(sql "SELECT n.name, n.blocking_mode,
  COALESCE((SELECT EXTRACT(EPOCH FROM now() - max(h.received_at))::int FROM agent_heartbeats h WHERE h.exit_node_id = n.id), -1),
  COALESCE(n.blocklist_applied_mode, ''), COALESCE(n.blocklist_applied_count, -1),
  COALESCE(EXTRACT(EPOCH FROM now() - n.blocklist_reported_at)::int, -1), COALESCE(n.blocklist_error, ''),
  n.blocklist_hold_since IS NOT NULL, COALESCE(n.blocklist_applied_version, ''),
  COALESCE((SELECT v.version FROM blocklist_versions v WHERE v.exit_node_id = n.id AND v.status <> 'held' ORDER BY v.id DESC LIMIT 1), ''),
  COALESCE((SELECT jsonb_array_length(v.entries) FROM blocklist_versions v WHERE v.exit_node_id = n.id AND v.status <> 'held' ORDER BY v.id DESC LIMIT 1), 0)
  FROM exit_nodes n WHERE n.is_active ORDER BY n.name")"
if [[ -z "$nodes" ]]; then
  ko "aucun Exit Node actif lisible en base"
else
  while IFS='|' read -r name mode hb_age ap_mode ap_count rep_age err held ap_ver cur_ver cur_count; do
    [[ -n "$name" ]] || continue
    effective=simulate; [[ "$enforcer" == true && "$mode" == enforce ]] && effective=enforce
    [[ "$hb_age" =~ ^[0-9]+$ ]] && (( hb_age <= 180 )) && ok "$name : heartbeat il y a ${hb_age}s" \
      || ko "$name : aucun heartbeat récent (âge : $hb_age s) — vérifier akwaba-agent sur cet Exit Node"
    info "$name : mode $mode (effectif : $effective), liste servie : $cur_count login(s)"
    if [[ "$held" == t ]]; then
      ko "$name : nouveaux blocages RETENUS par le plafond (BLOCKLIST_MAX_NEW)"
      fix "docker compose exec backend python -m app.cli blocklist show --node $name   (puis release si la liste est correcte)"
    fi
    [[ -n "$err" ]] && ko "$name : l'agent signale une erreur de blocage : $err"
    if [[ "$effective" == enforce ]]; then
      if [[ "$rep_age" =~ ^[0-9]+$ ]] && (( rep_age <= 180 )) && [[ "$ap_mode" == enforce && "$ap_ver" == "$cur_ver" ]]; then
        ok "$name : BLOCAGE RÉEL appliqué par l'agent ($ap_count login(s), rapport il y a ${rep_age}s)"
      else
        ko "$name : l'agent n'applique pas la liste courante en enforce (mode appliqué ${ap_mode:-aucun}, rapport : ${rep_age} s)"
        fix "docker compose exec backend python -m app.cli blocklist show --node $name"
      fi
    elif [[ "$rep_age" == -1 ]]; then
      info "$name : liste de blocage jamais demandée par l'agent (agent antérieur à V2c)"
    else
      info "$name : simulation — l'agent journalise ${ap_count} blocage(s) sans les appliquer (rapport il y a ${rep_age}s)"
    fi
  done <<<"$nodes"
fi

echo "== Agent et HMAC"
age_batch="$(sql "SELECT COALESCE(EXTRACT(EPOCH FROM now() - max(received_at))::int, -1) FROM agent_batches")"
[[ "$age_batch" =~ ^[0-9]+$ ]] && (( age_batch <= 300 )) && ok "dernier lot d'observations reçu il y a ${age_batch}s" \
  || ko "aucun lot récent (âge : ${age_batch:-?} s) — vérifier akwaba-agent sur l'Exit Node"
age_cred="$(sql "SELECT COALESCE(EXTRACT(EPOCH FROM now() - max(last_used_at))::int, -1) FROM agent_credentials WHERE revoked_at IS NULL")"
[[ "$age_cred" =~ ^[0-9]+$ ]] && (( age_cred <= 300 )) && ok "signature HMAC acceptée il y a ${age_cred}s (identifiant actif)" \
  || ko "aucune requête signée acceptée récemment (âge : ${age_cred:-?} s)"
refused="$(docker compose logs --no-color --since 1h backend 2>/dev/null | grep -c 'agent refusé' || true)"
info "refus d'authentification agent sur la dernière heure : ${refused:-0}"

echo "== Secrets"
perm="$(stat -c '%a' .env 2>/dev/null)"
[[ -n "$perm" && "${perm: -1}" == 0 ]] && ok ".env non lisible par les autres utilisateurs ($perm)" \
  || { ko ".env lisible par les autres utilisateurs (${perm:-absent})"; fix "chmod 600 .env"; }
git ls-files --error-unmatch .env >/dev/null 2>&1 && ko ".env est suivi par git" || ok ".env non suivi par git"
patterns="$TMP/secrets"
: >"$patterns"; chmod 600 "$patterns"
for k in SECRET_KEY FIELD_ENCRYPTION_KEY POSTGRES_PASSWORD; do
  v="$(env_value "$k")"; (( ${#v} >= 8 )) && printf '%s\n' "$v" >>"$patterns"
done
if [[ ! -s "$patterns" ]]; then
  ko "secrets de .env illisibles : contrôle de fuite impossible"
else
  for p in / /api/health /api/auth/me /inexistant; do curl -s --max-time 8 "$WEB_URL$p"; echo; done >"$TMP/public"
  grep -qF -f "$patterns" "$TMP/public" && ko "un secret de .env apparaît dans une réponse publique" \
    || ok "aucun secret de .env dans les réponses publiques"
  docker compose logs --no-color --since 24h backend web postgres >"$TMP/logs" 2>/dev/null
  grep -qF -f "$patterns" "$TMP/logs" && ko "un secret de .env apparaît dans les journaux des conteneurs (24 h)" \
    || ok "aucun secret de .env dans les journaux des conteneurs (24 h, $(wc -l <"$TMP/logs" | tr -d ' ') lignes)"
fi

echo "== Sauvegardes (Phase 14a)"
BK_DIR="${BACKUP_DIR:-backups}"
if [[ ! -s "$BK_DIR/config/age-recipients.txt" ]]; then
  info "ATTENTION : sauvegardes automatiques non configurées — ./deploy/backup/setup-server.sh (voir docs)"
else
  # Âges en heures et états lus dans backups/auto/status.json (écrit par backup.sh).
  bk="$(python3 - "$BK_DIR/auto/status.json" <<'PY' 2>/dev/null
import json, sys
from datetime import datetime, timezone
try:
    d = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    d = {}
now = datetime.now(timezone.utc)
for key in ("backup", "offsite", "restore_test"):
    b = d.get(key) or {}
    try:
        age = int((now - datetime.strptime(b["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds() // 3600)
    except (KeyError, ValueError):
        age = -1
    print(key, "true" if b.get("ok") else "false", age)
PY
)"
  read -r _ b_ok b_age <<<"$(grep '^backup ' <<<"$bk")"
  read -r _ o_ok o_age <<<"$(grep '^offsite ' <<<"$bk")"
  read -r _ r_ok r_age <<<"$(grep '^restore_test ' <<<"$bk")"
  if [[ "$b_ok" == true && "${b_age:--1}" -ge 0 && "$b_age" -le 26 ]]; then ok "dernière sauvegarde chiffrée réussie il y a ${b_age} h"
  else ko "aucune sauvegarde réussie depuis 26 h (état : ${b_ok:-?}, âge : ${b_age:-?} h)"; fix "./deploy/backup/backup.sh ; journalctl -u akwaba-backup"; fi
  if [[ -s "$BK_DIR/config/offsite.conf" ]]; then
    if [[ "$o_ok" == true && "${o_age:--1}" -ge 0 && "$o_age" -le 26 ]]; then ok "copie sur l'Exit Node réussie il y a ${o_age} h"
    else ko "copie sur l'Exit Node absente ou en échec (âge : ${o_age:-?} h)"; fix "./deploy/backup/backup.sh (étape 5/5)"; fi
  else
    info "copie sur l'Exit Node : non configurée"
  fi
  if [[ "$r_ok" == true && "${r_age:--1}" -ge 0 && "$r_age" -le 192 ]]; then ok "test de restauration réussi il y a ${r_age} h"
  else ko "aucun test de restauration réussi depuis 8 jours (état : ${r_ok:-?})"; fix "./deploy/backup/backup.sh --test-restore"; fi
  if systemctl is-active --quiet akwaba-backup.timer 2>/dev/null; then ok "minuteur akwaba-backup.timer actif"
  else ko "minuteur akwaba-backup.timer inactif"; fix "sudo systemctl enable --now akwaba-backup.timer"; fi
fi

echo
echo "Vérifications globales : $PASS OK, $FAILS échec(s)."
(( rc11a == 0 )) && echo "Lot 11a : OK" || echo "Lot 11a : échec(s) — voir plus haut."
(( FAILS == 0 && rc11a == 0 ))
