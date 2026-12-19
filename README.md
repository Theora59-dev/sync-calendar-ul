# SyncCalendarUL

Petit outil (Bash + Python, **sans dépendance externe**) pour synchroniser l'emploi du temps de l'Université de Lorraine (ADE) vers **Google Calendar**.

Il récupère les flux iCal ADE, les filtre selon ton groupe, puis génère **deux calendriers** :

- **`UL - Cours`** (tes cours) : CM + TD/TP de ton groupe + évaluations/contrôles/soutenances + infos promo (ex. « réunion obligatoire »).
- **`UL - Autres groupes`** : tout le reste (autres groupes TD/TP, autres options, autres groupes d'anglais, etc.).

Objectif : avoir un calendrier personnel propre, et un second calendrier pour voir le reste si besoin.

## Fonctionnalités

- Récupération des flux iCal ADE (S1/S2) avec une **fenêtre glissante** (pas de dates figées).
- Filtrage configurable :
  - garde uniquement **ton TD** et **ton TP** (les autres groupes numérotés sont exclus) ;
  - garde les **CM** et les **évaluations** (CC, contrôle, examen, partiel, rattrapage, 2nd chance, soutenance…) ;
  - garde les **infos promo** (« réunion obligatoire ») ;
  - filtre le groupe d'**anglais** (A/B/C) ;
  - exclut des options/mots-clés (par défaut : *Initialisation à la visualisation / IVI*).
- **Déduplication** des événements (les exports ADE contiennent des doublons).
- Génération de 2 fichiers `.ics` prêts à être abonnés/importés.
- Miroir vers Google Calendar via l'API Google (OAuth2) avec **synchro réelle** : création + mise à jour/déplacement + suppression.

> Remarque : le filtrage est volontairement conservateur. Tu peux ajuster les règles dans `config.env` (mots-clés/regex) sans modifier le code.

## Prérequis

- Linux/macOS avec `bash` et `python3`.
- Accès réseau vers `planning.univ-lorraine.fr`.
- (Pour la synchro Google) un compte Google et un projet Google Cloud (gratuit) pour l'API Google Calendar.

## Installation

```bash
git clone https://github.com/Theora59-dev/sync-calendar-ul.git
cd sync-calendar-ul
cp config.env.example config.env
```

Puis édite `config.env` (voir ci-dessous).

## Configuration (`config.env`)

```bash
# Tes groupes
TD_GROUP="2"
TP_GROUP="3"

# Groupe d'anglais à garder (A, B ou C). Laisse vide pour ne rien garder.
ANGLAIS_GROUPS="C"

# Mots-clés à exclure (recherchés dans le titre/description)
EXCLUDE_PATTERNS="Initialisation à la visualisation,IVI,INITIATION VISUALISATION"

# Fenêtre de récupération (fenêtre glissante autour d'aujourd'hui)
WINDOW_PAST_DAYS="14"
WINDOW_FUTURE_DAYS="120"

# Noms des calendriers Google cibles (agendas dédiés)
GCAL_CALENDAR="UL - Cours"
GCAL_CALENDAR_REST="UL - Autres groupes"
```

Les sources ADE (`SOURCE_S1` à `SOURCE_S4`) pointent par défaut vers les 4 ressources :
- `SOURCE_S1` / `SOURCE_S2` : semestres 1 et 2 (ressources `153008` / `155970`) ;
- `SOURCE_S3` / `SOURCE_S4` : copies « miroir » plus récentes des deux semestres (ressources `149176` / `149310`).

Les 4 flux sont **fusionnés** : les événements avec le même `UID` sont dédupliqués, et la version **la plus récente / la plus complète** est conservée (salle, enseignant, description). Ainsi les calendriers se complètent mutuellement : un événement présent seulement dans une copie plus à jour (ex. un CC3 ajouté tardivement) apparaît quand même. Les placeholders `__firstDate__` / `__lastDate__` sont remplacés automatiquement par une fenêtre glissante.

## Utilisation

### 1) Générer les calendriers filtrés (fichiers `.ics`)

```bash
./sync_ul_calendar.sh
```

Sortie :
- `out/ul_cours.ics` — ton calendrier
- `out/ul_autres.ics` — le reste

Tu peux ouvrir ces fichiers directement, ou les importer une fois dans Google Calendar (import manuel = pas de mise à jour auto).

## Synchronisation automatique vers Google Calendar

Le but est que les **modifications / déplacements / suppressions** faits sur ADE se répercutent dans Google. Deux méthodes :

### Option A — S'abonner à l'URL de l'ICS (la plus simple côté Google)

Idéal si tu peux héberger les `.ics` sur une URL HTTPS stable (VPS, hébergement, GitHub Pages, etc.).

1. Héberge `out/ul_cours.ics` et `out/ul_autres.ics` en HTTPS.
2. Dans Google Calendar : **+ Ajouter d’autres agendas → À partir de l’URL** → ajoute les 2 URLs.
3. Régénère les fichiers régulièrement (cron) sur la machine qui les héberge :

```cron
0 */2 * * * cd /chemin/vers/sync-calendar-ul && ./sync_ul_calendar.sh >> /tmp/sync_ul_calendar.log 2>&1
```

> Note : Google peut mettre quelques heures à rafraîchir un agenda « par URL » (le fichier, lui, est à jour dès la régénération).

### Option B — Miroir via l'API Google Calendar (recommandé sur un PC perso, sans serveur)

C'est la méthode implémentée par `gcal_mirror.py`. Elle fait un **vrai miroir** vers 2 agendas Google dédiés :
- ajoute les nouveaux événements ;
- met à jour les événements modifiés/déplacés (même UID) ;
- supprime les événements qui ne sont plus dans la source ADE (dans la fenêtre gérée).

Aucune dépendance Python, seulement `python3` + OAuth2.

#### B.1. Créer les identifiants Google (une fois)

1. Va sur [Google Cloud Console](https://console.cloud.google.com/) (ton compte Google).
2. Crée un projet (ex. `ul-calendar-sync`).
3. **APIs & Services → Bibliothèque** → active **Google Calendar API**.
4. **APIs & Services → Écran de consentement OAuth** :
   - type **Externe** (usage perso) ;
   - ajoute ton adresse Google dans **Utilisateurs de test** (tant que l'app est en mode « Test »).
5. **APIs & Services → Identifiants → Créer des identifiants → ID client OAuth** :
   - type d'application : **Application de bureau** (Desktop app) ;
   - télécharge le JSON et enregistre-le dans le dossier du projet sous le nom :
     `credentials.json`

#### B.2. Créer les 2 agendas Google dédiés

Dans [Google Calendar](https://calendar.google.com), crée **2 agendas dédiés** (pas ton agenda principal) nommés exactement :
- `UL - Cours`
- `UL - Autres groupes`

(ou adapte `GCAL_CALENDAR` / `GCAL_CALENDAR_REST` dans `config.env`.)

#### B.3. Autoriser l'accès (une fois)

```bash
cd /chemin/vers/sync-calendar-ul
python3 gcal_mirror.py --auth
```

Un navigateur s'ouvre pour autoriser l'accès au calendrier du compte choisi. Le jeton est stocké localement dans `token.json` (rafraîchi automatiquement ensuite).

Vérification :
```bash
python3 gcal_mirror.py --list-calendars
```

#### B.4. Premier test manuel

```bash
./sync_ul_calendar.sh     # génère les 2 .ics
python3 gcal_mirror.py    # miroir vers Google (created/updated/deleted)
```

#### B.5. Automatiser avec cron (PC perso)

```bash
crontab -e
```

```cron
0 */2 * * * cd /chemin/vers/sync-calendar-ul && ./sync_ul_calendar.sh && /usr/bin/python3 gcal_mirror.py >> /tmp/sync_ul_calendar.log 2>&1
```

- Adapte le chemin vers `python3` (`which python3`).
- Le cron ne s'exécute que si le PC est allumé et connecté.
- Logs : `tail -n 100 /tmp/sync_ul_calendar.log`.

## Comment fonctionne le filtrage

- **Gardé dans « UL - Cours »** : CM (promo), évals/contrôles (`CC`, examen, partiel, rattrapage, 2nd chance, soutenance…), infos promo obligatoires, ton **TD2** et ton **TP3**, ton groupe d'anglais configuré.
- **Exclu de « UL - Cours »** (et placé dans « Autres groupes ») : TD/TP des autres groupes, autres groupes d'anglais, options exclues (ex. IVI).
- **Déduplication** : par `UID` (l'export ADE contient souvent des doublons).

Les règles sont dans `filter_ics.py` (fonctions `keep_event` / `is_eval` / `is_promo_notice`). Tu peux aussi utiliser `EXTRA_INCLUDE` / `EXTRA_EXCLUDE` (regex) dans `config.env`.

## Structure du projet

```
.
├── sync_ul_calendar.sh   # point d'entrée : fetch + filtre + génération des 2 .ics
├── filter_ics.py         # parsing ICS, filtrage, déduplication, génération
├── gcal_mirror.py        # miroir OAuth2 vers Google Calendar (create/update/delete)
├── config.env.example    # exemple de configuration
└── README.md
```

Fichiers générés/locaux (ignorés par git) : `config.env`, `out/`, `.state/`, `credentials.json`, `token.json`.

## Sécurité & confidentialité

- **Ne commite jamais** `credentials.json`, `token.json` ni `config.env` (déjà dans `.gitignore`).
- `token.json` donne accès à ton Google Calendar : garde-le privé (permissions `600` posées automatiquement).
- Le script ne lit que les flux ADE publics (URL iCal) et n'envoie des données qu'à l'API Google Calendar (option B).

## Dépannage

- **Le calendrier S2 est vide** : normal si la fenêtre ne contient pas encore d'événements ; la fenêtre est glissante, ils seront pris dès qu'ils apparaîtront.
- **Un cours déplacé n'est pas mis à jour (option B)** : vérifie que le cron tourne et consulte `/tmp/sync_ul_calendar.log`. Le miroir compare et met à jour par UID.
- **`Calendar 'UL - Cours' not found`** : crée les 2 agendas dédiés dans Google Calendar avec les noms exacts, ou ajuste `GCAL_CALENDAR` / `GCAL_CALENDAR_REST`.
- **Erreur OAuth / token** : relance `python3 gcal_mirror.py --auth`. Si l'app est en mode « Test », vérifie que ton compte est bien dans les utilisateurs de test.
- **Forcer une resynchro complète** : vide les événements des 2 agendas dédiés puis relance `./sync_ul_calendar.sh && python3 gcal_mirror.py`.

## Limites

- Le miroir reflète ce que l'ADE expose au moment du fetch (fenêtre glissante). La machine qui exécute le cron doit être allumée/connectée.
- Les règles de filtrage reposent sur les conventions de nommage ADE (TD/TP/CM/CC…). Si le nommage change, adapte `EXCLUDE_PATTERNS` / les regex.

## Licence

MIT
