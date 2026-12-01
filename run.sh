#!/bin/bash
# Édition quotidienne du thread, tout en Docker (n'utilise pas le Ruby/Python système).
#   ./run.sh            -> génère le post, build Jekyll, déploie vers nginx
#   ./run.sh --dry-run  -> affiche le post généré, ne touche à rien
#
# Cron (7h05 chaque matin) :
#   5 7 * * * /home/andykw/newsletter-digest/run.sh >> /home/andykw/newsletter-digest/data/cron.log 2>&1
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
SITE="${THREAD_SITE:-$HOME/thread.just-go.dev}"       # source Jekyll du thread
DEPLOY="${THREAD_DEPLOY:-/var/www/html/thread.just-go.dev}"  # racine servie par nginx
JEKYLL_IMAGE="${JEKYLL_IMAGE:-jekyll/jekyll:4.2.2}"

[[ -f "$DIR/.env" ]] || { echo "Erreur : $DIR/.env introuvable (copier .env.example)." >&2; exit 1; }
mkdir -p "$DIR/data"

# 1) Générer le post Markdown (écrit dans $SITE/_posts via le volume monté).
docker build -q -t thread-digest "$DIR" >/dev/null
# timeout global : si IMAP/API traîne (throttling), on coupe à 12 min plutôt que de hang.
timeout 720 docker run --rm \
    -u "$(id -u):$(id -g)" -e HOME=/tmp \
    --env-file "$DIR/.env" \
    -v "$DIR/data:/app/data" \
    -v "$SITE:/app/site" \
    thread-digest "$@"

# En dry-run : on s'arrête là.
for a in "$@"; do [[ "$a" == "--dry-run" ]] && exit 0; done

# 2) Build Jekyll dans Docker (JEKYLL_UID/GID => fichiers possédés par toi).
timeout 300 docker run --rm \
    -e JEKYLL_UID="$(id -u)" -e JEKYLL_GID="$(id -g)" \
    -v "$SITE:/srv/jekyll" \
    "$JEKYLL_IMAGE" jekyll build

# 3) Déployer le site construit vers la racine nginx.
mkdir -p "$DEPLOY"
rsync -a --delete "$SITE/_site/" "$DEPLOY/"
echo "Déployé vers $DEPLOY"

# 4) Versionner les posts générés et pousser sur GitHub.
#    Un échec ici (réseau, GitHub) ne fait pas échouer le job : le site est déjà déployé,
#    et le post sera rattrapé au prochain run (git add prend tout ce qui n'est pas commité).
if [[ -n "$(git -C "$SITE" status --porcelain -- _posts)" ]]; then
    {
        git -C "$SITE" add -- _posts &&
        git -C "$SITE" commit -q -m "Édition du $(date +%Y-%m-%d)${1:+ ($1)}" -- _posts &&
        timeout 120 git -C "$SITE" push -q &&
        echo "Posts commités et poussés."
    } || echo "Attention : commit/push des posts échoué (sera retenté au prochain run)." >&2
fi
