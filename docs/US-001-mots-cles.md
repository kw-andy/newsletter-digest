# US-001 — Mots-clés de suivi dans le digest

**Statut :** à affiner (rédigée le 2026-12-01, à reprendre le 2026-12-02)
**Projet :** newsletter-digest → thread.just-go.dev

## User story

**En tant que** lecteur du thread,
**je veux** définir une liste de mots-clés (sujets, personnes, pays, entreprises…)
que le digest repère dans mes newsletters,
**afin de** ne rien rater sur les sujets que je suis, et de les voir mis en avant
dans l'édition.

## Contexte

Aujourd'hui, le modèle choisit les deux news de chaque newsletter d'après le brief
général de `prompt.txt` (Chine/Asie, géopolitique, journalisme d'investigation,
mandarin, idées). Je ne peux pas lui dire « si une newsletter parle de X,
c'est ça que je veux voir ».

## Critères d'acceptation (proposition)

1. Les mots-clés se configurent dans `config.yaml` (ex. `keywords: [Taiwan, Xi Jinping, semi-conducteurs]`),
   sans toucher au code ni au prompt.
2. Quand une newsletter contient un mot-clé, la news qui le concerne fait partie
   de ses deux items, en priorité sur les autres.
3. L'item garde la trace du ou des mots-clés trouvés (champ `keywords` dans le post).
4. Le site affiche ces mots-clés sur l'item (badge ou étiquette).
5. Le log du job indique quels mots-clés ont été trouvés, et dans quelles newsletters.
6. Sans mots-clés configurés, le digest se comporte exactement comme aujourd'hui.

## Questions ouvertes (à trancher demain)

- **Effet d'un mot-clé :** seulement prioriser la news (2 items max par newsletter) ?
  Ou autoriser un 3ᵉ item quand un mot-clé apparaît ? Ou une section dédiée
  « Vos sujets » en tête d'édition ?
- **Correspondance :** mot exact (insensible à la casse/accents), ou sens large
  laissé au modèle (« Taiwan » couvre « Taipei », « détroit de Formose ») ?
  Synonymes et variantes de langue (FR/EN/中文) ?
- **Où chercher :** dans le texte complet du mail, ou seulement dans les
  10 000 caractères envoyés au modèle ? Un mot-clé présent au-delà de la coupe
  doit-il quand même compter ?
- **Promos :** une promo pure qui contient un mot-clé reste-t-elle écartée ?
- **Site :** pages par mot-clé (`/tags/taiwan/`) pour retrouver l'historique d'un
  sujet, ou simple badge sur l'item ?
- **Exclusions :** prévoir aussi des mots-clés négatifs (sujets à ne jamais
  mettre en avant) ?

## Pistes techniques

- `config.yaml` : nouvelle clé `keywords` (liste), éventuellement `exclude_keywords`.
- `digest.py` : détection simple en Python sur le texte complet, *avant* la coupe à
  10 000 caractères, pour signaler au modèle dans l'en-tête de chaque newsletter
  les mots-clés trouvés (ex. `Mots-clés trouvés : Taiwan`). C'est fiable,
  ne coûte rien, et le modèle n'a plus qu'à s'en servir.
- `prompt.txt` : règle « si des mots-clés sont signalés, la news correspondante
  fait partie des items, et indique-les dans le champ `keywords` ».
- `render_post` : écrire `keywords:` dans le front-matter de l'item.
- Site (`thread.just-go.dev/_includes/edition.html` + CSS) : badge par mot-clé.
- Coût : négligeable (quelques tokens par newsletter).
