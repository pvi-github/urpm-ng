# urpm-ng

Een moderne pakketbeheerder voor Mageia Linux, geschreven in Python.

urpm-ng is een volledige herschrijving van de klassieke urpmi-gereedschappen, met snellere prestaties, betere afhankelijkheidsresolutie en moderne features zoals P2P-pakketdeling.

> **Waar dit project leeft.** De ontwikkeling gebeurt op
> [lab.mageia.biz](https://lab.mageia.biz/maat/urpm-ng) en op Mageia's eigen
> forge, `git.mageia.org`, te raadplegen op
> [gitweb.mageia.org](https://gitweb.mageia.org/software/rpm/urpm-ng). De
> repository's op GitHub en GitLab zijn spiegels die als reservekopie
> bewaard blijven: ze zijn niet langer de referentie, en een patch of melding
> die daar wordt geopend, kan onopgemerkt blijven.

## Vereisten

### Distributie

Op dit moment heb je Mageia 9 of Mageia 10 nodig.

### Firewall-poorten (voor P2P-deling)

Het pakket `urpm-ng-daemon` levert `/etc/shorewall/rules.urpm-ng` als
include-bestand mee, en zijn `%post` haakt dat automatisch in
`/etc/shorewall/rules`. Op een door Shorewall beheerde machine (de
Mageia-standaard) staan de volgende poorten dus direct na installatie
open, zonder verdere actie:

- **TCP 9876** (productie) of **TCP 9877** (dev-modus) — urpmd HTTP-API
- **UDP 9878** (productie) of **UDP 9879** (dev-modus) — Peer discovery broadcasts

Draait er geen Shorewall (kale `iptables` / `nftables`), open de poorten
dan met de hand — het bestand `/etc/shorewall/rules.urpm-ng` uit de
broncode dient prima als sjabloon.

## Installatie

### Pakketten

urpm-ng is voor de flexibiliteit opgesplitst in meerdere pakketten:

| Pakket | Omschrijving |
|--------|--------------|
| `urpm-ng-core` | Minimaal: CLI, resolver, database |
| `urpm-ng-daemon` | Achtergronddaemon + P2P-deling |
| `urpm-ng` | Meta: trekt `-core` + `-daemon` binnen (standaardinstallatie) |
| `urpm-ng-appstream` | AppStream-metadata-configuratie (Mageia OS-metainfo, distro-config) |
| `urpm-ng-packagekit-backend` | PackageKit-backend (Discover, GNOME Software) + D-Bus-service |
| `urpm-ng-desktop` | Meta: trekt `-core` + `-daemon` + `-appstream` + `-packagekit-backend` binnen |
| `urpm-ng-build` | Meta: trekt `-core` binnen (voor `urpm image` / `urpm build` — de commando's leven in `-core`) |
| `urpm-ng-genmedia` | Serverzijdige generatie van media-metadata (`urpm genmedia`, voor mirror-beheerders) |
| `urpm-ng-all` | Meta: trekt alles hierboven binnen |

**Het juiste pakket kiezen:**
- **Minimale / container-installatie**: `urpm-ng-core`
- **Standaard CLI-gebruik**: `urpm-ng`
- **Desktop met grafische softwarecentra**: `urpm-ng-desktop`
- **Pakketbouwers (bm-/mkimage-gebruikers)**: `urpm-ng-build`
- **Mirror-beheerders die repositories publiceren**: `urpm-ng-genmedia`

### Snelle installatie / upgrade (`geturpm.sh`)

`geturpm.sh` is de aanbevolen manier om urpm-ng op een verse Mageia te
installeren, en het werkt een bestaande installatie even goed bij. Het
herkent de uitgave en de architectuur, meldt het mgabiz-medium aan en
installeert de gekozen set. Een verse machine start op via `urpmi`, want
urpm-ng is er nog niet; daarna doet `urpm` het werk zelf.

**Snel, via een pipe, niets lokaal nagelezen**

```bash
curl -fsSL https://lab.mageia.biz/maat/urpm-ng/raw/branch/main/geturpm.sh | bash
```

De vragen (welke set, "Proceed?", het root-wachtwoord) worden van `/dev/tty`
gelezen, dus de pipe-vorm blijft volledig interactief, net als het script
vanuit een bestand starten.

**Nagekeken: downloaden, lezen, dan uitvoeren** (aanbevolen zolang u de bron
niet vertrouwt):

```bash
curl -fsSLO https://lab.mageia.biz/maat/urpm-ng/raw/branch/main/geturpm.sh
less geturpm.sh                  # lees het voordat u het start
bash geturpm.sh                  # vraagt de set, dan bevestigen
```

**Welke set** (`--set=SET`):

- `desktop`, de standaard: `urpm-ng-desktop` en `rpmdrake-ng`, dus de
  opdrachtregel, de achtergronddienst en de koppeling met de
  softwarecentra.
- `all`: `urpm-ng-all` en `rpmdrake-ng`, alles, inclusief de bouw- en
  mediageneratiegereedschappen.
- `base`: `urpm-ng` alleen, opdrachtregel en achtergronddienst.

**Voor een onbewaakte uitvoering** slaat `-y` de bevestiging over en neemt de
standaardset, via `bash -s --`:

```bash
curl -fsSL https://lab.mageia.biz/maat/urpm-ng/raw/branch/main/geturpm.sh | bash -s -- -y --set=all
```

Let op: bij een eerste installatie haalt urpm-ng zijn configuratie zelf uit
de bestaande `urpmi.cfg` en `urpmi/skip.list`.

## Eerste opstart

urpm werkt out of the box. Geavanceerde opties (blacklist, redlist, kernel-keep) staan verderop onder **Configuratie**.

Bij een systeeminstallatie (in `/usr/bin/`) gebruikt urpm:
- Database: `/var/lib/urpm/packages.db`
- Daemon-poort: 9876
- PID-bestand: `/run/urpmd.pid`

### Mediabronnen

Bij een installatie via het RPM-pad (of via `geturpm.sh`) worden de
standaard Mageia-media en de bijbehorende servers automatisch opgezet:
`urpm-ng` importeert de bestaande `urpmi.cfg` bij de eerste run en
`urpm server autoconfig` vult de mirrorpool vanuit de Mageia-mirror-API.
Meer is er niet nodig om pakketten te installeren.

Op een machine zonder eerdere `urpmi.cfg` (verse chroot, image-build, of
een systeem dat nooit urpmi heeft gehad) draai je dezelfde bootstrap in
één handmatige doorloop:

```bash
urpm media list                       # Nog niets? Bootstrap:
urpm media import                     # Leest standaard /etc/urpmi/urpmi.cfg; no-op als afwezig
urpm server autoconfig                # Trek mirrors uit de Mageia-API
urpm media update                     # Eerste metadata-sync
```

Voor een **community-repository** (MageiaLinux-Online, mageia.biz,
blogdrake, een interne mirror, …) gebruik je `urpm media discover` —
het leest de `media.cfg` van de repo en voegt in één aanroep alle
aangekondigde media toe:

```bash
urpm media discover https://www.mageia.biz/repo/Mageia/mgabiz/10/x86_64/media/
urpm media discover --dry-run https://download.mageialinux-online.org/...   # Voorbeeld
```

`urpm media add` is voorbehouden aan één enkel, niet-discover-conform
custom-medium — dat wil zeggen een medium waarvan je weet dat het niet
via een `media.cfg` wordt gepubliceerd. Zie het onderdeel
**Mediabeheer** verderop voor de syntaxis.

---

# urpm - Opdrachtregel-interface

Wat volgt dekt het gewone gebruik van elke opdracht. De volledige
referentie is de handleidingspagina, die elke opdracht en elke optie
beschrijft, ook die dit README weglaat: `man urpm`. Ze wordt in dezelfde
zeven talen onderhouden en leest dus in de taal van de sessie.

## Globale opties

Deze opties gelden voor de meeste commando's en staan vóór het subcommando:

```bash
-V, --version              # urpm-versie tonen
-v, --verbose              # Uitgebreide uitvoer
-q, --quiet                # Stille uitvoer
--nocolor                  # Kleuruitvoer uitschakelen
--root DIR                 # Gebruik DIR als root voor RPM-installatie (chroot, urpm-config van host)
--urpm-root DIR            # Gebruik DIR als root voor zowel urpm-config als RPM-installatie
```

De volgende ouders worden geërfd door transactie- en query-commando's
(`install`, `upgrade`, `erase`, `download`, `depends`, …):

```bash
--arch ARCH                # Doelarchitectuur (standaard: huidig systeem)
--debug COMPONENT          # Debug-uitvoer aan: solver, tsrun, orphans, download, timing, all
--watched PACKAGES         # Kommagescheiden pakketnamen om te volgen tijdens resolutie
```

Noot: `--arch` (ouderoptie, zet de doelarchitectuur voor de operatie)
is iets anders dan `--allow-arch` (per-aanroep-optie op
install/upgrade/download, staat extra architecturen toe naast de
systeemarchitectuur — meestal `i686` voor wine/steam op x86_64).

## Weergave-opties

De meeste commando's ondersteunen deze uitvoeropties:

```bash
--show-all            # Alle items zonder afkapping tonen
--flat                # Eén item per regel (parsebaar door scripts)
--json                # JSON-uitvoer (voor programmatisch gebruik)
```

Standaard worden lange lijsten in meerdere kolommen weergegeven en afgekapt op 10 regels met "… en N meer". Gebruik `--show-all` om alles te zien.

Voorbeelden:
```bash
urpm list installed --flat          # Eén pakket per regel
urpm search firefox --json          # JSON-uitvoer
urpm i task-plasma --show-all       # Alle afhankelijkheden tonen
```

### Distributie-upgrade (mga N → N+1)

```bash
urpm distupgrade                        # Auto-detectie van doel = huidige + 1
urpm distupgrade --to 11                # Expliciete doelrelease
urpm distupgrade --to cauldron          # Doel Cauldron (rolling)
urpm distupgrade --to cauldron:12       # Cauldron gericht op 12 (tijdens freeze)

# Opties
--to <version>                # Expliciet doel ; auto = huidige + 1
--yes / -y / --auto           # Bevestigingsprompts overslaan, oude media
                              # automatisch verwijderen in Stage 4
--dry-run                     # Alleen Stage-0-controles + metadata-refresh
--export-plan <file>          # Oplossen, NEVRAs naar <file> schrijven, DB
                              # herstellen (geen download, geen installatie)
                              # — combineer met `urpm download --from-file` op
                              # een buur-peer om de cache voor te laden vóór
                              # de eigenlijke distupgrade
--resume                      # Hervat een onderbroken distupgrade
--abort                       # Afbreken van een lopende of onderbroken distupgrade

# Opruiming na de upgrade
urpm media remove --distupgraded   # Verwijdert de mga-N-repositories vervangen
                                    # door hun mga-N+1-tegenhanger
```

Werkt in fasen : voorafcontroles (versiedetectie, rijpheid van het doel, multi-versiesprong-prompt) → repository-omschakeling → oplossing van het target-release-plan + bevestigingsprompt → download → installatie van kritieke systeemcomponenten (rpm / python / glibc) eerst, daarna de rest → post-transactierapport (`.rpmnew`-bestanden, overgebleven mga-N-pakketten, weesmedia van derden). Herstart zodat de post-boot-aanpassingen bij de volgende opstart worden uitgevoerd.

Vóór er iets gedownload wordt, wordt het plan afgemeten tegen elk bestandssysteem dat er een deel van moet dragen, en de cijfers worden naast de bevestigingsprompt getoond. Er wordt niets geweigerd: de schatting is op één gemeten opwaardering geijkt, en een onterechte weigering zou een opwaardering afbreken die alle kans maakte — na de repository-omschakeling, want daarvóór kan het plan niet bestaan.

Aan het bestandssysteem met `/usr` wordt toegerekend wat de binnenkomende pakketten innemen min wat de vertrekkende teruggeven, plus één reeks tussen zijn schrijfacties en zijn commit, plus de pakketten die nog in gebruik zijn en waarvan de ruimte pas met de laatste reeksen vrijkomt. Aan dat met de downloadcache worden de nog op te halen RPM's toegerekend. Staat `/var` op een eigen partitie, dan krijgen beide een eigen oordeel; op één bestandssysteem worden ze evenmin opgeteld, want de RPM's van elke reeks worden gewist zodra die geïnstalleerd is: de cache loopt leeg in het tempo waarin de nieuwe bestanden binnenkomen en de piek is de grootste van de twee.

Naast die schatting — nooit erin — staat een aangeraden marge van 10% van het geïnstalleerde beslag, voor wat geen enkel pakket aangeeft: de opnieuw aangemaakte initramfs, de lettertype- en pictogramcaches. Die in de behoefte verrekenen maakte van een meting een oordeel. De blokken die een bestandssysteem voor root reserveert, tellen niet als beschikbaar. Is de marge krap of het bestandssysteem ronduit te klein, dan krijgt u de cijfers en de commando's die ruimte vrijmaken waar die werkelijk ontbreekt, en beslist u zelf.

**Zonder netwerk, vanaf een dvd.** Een schijf die vooraf met
`urpm media add-cdrom` is aangemeld, wordt over de omschakeling van de
pakketbronnen heen meegenomen: zodra de media van de doelrelease bestaan,
wordt elke boom op de schijf aan het passende medium gekoppeld, en komen
de pakketten van de schijf in plaats van van het netwerk. Dat is wat de
migratie zonder enige verbinding mogelijk maakt. Alleen een door de
beheerder aangemelde schijf wordt gebruikt, nooit een die enkel
aangekoppeld is, en een onleesbare schijf laat de upgrade niet mislukken:
de spiegelservers alleen brengen ze tot een einde. De regels staan in
`man urpm`.

## Atomische vs best-effort-transacties

Sinds 0.7.9 draait `urpm upgrade` standaard in **best-effort**-modus:
pakketten waarvan de afhankelijkheden niet vervuld kunnen worden,
worden uit de transactie geschrapt en op het einde met reden gemeld
(ontbrekende afhankelijkheid, versiemismatch, SRPM-broertjescascade,
…). De transactie wordt gecommit voor al de rest. Geef `--atomic` mee
om over te schakelen naar strict-modus (aanbevolen op servers): elk
onoplosbaar pakket breekt de hele transactie af.

`urpm install` daarentegen is **standaard atomisch**: als een gevraagd
pakket niet geïnstalleerd kan worden, wordt de hele transactie
teruggerold. Geef `--no-atomic` mee om voor het install-pad in
best-effort-modus te werken.

## Exit-codes

| Code | Betekenis |
|------|-----------|
| 0    | Transactie geslaagd, geen pakket overgeslagen |
| 1    | Harde fout: transactie afgebroken (atomic-modus, netwerk, rechten, …) |
| 2    | Deeltransactie: geslaagd, maar minstens één pakket werd geschrapt (overgeslagen pakketten met reden op stderr) |

Scriptbare check voor het deelgeval:

```bash
urpm upgrade --auto || [ $? -eq 2 ] && echo "ok of gedeeltelijk"
```

## Pakketbeheer

### Pakketten installeren

```bash
urpm install <pakket>         # Een pakket installeren
urpm i <pakket>               # Korte alias

# Opties
--auto, -y                    # Niet-interactieve modus
--test                        # Dry-run (simulatie)
--without-recommends          # Aanbevolen pakketten overslaan
--with-suggests               # Ook voorgestelde pakketten installeren
--force                       # Forceren ondanks afhankelijkheidsproblemen
--reinstall                   # Reeds geïnstalleerde pakketten opnieuw installeren (reparatie)
--nosignature                 # GPG-verificatie overslaan (niet aanbevolen)
--noscripts                   # Pre-/post-install-scripts overslaan (chroot-/container-builds)
--no-peers                    # P2P-download vanaf LAN-peers uitschakelen
--only-peers                  # Alleen van LAN-peers laden, geen upstream-mirrors
--no-atomic                   # Best-effort-modus (standaard is atomisch bij install)
--download-only               # Naar cache laden, niet installeren
--nodeps                      # Afhankelijkheidsresolutie overslaan (met --download-only)
--all                         # Installeren voor alle matchende families (bv. php8.4 + php8.5)
--install-src                 # Source-RPM installeren (spec/sources uitpakken naar ~/rpmbuild/)
--config-policy {keep,replace,ask}  # Conflictbeleid voor config-bestanden (standaard: keep)
--prefer=<prefs>              # Alternatievenkeuze sturen (zie hieronder)
--allow-arch <arch>           # Extra architecturen toestaan (bv. i686 voor wine/steam)
--sync                        # Wachten op volledige afronding (post-install-triggers)
```

#### Installeren vanaf een URL

`urpm install` aanvaardt een `http`-, `https`- of `ftp`-URL die op `.rpm`
eindigt, naast pakketnamen en lokale bestanden, in elke mengeling.  Het
pakket wordt eerst opgehaald en daarna precies behandeld als een
bestand dat er al stond: header gelezen, ondertekening gecontroleerd
tenzij `--nosignature`, afhankelijkheden opgelost uit de geconfigureerde
media.

Het bestand belandt in `/var/lib/urpm/downloads/`, naast `medias/` en
nooit erin.  Die boom spiegelt medium per medium een externe, en elk
bestand erin hoort te beantwoorden aan iets dat zijn spiegel uitlevert;
een pakket dat met een URL is benoemd hoort bij geen enkel medium.  Het
is toch cache, dus `urpm cache flush` veegt het mee en `urpm cache clean`
rekent het als wees, aangezien geen medium het opeist.

`--install-src` aanvaardt ook een URL, zodat een `.src.rpm` rechtstreeks vanaf een
server uitgepakt kan worden.

Afhankelijkheden worden niet naast de URL gezocht.  Bij een lokaal
bestand wordt de buurmap op kandidaten doorzocht; een externe
tegenhanger bestaat niet, dus wat het pakket nodig heeft moet uit de
media komen.


#### Voorkeurgestuurde installatie

Bij het installeren van pakketten met alternatieven (bv. phpmyadmin, dat verschillende PHP-versies en webservers kan gebruiken) stuur je de keuze met `--prefer`:

```bash
# PHP 8.4 met Apache en php-fpm verkiezen, mod_php uitsluiten
urpm i phpmyadmin --prefer=php:8.4,apache,php-fpm,-apache-mod_php

# nginx in plaats van apache
urpm i phpmyadmin --prefer=php:8.4,nginx,php-fpm
```

Voorkeurssyntaxis:
- `capability:version` — Versiebeperking (bv. `php:8.4`)
- `pattern` — Pakketten verkiezen die deze capability leveren (bv. `apache`, `php-fpm`)
- `-pattern` — Pakketten die op dit patroon matchen benadelen (bv. `-apache-mod_php`)

Voorkeuren werken op REQUIRES en PROVIDES van pakketten, niet op de namen.

#### Architectuurfiltering

Standaard beschouwt urpm alleen pakketten die matchen met je systeemarchitectuur en `noarch`. Dat voorkomt dat je per ongeluk i686-pakketten installeert op een x86_64-systeem wanneer 32-bit-media aan staan.

Om 32-bit-pakketten (wine, steam, multilib) te installeren:

```bash
urpm install wine --allow-arch i686
urpm install steam --allow-arch i686

# Meerdere architecturen
urpm install mijnpakket --allow-arch i686 --allow-arch armv7hl
```

### Pakketten verwijderen

```bash
urpm erase <pakket>           # Een pakket verwijderen
urpm e <pakket>               # Korte alias

# Opties
--auto, -y                    # Niet-interactieve modus
--test                        # Dry-run (simulatie)
--auto-orphans                # Ook verweesde afhankelijkheden verwijderen (impliciet bij -y, tenzij --keep-orphans)
--keep-orphans                # Verweesde afhankelijkheden behouden
--erase-recommends            # Ook enkel aanbevolen (niet vereiste) pakketten verwijderen
--keep-suggests               # Pakketten die door resterende pakketten worden voorgesteld behouden
--force                       # Forceren ondanks afhankelijkheidsproblemen
--debug {solver,tsrun,all}    # Debug-uitvoer voor resolver/transactie
--sync                        # Wachten op volledige afronding (post-uninstall-triggers)
```

### Metadata bijwerken (apt-stijl)

```bash
urpm update                   # Alle media-metadata bijwerken
urpm update "Core Release"    # Specifiek medium bijwerken
```

Sinds 0.7.x wordt `files.xml.lzma` opgehaald naast `synthesis.hdlist.cz` telkens wanneer het medium het publiceert — geen opt-in-vlag nodig.

### Pakketten downloaden (zonder te installeren)

```bash
urpm download <pakket>        # Een pakket naar de cache laden
urpm dl <pakket>              # Korte alias
urpm download --only-peers pkg  # Enkel van LAN-peers

# Opties
--release, -r <version>       # Doelrelease voor cross-release-downloads (bv. cauldron)
--buildrequires, --br [SPEC]  # Build-afhankelijkheden laden (auto-detect of uit .spec/.src.rpm)
--without-recommends          # Aanbevolen pakketten overslaan
--nodeps                      # Enkel de opgegeven pakketten, geen afhankelijkheden
--no-peers / --only-peers     # Zoals bij install (peer-beleid)
--allow-arch <arch>           # Extra architecturen toestaan
--arch <arch>                 # Geërfd: doelarchitectuur
--show-all                    # Volledige lijst van opgeloste pakketten tonen
                              # (standaard kapt af op 20 met "… en N meer")
```

### Pakketten upgraden

```bash
urpm upgrade                  # Alle pakketten upgraden
urpm u                        # Korte alias
urpm upgrade <pakket>         # Specifieke pakketten upgraden

# Opties
--auto, -y                    # Niet-interactieve modus
--test                        # Dry-run (simulatie)
--atomic                      # Strict-modus: breekt de hele transactie af bij één onoplosbaar pakket.
                              # Standaard is best-effort (zie "Atomische vs best-effort-transacties" hierboven).
--with-recommends             # Aanbevolen pakketten installeren
--with-suggests               # Ook voorgestelde pakketten installeren
--noerase-orphans             # Verweesde afhankelijkheden behouden (niet verwijderen)
--download-only               # Naar cache laden zonder de upgrade toe te passen
--nosignature                 # GPG-verificatie overslaan (niet aanbevolen)
--no-peers / --only-peers     # Uitschakelen / beperken tot LAN-peers
--force                       # Upgrade forceren ondanks afhankelijkheidsproblemen
--config-policy {keep,replace,ask}  # Conflictbeleid voor config-bestanden (standaard: keep)
--allow-arch <arch>           # Extra architecturen toestaan (bv. i686)
--sync                        # Wachten op volledige afronding (post-install-triggers)
```

### Wezen automatisch verwijderen

```bash
urpm autoremove               # Ongebruikte afhankelijkheden verwijderen (standaard: --orphans)
urpm ar                       # Korte alias

# Selectoren
--orphans, -o                 # Verweesde pakketten (standaard)
--kernels, -k                 # Oude kernels
--faildeps, -f                # Deps uit onderbroken transacties
--buildrequires, -b           # Build-afhankelijkheden (--builddeps, --br)
--all, -a                     # Al het bovenstaande

# Opties
--auto, -y                    # Niet-interactieve modus
```

## Zoeken en opvragen

### Pakketten zoeken

```bash
urpm search <patroon>         # Zoek op naam/samenvatting
urpm s <patroon>              # Korte alias
urpm q <patroon>              # Query-alias (urpmq-compatibiliteit)

# Opties
--installed                   # Alleen zoeken tussen geïnstalleerde pakketten
--unavailable                 # Geïnstalleerde pakketten opsommen die in geen enkel medium meer voorkomen
```

#### Niet-beschikbare pakketten vinden

Toont pakketten die geïnstalleerd zijn maar in geen enkel geconfigureerd medium meer beschikbaar zijn (zoals `urpmq --unavailable`):

```bash
urpm q --unavailable          # Alle niet-beschikbare pakketten opsommen
urpm q --unavailable php      # Filter op patroon
```

### Pakketinfo tonen

```bash
urpm show <pakket>               # Pakketdetails tonen
urpm info <pakket>               # Alias
urpm show --files <pakket>       # Voegt de bestandenlijst van het pakket toe
                                 # (rpm -ql indien geïnstalleerd, anders files.xml.lzma)
urpm show --changelog <pakket>   # Voegt het wijzigingslogboek van het pakket toe
                                 # (rpm -q --changelog; alleen geïnstalleerde pakketten)
```

### Pakketten opsommen

```bash
urpm list installed           # Geïnstalleerde pakketten opsommen
urpm list available           # Beschikbare pakketten opsommen
urpm list updates             # Beschikbare updates opsommen
urpm list upgradable          # Alias voor updates
```

### Afhankelijkheden

```bash
urpm depends <pakket>         # Wat een pakket vereist tonen
urpm rdepends <pakket>        # Wat een pakket vereist (omgekeerde deps) tonen
urpm why <pakket>             # Uitleggen waarom een pakket geïnstalleerd is

# Opties voor depends
--tree                        # Afhankelijkheidsboom tonen
--prefer=<prefs>              # Filteren op voorkeuren (zelfde syntaxis als install)
--legend                      # Symboollegende na de boomweergave tonen

# Opties voor rdepends
--tree                        # Omgekeerde afhankelijkheidsboom tonen
--all                         # Alle recursieve omgekeerde deps (plat) tonen
--depth=N                     # Maximale boomdiepte (standaard: 3)
--hide-uninstalled            # Enkel paden naar geïnstalleerde pakketten tonen
--legend                      # Symboollegende na de boomweergave tonen
```

Voorbeeld met voorkeuren:
```bash
# Toon phpmyadmin-afhankelijkheden met voorkeur voor PHP 8.4
urpm depends phpmyadmin --prefer=php:8.4
```

Voorbeeld met rdepends:
```bash
# Omgekeerde afhankelijkheidsboom voor rtkit, diepte 10, enkel geïnstalleerde paden
urpm rdepends --tree --hide-uninstalled --depth=10 rtkit
```

### Zwakke afhankelijkheden

```bash
urpm recommends <pakket>      # Pakketten die door een pakket worden aanbevolen
urpm whatrecommends <pakket>  # Pakketten die een pakket aanbevelen
urpm suggests <pakket>        # Pakketten die door een pakket worden voorgesteld
urpm whatsuggests <pakket>    # Pakketten die een pakket voorstellen
```

### Bestand-queries

```bash
urpm provides <pakket>        # Bestanden die door een pakket worden geleverd opsommen
urpm whatprovides <bestand>   # Vinden welk pakket een bestand levert
urpm find <patroon>           # Bestanden in pakketten zoeken (geïnstalleerd + beschikbaar)
urpm find -i <patroon>        # Enkel in geïnstalleerde pakketten zoeken
urpm find -a <patroon>        # Enkel in beschikbare pakketten zoeken
urpm find <patroon> --all-versions  # Elke EVR meenemen die de match levert
urpm find <patroon> --limit 500     # De standaardlimiet van 100 treffers verhogen
```

`urpm find` doorzoekt standaard zowel geïnstalleerde als beschikbare pakketten. `files.xml.lzma` wordt automatisch opgehaald als onderdeel van elke `urpm media update` (voor zover het medium het aankondigt in `MD5SUM`), er is dus geen opt-in meer nodig — de toggle `--sync-files` is in 0.7.x verwijderd.

## Pakket-markering

```bash
urpm mark manual <pakket>     # Als handmatig geïnstalleerd markeren
urpm mark auto <pakket>       # Als automatisch geïnstalleerd markeren (afhankelijkheid)
urpm mark show <pakket>       # Installatiereden tonen
```

## Vergrendelingen en maskers

Twee mechanismen, twee voorwerpen. Een **vergrendeling** houdt een
geïnstalleerd pakket op de versie waarop het staat. Een **masker**
verbergt kandidaten uit de media, alsof ze nooit uitgebracht zijn.

### Vergrendelingen

```bash
urpm hold add <pakket>              # Een pakket vergrendelen
urpm hold add <pakket> -r "reden"   # Vergrendelen, en vastleggen waarom
urpm hold remove <pakket>           # De vergrendeling opheffen
urpm hold list                      # De vergrendelingen opsommen
```

Een vergrendeld pakket wordt niet bijgewerkt door `urpm upgrade`, wordt
niet vervangen door een pakket dat het verouderd verklaart, en kan ook
niet als afhankelijkheid van een ander naar een nieuwere versie
meegesleurd worden. Dat laatste is wat een vergrendeling waard is: kan
een bijwerking alleen door een vergrendeld pakket te verplaatsen, dan
is het de bijwerking die terzijde gelegd wordt, en het verslag noemt de
vergrendeling die haar blokkeerde.

```bash
$ urpm hold add lib64gnome-desktop-gir3.0 -r "een lokale bouw heeft het nodig"
$ urpm upgrade
Niet bijgewerkt (2):
  De vergrendeling op lib64gnome-desktop-gir3.0 blokkeert het bijwerken van gnome-shell, mutter.
  Een vergrendeling opheffen met 'urpm hold remove <pakket>'.

  - gnome-shell [vergrendeling op lib64gnome-desktop-gir3.0]
      package gnome-shell-48 requires typelib(GnomeDesktop) = 4.0, ...
```

De rest van het plan gaat door, en afsluitcode 2 zegt dat. Een
vergrendeling houdt ook tegen dat een Obsoletes het pakket vervangt:

```bash
# dhcpcd verklaart dhcp-client verouderd, en dhcp-client is wat men wil
urpm hold add dhcp-client -r "Prefer dhcp-client over dhcpcd"
```

Een vergrendeld pakket op de opdrachtregel noemen gaat boven de
vergrendeling: `urpm upgrade lib64gnome-desktop-gir3.0` werkt het bij,
vergrendeld of niet. `urpm unhold <pakket>` werkt nog, als alias van
`urpm hold remove`.

### Maskers

```bash
urpm skip add <regel>      # Een regel maskeren
urpm skip remove <regel>   # Haar niet meer maskeren
urpm skip list             # De gemaskeerde regels opsommen
```

Een regel is een pakketnaam, of een reguliere expressie tussen schuine
strepen vergeleken met `naam-versie-release.arch`:

```bash
urpm skip add kernel-desktop
urpm skip add '/^lib64foo-[0-9]/'
```

Maskers staan in `/etc/urpmi/skip.list`, urpmi's eigen bestand, zodat
beide gereedschappen één lijst lezen; `--file` werkt op een ander pad.
Een gemaskeerd pakket wordt behandeld alsof de media het niet
aanbieden: het wordt niet als afhankelijkheid binnengehaald en niet als
bijwerking aangeboden. Het op de opdrachtregel noemen gaat boven het
masker, net als bij urpmi.

Dat een geïnstalleerd en gemaskeerd pakket niet meer beweegt is een
gevolg, niet de bedoeling. Om een geïnstalleerd pakket vast te zetten
dient een vergrendeling.

## Geschiedenis en ongedaan maken

```bash
urpm history                  # Transactiegeschiedenis tonen (laatste 20)
urpm history -i               # Filter: enkel install-transacties
urpm history -r               # Filter: enkel remove-transacties
urpm history -d <id>          # Details van transactie <id> tonen
urpm history --delete <id>... # Transacties uit het logboek verwijderen

urpm undo [id]                # Een transactie ongedaan maken (standaard: de laatste).
                              # Zet een net historiek-item. Gebruik --auto/-y om de prompt over te slaan.

urpm rollback <n>             # De laatste n transacties terugdraaien
urpm rollback to <id>         # Terug naar een specifieke transactie
urpm rollback to <date>       # Terug naar een datum (JJJJ-MM-DD of DD/MM/JJJJ)
```

## Achtergrondtransacties

Wanneer een transactie losgekoppeld draait (bv. via de daemon of PackageKit), volg je de voortgang met:

```bash
urpm progress                 # Huidige voortgang tonen en stoppen
urpm progress --watch         # Doorlopend volgen tot afronding
```

## Distributie-identiteit (`urpm config version-mode`)

Een machine draagt één release-identiteit tegelijk, ofwel een
numerieke stable (`10`, `11`, …) ofwel `cauldron`. Die identiteit bepaalt
welke media de resolver meeneemt wanneer hij een installatie- of
upgradetransactie samenstelt; media waarvan `mageia_version` niet
overeenkomt blijven buiten de pool, ook als ze in de DB nog aanstaan.

De identiteit is een voorkeur in de eigen database van urpm-ng, die bij
elke resolutie opnieuw wordt gelezen. Ze had ooit een eigen werkwoord,
`distro-switch`, dat is ingetrokken; de voorcontrole die het droeg leeft
nu in `urpm config`.

```bash
urpm config version-mode            # wat deze machine vandaag antwoordt
urpm config version-mode cauldron   # de cauldron-media volgen
urpm config version-mode system     # de release volgen die de machine opgeeft
urpm config version-mode auto       # geen voorkeur, de media beslissen
```

Zonder modus aangeroepen toont het commando de systeemversie, de
geldende voorkeur, de media per identiteit, en benoemt het conflict
wanneer een numerieke release en cauldron tegelijk aanstaan.

Voor het toepassen van een modus doet het commando dit:

- Nagaan of minstens één ingeschakeld medium de doelidentiteit al draagt
  (anders zou de kandidatenpool leeg blijven). Zo niet, dan stopt het met
  exitcode 2 en wijst het naar `urpm media autoconfig -r <doel>`.
- Waarschuwen voor media van de oude identiteit die aan blijven staan:
  ze verdwijnen uit het blikveld van de resolver tot ze opnieuw worden
  uitgelijnd of uitgeschakeld.
- Het branch-veld van `/etc/version` op de keuze afstemmen. Dat bestand
  onderscheidt een ontwikkeltak van een uitgebrachte, en alles verderop
  leest het om te weten of een mirror `cauldron/` of `<n>/` serveert; het
  ongemoeid laten zou de overstap half toegepast laten.

Na de overstap `urpm media update` draaien om de metadata van de nieuwe
identiteit op te halen.

## Mediabeheer

```bash
urpm media list               # Geconfigureerde media opsommen
urpm media add <url>          # Een officieel Mageia-medium toevoegen (auto-parsed)
urpm media add --custom <url>                   # Een eigen/derdenmedium toevoegen
urpm media add --custom <url> --name "Naam" --shortname kort  # De afgeleide namen overschrijven
urpm media remove <naam>...   # Eén of meerdere media verwijderen
urpm media remove --all       # ELK geconfigureerd medium verwijderen (vraagt om
                              # bevestiging; met -y/--auto sla je die over).
                              # Verweesde servers (geen media meer) worden
                              # in dezelfde doorloop opgeruimd.
urpm media enable <naam>      # Een medium activeren
urpm media disable <naam>     # Een medium deactiveren
urpm media update [naam]      # Media-metadata bijwerken
urpm media import <bestand>   # Uit urpmi.cfg importeren
urpm media link <naam> +srv -srv  # Servers aan een medium koppelen/ontkoppelen
urpm media set <naam> [opts]  # Media-instellingen wijzigen (sharing, replicatie, quota…)
urpm media seed-info <naam>   # Seed-info tonen (secties, aantal pakketten, geschatte omvang)
urpm media autoconfig -r 10   # Officiële Mageia-media voor release 10 automatisch toevoegen
urpm media discover <url>     # Media ontdekken uit de media.cfg van een repo
urpm media add-cdrom          # Een aangekoppelde schijf als bron van haar media gebruiken
```

Nuttige vlaggen voor `urpm media add`:

```bash
--import-key                  # De door het medium aangekondigde GPG-sleutel importeren
--allow-unsigned              # Onondertekende pakketten toestaan (enkel eigen media)
--version <ver>               # Doel-Mageia-versie (enkel eigen media: 9, 10, cauldron…)
--update                      # Als update-medium markeren
--disabled                    # Toevoegen maar gedeactiveerd laten
-y, --auto                    # Niet-interactief: de auto-gedetecteerde naam/short_name aanvaarden
```

### Een schijf (dvd) als bron gebruiken

Een Mageia-dvd bevat dezelfde pakketten als de spiegelservers, in
dezelfde versies. Het is dus geen afzonderlijke catalogus, maar een
goedkopere bron voor media die er al zijn: de bomen erop worden gekoppeld
aan de ingestelde media in plaats van een tweede keer toegevoegd, en de
schijf krijgt de voorkeur zolang ze in de lade zit.

```bash
urpm media add-cdrom              # De aangekoppelde schijf gebruiken
urpm media add-cdrom --dry-run    # Tonen wat ze bevat, zonder te schrijven
```

Er wordt geen URL en geen aankoppelpunt gevraagd. Een schijf heeft geen
vaste plaats, dus wat wordt opgeslagen is de schijf zelf, en de
aankoppeling wordt elke keer opnieuw opgezocht in `/proc/mounts`;
dezelfde opdracht werkt of een bureaubladsessie de schijf onder
`/run/media/<gebruiker>/<label>` aankoppelde, of u ze zelf op
`/mnt/cdrom` aankoppelde. Er wordt nooit iets voor u aangekoppeld.

Media die nog niet bestaan worden aangemaakt met de eigenschappen die een
spiegelserver ze gegeven zou hebben. Dat is wat installeren of bijwerken
zonder enig netwerk mogelijk maakt, en daarom sluit een later toegevoegde
spiegelserver bij precies dezelfde mediarijen aan in plaats van ze te
verdubbelen.

Een schijf wordt verwijderd als elke andere bron, met `urpm server remove
<label>`.

Dezelfde schijf dient ook voor een distributie-upgrade, op voorwaarde
dat ze aangemeld is voordat die begint: zie de sectie over de
distributie-upgrade hierboven.

### Media importeren uit een oude urpmi.cfg

Migreer een bestaande Mageia-machine van `urpmi` naar urpm-ng zonder
elke mediabron handmatig toe te voegen. Zowel URL-gebaseerde items als
`MIRRORLIST=`-items worden geïmporteerd — die laatste als pending
media waaraan `urpm server autoconfig` bij de volgende run servers
koppelt.

```bash
urpm media import /etc/urpmi/urpmi.cfg    # Standaard bronpad
urpm media import                          # Idem (pad is standaard /etc/urpmi/urpmi.cfg)

# Opties
--replace                     # Bestaande media met dezelfde short_name overschrijven
-r, --release <version>       # Doel-Mageia-release (standaard: waarde van /etc/mageia-release)
--arch <arch>                 # Doelarchitectuur (standaard: `uname -m`)
-y, --auto                    # Niet-interactief: bevestigingsprompt overslaan
```

### Media ontdekken uit een repository

Ontdek alle beschikbare media uit een Mageia-compatibele repository
(officiële mirrors, community-repo's zoals MLO, bedrijfsmirrors):

```bash
urpm media discover https://repo.example.org/9/x86_64/media/       # Alle media toevoegen
urpm media discover --dry-run https://repo.example.org/9/x86_64/media/  # Enkel voorbeeld
urpm media discover --sources --debug https://...                   # SRPMS en debug meenemen

# Categorieën geforceerd aan-/uitzetten (nonfree, tainted, 32bit, all)
urpm media discover --with nonfree,tainted https://...
urpm media discover --without nonfree https://...
urpm media discover --with all https://...
```

Het commando haalt `media.cfg` van de repository, ontdekt alle media en koppelt bestaande servers die dezelfde inhoud hosten (geverifieerd via de MD5-checksum van `synthesis.hdlist.cz`).

### Server-mediumkoppeling

Servers aan specifieke mediabronnen koppelen of ontkoppelen:

```bash
urpm media link "Core Release" +mirror1 +mirror2   # Servers toevoegen
urpm media link "Core Updates" -oldserver          # Server verwijderen
urpm media link "Core Release" +all                # Alle beschikbare servers toevoegen
urpm media link "Core Release" -all +preferred     # Reset en er één toevoegen
```

Noot: bij het toevoegen van servers verifieert urpm dat de mediumsinhoud matcht door MD5-checksums van `synthesis.hdlist.cz` te vergelijken met bestaande referentieservers.

### Media automatisch configureren

Officiële Mageia-media voor een release automatisch toevoegen:

```bash
urpm media autoconfig --release 10              # Alle officiële media voor Mageia 10 toevoegen
urpm media autoconfig -r cauldron               # Media voor Cauldron toevoegen
urpm media autoconfig -r 10 --no-nonfree        # Nonfree-media overslaan
urpm media autoconfig -r 10 --no-tainted        # Tainted-media overslaan
urpm media autoconfig -r 10 -n                  # Dry-run: wat zou toegevoegd worden
```

### Media-instellingen

Media-sharing en replicatie configureren:

```bash
urpm media set "Core Release" --shared=yes           # Met P2P-peers delen
urpm media set "Core Release" --replication=seed     # Volledige replicatie (DVD-achtig)
urpm media set "Core Release" --replication=on_demand  # Gedownloade pakketten cachen
urpm media set "Core Release" --quota=5G             # Cache-grootte begrenzen
urpm media set "Core Release" --retention=30         # Pakketten 30 dagen bewaren
urpm media set "Core Release" --priority=10          # Hogere prioriteit
urpm media set "Core Release" --seeds=INSTALL,CAT_PLASMA5  # Seed-secties
```

Voorbeelden:
```bash
# Officieel Mageia-medium toevoegen (server en medium auto-gedetecteerd)
urpm media add https://ftp.belnet.be/mageia/distrib/9/x86_64/media/core/release/

# Custom derdenmedium toevoegen
urpm media add --custom https://download1.rpmfusion.org/free/fedora/40/x86_64/os/ --name "RPM Fusion" --shortname rpmfusion
```

## Serverbeheer

Servers zijn mirrorbronnen die meerdere media kunnen bedienen. urpm ondersteunt meerdere servers per medium voor load balancing en failover.

```bash
urpm server list              # Geconfigureerde servers opsommen (met land)
urpm server add <naam> <url>  # Een server toevoegen (test IP en scant media)
urpm server remove <naam> ... # Eén of meerdere servers verwijderen
urpm server enable <naam>     # Een server activeren
urpm server disable <naam>    # Een server deactiveren
urpm server priority <naam> <n>  # Serverprioriteit zetten (hoger = verkozen)
urpm server test [naam]       # Connectiviteit testen en IP-modus detecteren
urpm server ip-mode <naam> <mode>  # IP-modus zetten (auto/ipv4/ipv6/dual)
urpm server autoconfig        # Servers automatisch toevoegen uit de Mageia-mirror-API
urpm server stats [naam]      # Prestatiestatistieken van een server tonen
urpm server status            # Geblacklistete / reputatiezwakke servers tonen
urpm server unblacklist <naam>   # Blacklist van een server opheffen (na review)
urpm server ack-blacklist <naam>  # Een blacklist bevestigen (banner valt stil, blijft geblokkeerd)
```

### Server-lijst

Opties voor urpm server list:
```bash
--all                 # Alle servers tonen, ook gedeactiveerde
```

### IP-modus

Elke server heeft een IP-modus om met IPv4/IPv6-connectiviteit om te gaan:
- `auto` — Systeem beslist (kan 30 s timeout geven als IPv6 faalt)
- `ipv4` — Enkel IPv4
- `ipv6` — Enkel IPv6
- `dual` — Beide werken, IPv4 wordt verkozen (aanbevolen voor dual-stack-servers)

De IP-modus wordt bij het toevoegen van een server automatisch gedetecteerd. Gebruik `server test` om opnieuw te detecteren of `server ip-mode` om handmatig te zetten.

### Bandbreedte-tracking en automatische failover

urpm volgt automatisch de downloadprestaties van elke server. Na elke
download of metadata-sync wordt de gemeten snelheid geregistreerd met
een EWMA (Exponentially Weighted Moving Average, α=0,3). Die traagheid
zorgt dat één trage transfer een goede server niet onterecht bestraft.

Servers worden geprobeerd in de volgorde `priority DESC, bandwidth_kbps DESC`:
faalt een server tijdens een download of metadata-sync, dan wordt
automatisch de volgende best geprobeerd, zonder tussenkomst van de
gebruiker. Binnen één sessie worden snelheidsschattingen per server ook
in geheugen bijgehouden, zodat de volgorde zich in real time aanpast
zonder te wachten op de volgende run.

`urpm server autoconfig` meet de latency naar alle mirror-kandidaten en
bewaart de resultaten, zodat de servervolgorde vanaf de allereerste
download zinvol is.

### Blacklist en reputatie

Een server die een corrupt of niet-ondertekend RPM levert, wordt
**automatisch geblacklist**: hij wordt uitgesloten van verdere
downloads tot je hem hebt nagekeken en vrijgegeven. Handtekeningfouten
worden behandeld als actieve manipulatiesignalen — geen tijdgestuurde
auto-unblock.

Naast de blacklist houdt urpm een schuivende **24 u-reputatie**-score
bij (basislijn 100), die daalt bij corrupte payloads, HTTP-4xx/5xx,
netwerkfouten en trage transfers. Die score herordent de pool zonder
servers volledig uit te sluiten.

```bash
urpm server status               # Geblacklistete / reputatiezwakke servers opsommen
urpm server unblacklist <naam>   # Blacklist opheffen na menselijke review
urpm server ack-blacklist <naam> # Bevestigen (banner stopt, blokkering blijft)
```

Bij `install` / `upgrade` / `media update` toont een blijvende rode
banner elke niet-bevestigde blacklist met heractivatie-instructies —
de banner verdwijnt niet vanzelf, enkel `unblacklist` of
`ack-blacklist` doet hem zwijgen.

`urpm server list` markeert geblacklistete rijen in het rood, zodat één
blik op de pool volstaat om te zien wie eruit ligt.

### Geografische filtering

Servers die uit de Mageia-mirror-API worden ontdekt, dragen land- en
continent-metadata. Het `[server]`-configuratieblok (zie hieronder)
laat je beperken welke mirrors aanvaard worden:

```ini
# /etc/urpm/conf.d/10-server.cfg
[server]
country_blacklist = UA, RU        # Specifieke landen uitsluiten
continent_whitelist = EU          # Enkel Europese mirrors
```

De filtering wordt toegepast wanneer mirrors worden toegevoegd (`urpm
init`, `urpm media autoconfig`, `urpm server autoconfig` en de
achtergronduitbreiding van de pool). Servers die al in de database
zitten worden bij de eerste run met hun land aangevuld; wie de filter
niet doorstaat wordt automatisch gedeactiveerd.

Zet `auto_add = false` om elke automatische mirrortoevoeging te
verhinderen.

Gebruik `urpm server stats [naam]` om de verzamelde metrieken te bekijken:

```
$ urpm server stats mirror1
mirror1  https://mirror.example.com/mageia/
  Status        : enabled
  Priority      : 50
  IP mode       : dual
  Bandwidth     : 12 400 KB/s
  Latency       : 18 ms
  Success rate  : 98% (245/250)
  Last check    : 3m ago
  Media         : Core Release, Core Updates, Nonfree Release
```

## Peer-beheer

Wanneer urpmd draait op meerdere machines in hetzelfde LAN, ontdekken ze elkaar en delen ze gecachete pakketten (P2P).

```bash
urpm peer list                # Ontdekte peers opsommen
urpm peer downloads [host]    # Pakketten getoond die van peers zijn gedownload (filter op host)
urpm peer blacklist <host>    # Een peer blokkeren (bv. als hij slechte pakketten levert)
urpm peer unblacklist <host>  # Een peer deblokkeren
urpm peer clean <host>        # RPMs die van een bepaalde peer kwamen verwijderen
                              # (nadat je hebt geblacklist; <host> is verplicht)
```

### Lokaal-modus

Gebruik `--only-peers` om exclusief van LAN-peers te downloaden, zonder terugval op upstream-mirrors:

```bash
urpm i --only-peers firefox   # Enkel installeren als beschikbaar bij peers
urpm u --only-peers           # Enkel upgraden met pakketten van peers
urpm download --only-peers pkg  # Enkel van peers laden
```

Handig voor air-gapped netwerken of wanneer je wil garanderen dat alle pakketten uit vertrouwde lokale bronnen komen.

## Cachebeheer

```bash
urpm cache info               # Cache-info tonen
urpm cache clean              # Verweesde RPMs uit de cache verwijderen
urpm cache rebuild            # Pakketdatabase opnieuw opbouwen uit synthesis-bestanden
urpm cache rebuild-fts        # FTS-index voor snelle bestand-zoekopdrachten herbouwen
urpm cache stats              # Gedetailleerde statistieken
```

`urpm cache clean` aanvaardt `--dry-run/-n` (voorbeeld), `--auto/-y`
(geen bevestiging) en `--verbose/-v` (elke verweesde bestand opsommen).

## Mirror / Replicatie

urpm-ng kan lokaal een deelverzameling pakketten repliceren (vergelijkbaar met een DVD-installatieset) en die aan LAN-peers aanbieden. Nuttig voor installfeesten, offline installaties en het opzetten van een interne mirror.

Twee bewegende delen:

- **Beleid per medium** — `urpm media set <naam> --replication=…`
  stuurt hoe elk medium gerepliceerd wordt (enkel metadata,
  on-demand caching of volledige seed).
- **Top-level `urpm mirror`** — daemon-zijdige globale toestand
  (quota's, bediende versies, uitgaande snelheidsbegrenzing) en
  expliciete onderhoudstriggers.

### Mirror-besturing op topniveau

```bash
urpm mirror status            # Mirror-status, quota's en bediende versies tonen
urpm mirror enable            # Begin gecachete pakketten aan peers te leveren
urpm mirror disable           # Stop met pakketten te leveren
urpm mirror quota [SIZE]      # Globale cache-quota tonen of zetten (bv. 10G, 500M)
urpm mirror enable-version 10,cauldron   # Levering van deze versies hervatten
urpm mirror disable-version 8,9          # Levering van deze versies stoppen
urpm mirror clean [-n]        # Quota's en retentiebeleid afdwingen (--dry-run voorbeeld)
urpm mirror sync [medium]     # Replicatie-sync forceren voor `seed`-media
urpm mirror sync --latest-only           # Kleinere, DVD-achtige sync
urpm mirror rate-limit [on|off|N/min]    # Uitgaande snelheidsbegrenzing configureren
```

### Seed-gebaseerde replicatie

De replicatie gebruikt het `rpmsrate-raw`-bestand van Mageia om te bepalen welke pakketten gespiegeld worden (dezelfde logica als de DVD-inhoud).

```bash
# Seed-gebaseerde replicatie op een medium aanzetten
urpm media set "Core Release" --replication=seed
urpm media set "Core Updates" --replication=seed

# De berekende seed-set bekijken
urpm media seed-info "Core Release"
# Uitvoer:
#   Secties: INSTALL, CAT_PLASMA5, CAT_GNOME, …
#   Seed-pakketten uit rpmsrate: 437
#   Locale-patronen: 3
#   Uitgebreide locale-pakketten: +237
#   Met afhankelijkheden: 2300 pakketten
#   Geschatte omvang: ~3,5 GB

# Sync forceren (ontbrekende pakketten laden)
urpm mirror sync

# Enkel de nieuwste versie van elk pakket synchroniseren (kleiner, DVD-achtig)
urpm mirror sync --latest-only
```

### Hoe het werkt

1. Parst `/usr/share/meta-task/rpmsrate-raw` (uit het pakket meta-task)
2. Extraheert pakketten uit de secties: INSTALL, CAT_PLASMA5, CAT_GNOME, CAT_XFCE, enz.
3. Breidt locale-patronen uit (bv. `libreoffice-langpack-ar` → alle langpacks)
4. Lost afhankelijkheden op (Requires + Recommends)
5. Downloadt ontbrekende pakketten parallel

De standaard seed-secties dekken alle grote desktopomgevingen en applicaties, wat op ~5 GB aan pakketten uitkomt (vergelijkbaar met een Mageia-DVD).

### Replicatiebeleid

```bash
urpm media set <naam> --replication=none       # Enkel metadata, geen pakketten
urpm media set <naam> --replication=on_demand  # Wat gedownload wordt cachen (standaard)
urpm media set <naam> --replication=seed       # DVD-achtige inhoud uit rpmsrate
```

## Configuratie

### Blacklist (nooit installeren/upgraden)

```bash
urpm config blacklist list    # Geblackliste pakketten tonen
urpm config blacklist add <pkg>
urpm config blacklist remove <pkg>
```

### Redlist (waarschuwen voor auto-remove)

```bash
urpm config redlist list      # Geredliste pakketten tonen
urpm config redlist add <pkg>
urpm config redlist remove <pkg>
```

### Kernel-beheer

```bash
urpm config kernel-keep       # Tonen hoeveel kernels bewaard worden
urpm config kernel-keep <n>   # Aantal te bewaren kernels zetten
```

### Versiemodus (systeem vs cauldron)

Wanneer zowel systeem- als cauldron-media geconfigureerd zijn, bepaalt `version-mode` welke wint bij upgrades:

```bash
urpm config version-mode              # Huidige modus tonen
urpm config version-mode system       # Blijven bij de geïnstalleerde systeemversie
urpm config version-mode cauldron     # Meelopen met cauldron
urpm config version-mode auto         # Expliciete voorkeur verwijderen
```

### Auto-upgrade-hooks voor softwarecentra

Bepaalt of GNOME Software, KDE Discover of het offline update-pad van PackageKit upgrades zelf mogen installeren:

```bash
urpm config gnome-auto-upgrades [yes|no]      # GNOME Software
urpm config discover-auto-upgrades [yes|no]   # KDE Discover
urpm config packagekit-auto-upgrades [yes|no] # PackageKit offline updates
```

Zonder argument toont elk subcommando de huidige instelling. Deze hooks schakelen de desktop-zijdige dconf/PolicyKit-instellingen om; het systeembeleid wordt apart afgedwongen door het pakket `urpm-ng-desktop`.

### Configuratie bekijken of bewerken

```bash
urpm config show              # Effectieve configuratie uit alle *.cfg-bestanden tonen
urpm config edit              # urpm.cfg in $EDITOR openen
urpm config edit 00-urpmi-compat   # Een specifieke drop-in openen
urpm config show-all yes      # Lange lijsten standaard volledig uitvoeren
```

`show-all` zet de sleutel `[display] show_all`, die beslist of lange
lijsten volledig of afgekapt uitkomen. Hij geldt voor het hele systeem, één
sleutel voor elke opdracht die afkapt, en `--no-show-all` geeft op een
machine waar hij aan staat een afgekapte uitvoering terug. Zie `man urpm`.

### Serverselectie

Het `[server]`-blok in `/etc/urpm/conf.d/10-server.cfg` stuurt de automatische mirrorselectie:

| Sleutel | Standaard | Omschrijving |
|---------|-----------|--------------|
| `auto_add` | `true` | Automatische toevoeging van mirrors toestaan |
| `country_blacklist` | *(leeg)* | Kommagescheiden ISO 3166-codes om uit te sluiten (bv. `UA, RU`) |
| `country_whitelist` | *(leeg)* | Enkel deze landen aanvaarden (overschrijft blacklist) |
| `continent_blacklist` | *(leeg)* | Continentcodes om uit te sluiten (`EU`, `NA`, `SA`, `AS`, `AF`, `OC`) |
| `continent_whitelist` | *(leeg)* | Enkel deze continenten aanvaarden (overschrijft blacklist) |

Een mirror moet **beide** filters (continent en land) doorstaan. Whitelist wint van blacklist op elk niveau. Gebruik `urpm config show` om de effectieve instellingen te zien.

## GPG-sleutels

```bash
urpm key list                 # Geïnstalleerde GPG-sleutels opsommen
urpm key import <file|url>    # Een GPG-sleutel importeren
urpm key remove <keyid>       # Een GPG-sleutel verwijderen
```

## Build-afhankelijkheden

Build-afhankelijkheden voor RPM-bouw installeren:

```bash
urpm install --buildrequires foo.spec    # Uit spec-bestand
urpm install --buildrequires foo.src.rpm # Uit source-RPM
urpm i -b                                # Auto-detect in RPM-buildboom
urpm i --br                              # Korte alias

# Opties
--sync                        # Wachten tot alle scriptlets klaar zijn
```

Geïnstalleerde build-afhankelijkheden worden gevolgd in `/var/lib/rpm/installed-through-builddeps.list` en uitgesloten van de reguliere wees-verwijdering. Opruimen kan met:

```bash
urpm autoremove --buildrequires          # Alle bijgehouden build-deps verwijderen
urpm ar -b                               # Korte vorm
```

## Container-buildsysteem

urpm biedt een compleet container-gebaseerd buildsysteem voor RPM-pakketten via Docker of Podman.

### Image-beheer

```bash
# Beschikbare build-images opsommen
urpm image list

# Een bestaand image bijwerken (media + pakketten opnieuw synchroniseren)
urpm image update mageia:10-build

# Eén of meerdere images verwijderen
urpm image delete mageia:10-build mageia:10-ci
```

### Build-image aanmaken

```bash
urpm image make --release 10 --tag mageia:10-build
urpm image make --release 10 --tag mageia:10-ci --profile ci

# Image voor een .spec of .src.rpm (installeert BuildRequires automatisch)
urpm image make --release 10 --tag mga:10-foo --buildrequires SPECS/foo.spec

# Opties
-r, --release <version>       # Mageia-versie (bv. 10, cauldron)
-t, --tag <tag>               # Image-tag (bv. mageia:10-build)
--profile <name>              # Pakketprofiel (standaard: build)
--arch <arch>                 # Doelarchitectuur (standaard: host)
-p, --packages <list>         # Extra pakketten (kommagescheiden)
--buildrequires <spec|srpm>   # BuildRequires uit een .spec of .src.rpm installeren
--addmedia <NAAM> <URL>       # Een extra medium in het image toevoegen (herhaalbaar) --
                              # bv. een derden- of interne mirror
--import-key <URL>            # Een publieke GPG-sleutel in het image importeren (herhaalbaar) --
                              # combineert met --addmedia voor ondertekende derdenmedia
--runtime docker|podman       # Container-runtime (standaard: auto-detect)
--keep-chroot                 # Tijdelijke chroot behouden na image-aanmaak
-w, --workdir <path>          # Werkmap voor de chroot (standaard: ~/.cache/urpm/mkimage).
                              # Fungeert ook als TMPDIR voor de podman-commitfase zodat
                              # image-blobs geen krappe /tmp doen overlopen.
--exclude PKG                 # Verwijdert PKG uit het uiteindelijke image via
                              # `urpm erase --force --keep-orphans --sync` (herhaalbaar).
                              # Canoniek gebruik: `--exclude python3-zstandard` zodat
                              # firefox' mach niet struikelt over zijn eigen versiepin.
--urpm-ng-source auto|local|media
                              # Waar urpm-ng-core vandaan komt (standaard: auto waterval)
--urpm-ng-core <path>         # Installeer urpm-ng-core vanuit dit specifieke RPM
--allow-disttag-mismatch      # Aanvaardt een lokaal RPM waarvan de disttag buiten het
                              # target-venster valt (standaard: alleen .mgaN. voor
                              # numeriek; .mgaN. en .mga{N-1}. voor cauldron/N — de
                              # packager die op zijn stable-host herbouwt is zonder deze
                              # vlag al gedekt).
```

**Release-identiteit in `--release`.** Het argument accepteert drie vormen:

- `--release 10` — zet de machine vast op een numerieke stable-release.
- `--release cauldron` — zet vast op de bewegende ontwikkelingsboom. Het
  effectieve numeriek (gebruikt voor `.mgaN`-releasetags en het
  `%mgaversion`-macro binnen build-containers) wordt best-effort
  gepeild uit de `media.cfg` van de mirror op het moment van init.
  Offline of bij mislukte peiling blijft het ongedefinieerd en vallen
  consumenten terug op `/etc/mageia-release`.
- `--release cauldron:11` — cauldron met een expliciete numerieke
  target. Wint van de peiling, werkt offline en overheerst de mirror
  wanneer diens `media.cfg` achterloopt tijdens een flip-venster.

> **Achterwaartse compatibiliteit:** `urpm mkimage` blijft behouden als alias voor `urpm image make`.

### Profielen

Profielen bepalen welke pakketten in het image worden geïnstalleerd:

| Profiel | Omschrijving |
|---------|--------------|
| `build` | RPM-buildomgeving (standaard): rpm-build, gcc, make, enz. |
| `ci` | CI/testing: python3-pytest, git, python3-solv, enz. |
| `minimal` | Minimaal bruikbaar systeem met urpm |

Profielen worden geladen uit:
- `/usr/share/urpm/profiles/*.yaml` (systeem, uit het pakket)
- `/etc/urpm/profiles/*.yaml` (lokale aanvullingen)

### Pakketten bouwen

Standaard werkt `urpm build` media en pakketten in de container bij voor de build, zodat builds altijd tegen de laatste repostand draaien. Gebruik `--no-update` om die stap over te slaan bij offline werken of om herhaalde builds te versnellen.

```bash
# Uit source-RPM bouwen (uitvoer naar ./build-output/)
urpm build -i mageia:10-build foo-1.0-1.mga10.src.rpm

# Uit spec-bestand bouwen (uitvoer naar workspace/RPMS/ en SRPMS/)
urpm build -i mageia:10-build SPECS/foo.spec

# Bouwen zonder vooraf media/pakketten bij te werken
urpm build -i mga10-build --no-update SPECS/foo.spec

# Bouwen met lokale afhankelijkheden (bv. libfoo eerder gebouwd)
urpm build -i mageia:10-build SPECS/bar.spec -w 'RPMS/x86_64/libfoo*.rpm'

# Meerdere lokale afhankelijkheden
urpm build -i mageia:10-build SPECS/app.spec \
    -w 'RPMS/x86_64/libfoo*.rpm' -w 'RPMS/x86_64/libbar*.rpm'

# Meerdere builds parallel
urpm build -i mageia:10-build *.src.rpm --parallel 4

# Derdenbouwer: uitvoer als foo-1.0-1.mlo.mga10.x86_64.rpm taggen
urpm build -i mageia:10-build --subrel mlo SPECS/foo.spec

# packager/vendor/dist overschrijven zonder de spec aan te raken
urpm build -i mageia:10-build --rpmmacros ./my-macros SPECS/foo.spec

# Opties
-i, --image <tag>             # Te gebruiken Docker/Podman-image
-o, --output <dir>            # Uitvoermap voor SRPM-builds (standaard: ./build-output)
-w, --with-rpms <pattern>     # Lokale RPMs pre-installeren voor de build (glob, herhaalbaar)
--no-update                   # Auto-update van media en pakketten voor de build overslaan
--runtime docker|podman       # Container-runtime (standaard: auto-detect)
-j, --parallel <N>            # Geïsoleerde multi-container builds (standaard: 1, anders geketend in gedeelde container)
--stop-on-fail                # Keten stoppen bij eerste falende spec (standaard: doorgaan)
--rollback-between-builds     # Rollback van BuildRequires per spec tussen de builds (alias: --rbb)
--keep-container              # Container behouden na build (voor debugging)
--subrel <tag>                # Injecteert %subrel TAG, zodat de uitvoer-RPMs NAAM-VERSIE-RELEASE.TAG.DIST.ARCH.rpm worden
--rpmmacros <file>            # Injecteert FILE als /root/.rpmmacros in de build-container (combineerbaar met --subrel)
--build-cpus N                # Beperkt het parallellisme van de build tot N threads
                              # (rpmbuild %_smp_mflags = -jN + podman --cpus).
                              # Standaard: max(1, nproc - 2), zodat de host twee kernen
                              # vrij houdt voor interactief werk.
--build-memory SIZE           # RAM-plafond voor de container (bv. 8G, 12000M, 16GB).
                              # Doorgegeven aan podman --memory. Standaard: max(2G, MemTotal - 2G).
--full-throttle               # Snelkoppeling: geen CPU-plafond, geen geheugen-plafond.
                              # Overschrijft --build-cpus en --build-memory.
--strict-memory               # Bindt --memory-swap aan --build-memory (podman doodt het proces
                              # bij het bereiken van het RAM-plafond). Standaard: swap onbeperkt,
                              # afgestemd op mock/systemd-nspawn. Gebruik dit in CI waar stil
                              # swappen onmogelijk van een hang te onderscheiden zou zijn.
--net-isolation MODE          # auto (standaard) | strict | off — of %prep/%build/%install/
                              # %check zonder netwerk draaien.  auto bouwt met open netwerk
                              # en waarschuwt als de runtime niet kan isoleren; strict weigert.
                              # --with-network is een alias voor off.
--nocheck                     # Slaat de %check-sectie van de spec volledig over (rpmbuild --nocheck).
                              # Alles of niets: rpm kent geen individuele tests.
                              # De geproduceerde pakketten zijn ongetest.
-y, --auto                    # Beantwoordt bevestigingen met ja. De waarschuwing over de delegatie
                              # blijft zichtbaar, de bouw stopt alleen niet meer om te vragen.
--with FEATURE                # Geeft `--with FEATURE` door aan rpmbuild (%bcond in de spec). Herhaalbaar.
--without FEATURE             # Geeft `--without FEATURE` door aan rpmbuild (%bcond in de spec). Herhaalbaar.
```

#### Resourcelimieten en pariteit met mock

Het trio `--build-cpus` / `--build-memory` / `--strict-memory` is de
belangrijkste hefboom om zware specs (firefox, thunderbird, chromium) te
bouwen op machines die geen 32+ GB reserve-RAM hebben. De standaarden
laten twee CPU's en twee GB RAM aan de host zodat die bruikbaar blijft,
en vooral **swap is standaard onbeperkt** — de container mag koude
pagina's naar de host-swap wegschrijven zoals mocks systemd-nspawn-wrapper
doet. Zonder dat loopt firefox' rustc tegen `SIGKILL` aan ruim voor de
werkelijke RAM-grens op < 16 GB-hosts. `--strict-memory` bindt
`--memory-swap` weer aan voor CI, waar stil swappen niet van een hang te
onderscheiden zou zijn.

#### Netwerkisolatie tijdens rpmbuild

Standaard draaien `%prep`, `%build`, `%install` en `%check` van de spec
onder `unshare --net`, zodat een verdwaalde `curl` of `pip install` geen
ongecontroleerde inhoud in de RPM kan binnensmokkelen.  De loopback blijft
actief en bruikbaar, waardoor testsuites die een lokale socket openen blijven
werken (Test::TCP, Plack, alles wat een daemon start en ermee praat).
Media-update en de installatie van BuildRequires hebben in elke modus
netwerk: alleen rpmbuild wordt afgesneden.

Het aanmaken van de naamruimte vereist `SYS_ADMIN` en het activeren van de
loopback vereist `NET_ADMIN`; `urpm build` kent beide toe aan de
bouwcontainer.  Zonder root-rechten blijven ze binnen uw eigen
gebruikersnaamruimte en betekenen ze niets op de host.  Weigert de runtime
ze, dan bouwt `auto` verder met open netwerk en meldt dat, terwijl `strict`
weigert te bouwen.  Gebruik `off` voor specs die het netwerk legitiem nodig
hebben (upstream-momentopnamen, tarballs spiegelen).

TCP, UDP en ICMP werken allemaal op `127.0.0.1`: `NET_RAW` wordt in elke
modus toegekend, want `ping` heeft een raw socket nodig (een verse
naamruimte zet `net.ipv4.ping_group_range` terug en `/proc/sys` is
alleen-lezen in de container) en een `%check` die localhost pingt zou anders
mislukken.  Het is evenmin een uitweg: zonder route uit de naamruimte
bereikt een raw socket de loopback en verder niets.

#### De testsuite overslaan

`--nocheck` geeft `rpmbuild --nocheck` door aan de bouw, wat de
`%check`-sectie van de spec overslaat.  Het is alles of niets: rpm kent geen
individuele tests, dus valt de hele suite weg.

Twee situaties rechtvaardigen dat.  Een testsuite die niet kan slagen in een
container zonder root-rechten, omdat men daar alleen root is binnen de eigen
gebruikersnaamruimte: de `test_posix` van python doet een `chown` naar uid
2**31 om grote waarden te beproeven, en geen enkele naamruimte zonder
root-rechten reikt zo ver, zodat drie van zijn tests op de bouwmachine
falen terwijl ze op de officiële slagen.  En gewone ontwikkelrondes, waarin
vijf minuten testsuite tussen twee pogingen niets opleveren.

De geproduceerde pakketten zijn ongetest, en urpm meldt dat op de bouwregel.
Meld het ook wanneer u ze verspreidt.

#### Delegatie van identificatoren

Een container zonder root-rechten kan alleen de uids benoemen die zijn
gebruikersnaamruimte vertaalt, dat wil zeggen wat `/etc/subuid` delegeert.
shadow-utils kent er standaard 65536 toe, ruim voldoende voor
systeemgebruikers en te weinig voor een `%check`: de `test_posix` van python
chownt met opzet naar 2**31, om grote waarden te beproeven.  Voorbij het
gedelegeerde bereik antwoordt de kernel met EINVAL en sterft de bouw diep in
een testsuite, met een fout die de delegatie nooit noemt.

`urpm build` controleert die breedte voor de start en toont, wanneer ze te
klein is, de opdrachten om haar te verruimen en vraagt of er toch gebouwd
moet worden.  `--auto` toont dezelfde aanbeveling en vraagt niets; een run
zonder terminal evenmin, want een gescripte bouw heeft niemand die
antwoordt.

Verruimen laat het begin van het bereik staan, zodat images en lagen die al
op schijf staan hun eigenaar behouden.  De wijziging wordt van kracht via
`podman system migrate`, dat geen draaiende container duldt: tot dan houdt
het pause-proces de oude afbeelding in leven, en daarom kan de bewerking
genegeerd lijken.

#### rpmbuild-bcond doorgeven

`--with FEATURE` en `--without FEATURE` worden woordelijk aan rpmbuild
doorgegeven zodat specs met `%bcond_with` / `%bcond_without` gewisseld
kunnen worden zonder rpmbuild rechtstreeks aan te roepen. Voorbeeld: een
firefox-spec met `%bcond_without unified_build` (unified translation
units standaard aan) kan zonder deze gebouwd worden voor een
geheugen-beperkte test via
`urpm build --without unified_build ./SPECS/firefox.spec`.

### Workspace-layout

Voor spec-bestand-builds ondersteunt urpm de standaard RPM-workspace-layout:

```
workspace/
├── SPECS/
│   └── foo.spec
└── SOURCES/
    ├── foo-1.0.tar.gz
    └── patches/
```

De resultaten landen in:
```
workspace/
├── RPMS/
│   └── x86_64/
│       └── foo-1.0-1.mga10.x86_64.rpm
└── SRPMS/
    └── foo-1.0-1.mga10.src.rpm
```

### Voorbeeld-workflow

```bash
# 1. Build-image aanmaken (eenmalig)
urpm image make --release 10 --tag mga:10-build

# 2. Een pakket bouwen
urpm build --image mga:10-build ./mypackage.src.rpm

# 3. Later het image bijwerken om nieuwe repo-pakketten binnen te halen
urpm image update mga:10-build

# 4. Resultaten controleren
ls ./build-output/
```

### Handmatige bootstrap (gevorderd)

Onder de motorkap roept `urpm image make` in een verse chroot `urpm init` aan
om de mediacatalogus te vullen. `urpm init` is rechtstreeks blootgesteld
voor aanroepers die een rootfs buiten het gecontaineriseerde pad moeten
bootstrappen — installer-scripts, VM-schijf-builds of voorgeprepareerde
testroots. Mirrors worden geplukt uit de Mageia-mirror-API en gefilterd
door het `[server]`-blok van `/etc/urpm/conf.d/10-server.cfg`.

```bash
# Een chroot-rootfs voor Mageia 10 bootstrappen
urpm --urpm-root /tmp/rootfs init --release 10 --arch x86_64

# Een eigen mirrorlijst gebruiken
urpm init --mirrorlist 'https://mirrors.mageia.org/api/mageia.10.x86_64.list'

# Opties
--release, -r <version>     # Doel-Mageia-versie (10, cauldron, …)
--mirrorlist <url>          # De automatisch gegenereerde mirrorlijst-URL overschrijven
--arch <arch>               # Doelarchitectuur (standaard: host)
--auto, -y                  # Niet-interactieve modus
--no-sync                   # Media configureren maar de initiële metadata-sync overslaan
```

Nadat je in een `--urpm-root`-chroot hebt gewerkt, ontkoppel je `/dev` en `/proc` die door `urpm init` gemount werden:

```bash
urpm --urpm-root /tmp/rootfs cleanup
```

## Gereedschap voor repository-beheerders

De twee onderstaande commando's zijn bedoeld voor wie een
Mageia-compatibele repository **publiceert**, niet voor wie er van
consumeert. Ze staan samen gedocumenteerd zodat duidelijk blijft welk
de client-metadata levert en welk ze produceert.

- **`urpm appstream`** (clientzijde) — ververst de AppStream-catalogus
  op de huidige machine zodat softwarecentra actuele beschrijvingen
  zien. Woont in `urpm-ng-appstream`.
- **`urpm genmedia`** (serverzijde) — produceert de volledige set
  media-metadata die een mirror aan zijn clients levert. Woont in
  `urpm-ng-genmedia` als apart subpakket, zodat de basis-clientinstallatie
  slank blijft.

### AppStream-metadata (`urpm appstream`)

urpm kan de AppStream-catalogi produceren en verversen die KDE Discover en GNOME Software consumeren:

```bash
urpm appstream generate              # Catalogus uit de pakketdatabase genereren
urpm appstream generate -m core/release    # Beperken tot een specifiek medium
urpm appstream generate --no-compress       # Platte XML in plaats van gzip
urpm appstream status                # Catalogusstatus per medium
urpm appstream merge                 # Per-medium-bestanden mergen tot de eengemaakte catalogus
urpm appstream merge --refresh       # Ook de systeem-AppStream-cache verversen
urpm appstream init-distro           # OS-metainfo-bestand aanmaken (nodig voor Discover/GS)
urpm appstream init-distro --force   # Bestaande metainfo overschrijven
```

### Media-generatie (`urpm genmedia`)

`urpm genmedia` is de serverzijdige tegenhanger van `urpm appstream`:
waar `appstream` catalogi consumeert om client-databases te vullen,
**produceert** `genmedia` de volledige set media-metadata die een
Mageia-mirror aan zijn clients levert. Het is een Python-herschrijving
van het historische `genhdlist3`, geïntegreerd in urpm-ng en apart
verpakt als `urpm-ng-genmedia` zodat de afhankelijkheidsvoetafdruk van
de basis-clientinstallatie niet groeit.

Vanuit een map met RPM-bestanden:

```bash
urpm genmedia /path/to/rpms          # Standaard: RPMs overslaan waarvan de SHA-256 niet is gewijzigd
urpm genmedia /path/to/rpms --clean         # Alles opnieuw genereren, cache genegeerd
urpm genmedia /path/to/rpms --no-hdlist     # De hdlist.cz-uitvoer overslaan
urpm genmedia /path/to/rpms --xml-info      # Regeneratie van XML-info-bestanden forceren
urpm genmedia /path/to/rpms --appstream-info  # AppStream-catalogus genereren
urpm genmedia /path/to/rpms --no-md5sum     # MD5SUM overslaan (sneller voor tests)
urpm genmedia /path/to/rpms --allow-empty-media  # Lege invoermap tolereren
```

Het commando produceert de canonieke layout die elke urpm-ng- of urpmi-client verwacht:

```
media_info/
  hdlist.cz                # Gecomprimeerde binaire pakket-headers
  synthesis.hdlist.cz      # Lichte afhankelijkheidssynthese
  files.xml.lzma           # Per-pakket-bestandenlijsten
  info.xml.lzma            # URL, sourcerpm, licentie, beschrijving
  changelog.xml.lzma       # Per-pakket-changelogs
  appstream.xml.gz         # Wanneer --appstream-info is gezet
  MD5SUM                   # Checksums van het bovenstaande
```

De AppStream-doorloop extraheert de ingebouwde `*.metainfo.xml`-bestanden die door upstream-applicaties (KDE, GNOME, enz.) worden meegeleverd, en genereert een minimale component uit RPM-headervelden voor pakketten die er geen hebben. Pakketten waarvan de inhoud volledig niet-user-facing is (devel-headers, debug-symbolen, statische archieven, pure runtime-libraries) worden **eruit gefilterd** in plaats van met een fallback-``System``-categorie te worden geleverd — ze zouden Discover en GNOME Software vervuilen zonder ooit via een app-store installeerbaar te zijn.

De map `media_info/` wordt tijdens een generatie vergrendeld, zodat gelijktijdig lezende clients altijd een consistente snapshot zien.

## Pakket-README-berichten

`urpm readme` toont de README-berichten die tijdens een transactie aan de gebruiker worden gepresenteerd (Mageia bewaart ze als `README.urpmi` / `README.upgrade`):

```bash
urpm readme                          # README van de meest recente transactie
urpm readme --transaction <id>       # README van een specifieke transactie
urpm readme --list                   # Transacties opsommen die README-berichten hebben
```

## Wees-opruiming

```bash
urpm cleandeps                # Alias voor `urpm autoremove --faildeps`:
                              # verwijdert verweesde afhankelijkheden die door
                              # onderbroken transacties zijn achtergebleven.
```

---

# urpmd - Achtergronddaemon

urpmd is een achtergronddienst met:
- HTTP-API voor pakketbewerkingen
- Geplande achtergrondtaken
- P2P-peer discovery voor LAN-pakketdeling

## API-eindpunten

### GET-eindpunten

| Eindpunt | Omschrijving |
|----------|--------------|
| `/` | Service-info |
| `/api/ping` | Health check |
| `/api/status` | Daemon-status |
| `/api/media` | Geconfigureerde media opsommen |
| `/api/available` | Beschikbare pakketten opsommen |
| `/api/updates` | Beschikbare updates opsommen |
| `/api/peers` | Ontdekte LAN-peers opsommen |

### POST-eindpunten

| Eindpunt | Omschrijving |
|----------|--------------|
| `/api/refresh` | Media-metadata verversen |
| `/api/available` | Beschikbare pakketten opvragen |
| `/api/announce` | Pakketten aan peers aankondigen |
| `/api/have` | Opvragen of een peer bepaalde pakketten heeft |

## Geplande taken

De daemon voert automatisch uit:
- Media-metadata-sync
- Cache-opruiming
- Beschikbaarheidscheck van updates
- Peer discovery (UDP-broadcast)

## P2P-pakketdeling

Wanneer meerdere machines op hetzelfde LAN urpmd draaien, ontdekken ze elkaar automatisch en kunnen ze gecachete RPM-pakketten delen, wat bandbreedte bespaart.

---

# GUI-integratie (Discover / GNOME Software)

urpm-ng levert een PackageKit-backend waarmee grafische softwarecentra pakketten kunnen beheren.

## Installatie

```bash
urpm install urpm-ng-desktop
```

Of installeer de backend rechtstreeks:
```bash
urpm install urpm-ng-packagekit-backend
```

Dat installeert:
- `libpk_backend_urpm.so` — PackageKit-backend
- D-Bus-service `org.mageia.Urpm.v1` — Geprivilegieerde operaties
- PolicyKit-policies — Autorisatieprompts
- AppStream-configuratie — Softwarecatalogusmetadata

## Ondersteunde toepassingen

- **KDE Discover** — Volledige ondersteuning (zoeken, installeren, verwijderen, updates)
- **GNOME Software** — Volledige ondersteuning (zoeken, installeren, verwijderen, updates)

## Hoe het werkt

```
┌─────────────────┐
│  Discover /     │
│  GNOME Software │
└────────┬────────┘
         │
┌────────▼────────┐
│   PackageKit    │
│ (libpk_backend_ │
│    urpm.so)     │
└────────┬────────┘
         │
┌────────▼────────┐
│  D-Bus Service  │
│  + PolicyKit    │
│ (org.mageia.    │
│   Urpm.v1)      │
└────────┬────────┘
         │
┌────────▼────────┐
│  urpm-ng core   │
│  (Python)       │
└─────────────────┘
```

### rpmdrake-ng (Qt6)

Een aparte Qt6-GUI voor pakketbeheer is in ontwikkeling. Zie
`rpmdrake/README.md` voor details.

## Probleemoplossing

```bash
# Nakijken of de D-Bus-service draait
systemctl status urpm-dbus.service

# PackageKit-backend nakijken
pkcon backend-details

# Diensten herstarten na een update
systemctl restart packagekit.service
systemctl restart urpm-dbus.service

# D-Bus-interface nakijken
gdbus introspect --system --dest org.mageia.Urpm.v1 \
  --object-path /org/mageia/Urpm/v1
```

---

# Ontwikkeling & bijdragen

## Vereisten

### Firewall-poorten

Zie het onderdeel Vereisten voor de netwerkpoorten die je voor P2P-deling moet openen.

### Je omgeving opzetten

De repository klonen:

```bash
git clone ssh://git@git.mageia.org/software/rpm/urpm-ng
cd urpm-ng

```


### Dev-modus-configuratie

Maak een `.urpm.local`-bestand in de projectroot aan om de dev-modus te configureren:

```bash
cd /waar/is/urpm-ng

# Dev-modus (poort 9877, gebruikersdata in ~/var/lib/urpm-dev/)
# Naar dev-modus omschakelen
touch .urpm.local
```

Noot: je kunt via het `.urpm.local`-bestand wijzigen waar urpm en urpmd hun data leggen:
```ini
# Eigen basismap (optioneel)
base_dir=/path/lib/urpm-dev
```

In dev-modus wordt data standaard in `/var/lib/urpm-dev/` bewaard en gebruikt de daemon poort 9877.

**Merk op dat urpmd in dev-modus enkel met andere urpmd in dev-modus interageert.**

## De daemon starten

```bash
# Daemon starten (als root, zonder achtergrondmodus)

cd /waar/is/urpm-ng

./bin/urpmd --dev

```

## urpm starten

```bash
# urpm starten (als root in een specifieke console)

cd /waar/is/urpm-ng

./bin/urpm --help

```

## Coderen, testen, bijdragen…

Bijdragen van elke aard zijn welkom: code, testen, vertalen, feedback geven… geen bijdrage is te klein.

Zie `CLAUDE.md` voor ontwikkelingsrichtlijnen en `doc/ARCHITECTURE.md` voor de technische architectuur.

---

# Bekende problemen / TODO

- **`urpm find`-prestaties** — Zoeken in files.xml is trager dan bij urpmf (2,5 s vs. 0,6 s). Behoeft optimalisatie.

---

# Licentie

GPL-3.0 — zie het bestand LICENSE voor details.

# Auteurs

- Maât (Pascal Vilarem)
- Papoteur (Mageia-bijdrager)
- Claude (AI-assistent)
