# Changelog

All notable changes to urpm-ng are recorded here, version by version.

The format is loosely inspired by [Keep a Changelog](https://keepachangelog.com/en/1.1.0/):
each entry lists the dated release, a short summary, and bullet sub-sections
for major features / improvements / bug fixes / packaging / documentation.

For the cumulative catalogue of features available in urpm-ng — not the
release-by-release history — see [`FEATURES.md`](FEATURES.md).

For an active backlog of what is in progress or planned, see
[`TODO.md`](TODO.md) and the per-topic files under
[`doc/TODO_*.md`](doc/).

---

## [0.9.15] — 2026-12-24

A release about what has to survive something.  A hold has to survive
a dependency solve that would otherwise move the package anyway.  A
rule has to survive the process that asked for it, since the one thing
it may need to do is read the code that has just replaced its own.  A
medium has to survive the archiving of its release, which Mageia
announces nowhere.  And a transaction has to survive urpm-ng upgrading
itself underneath it.

All four now hold.  Along the way the operator gains `urpm skip`, a
disc in the drive as a source for the media it carries, a release
surveyed before its mirrors are trusted, and a machine that stays
usable while several gigabytes are written to it.

### Major Features

- **A hold holds.**  One `SOLVER_LOCK` per installed hold, so an
  upgrade that could only happen by moving a held package is set aside
  and reported, naming the hold libsolv itself pointed at.  A hold had
  until now meant "do not ask to upgrade this", the job being left out
  while nothing stopped libsolv from moving the package as somebody
  else's dependency.  `urpm hold` gains `add/remove/list`, `unhold`
  stays as an alias and says the grammar changed.  A spec is resolved
  to the installed build it names before anything is written, so
  `urpm hold add $(rpm -q firefox)` freezes that build instead of
  recording a string the rpmdb does not know, and what was frozen is
  kept in a new `held_evr` column.  Naming a held package overrides
  its hold, after a confirmation that replays the recorded reason; no
  terminal and no `-y` refuses.

- **`urpm skip add/remove/list` masks candidates from the media**,
  kept in `/etc/urpmi/skip.list` so urpmi and urpm-ng read one list.
  The mask was applied by the SQLite loader alone, which runs as a
  fallback when a synthesis is missing or fails to parse, so on a
  normal machine it never applied: a tester had four packages in
  `skip.list`, urpmi left them out of its upgrade and we offered all
  four.  `add_mdk` has already created the solvables by the time the
  mask is known and the binding cannot remove one from a repo, so the
  masked ids leave libsolv's considered set instead.  An empty
  `skip.list`, which is the shipped file, costs nothing.

- **A rule can act once urpm is gone.**  What defines this mechanism
  is the moment it acts, so the moment is what the vocabulary gained:
  `on-completion`, the existing one, and `after-exit`.  Two things
  escape the first by construction, and both are about the process
  rather than the action: it cannot see the code that has just
  replaced its own, having imported its modules before rpm wrote them,
  and it cannot let go of the database it holds for the length of the
  operation.  The deferred half forks, then replaces itself at once
  with a fresh interpreter, which is the one that reads the installed
  code and does the waiting; waiting before the exec held the
  database, its WAL and its shared memory open for the length of the
  wait.  It waits on `os.pidfd_open`, because under smart sync the
  process holding the database is a sibling that neither `waitpid` nor
  `PR_SET_PDEATHSIG` can see.  `migrate-db` joins the verbs, declared
  as existing at the deferred moment only.

- **A waiting line in the history for every deferred action.**  An
  action carried out once urpm is gone happens with nobody watching,
  so the parent writes the line before it goes and whoever acts
  completes it.  `history_actions` carries the rule that asked, the
  verb, its subject and what came of it, which on a failure is the
  only account anyone will ever get.

- **A release that has been archived is followed.**  Mageia publishes
  nothing about its archives: an archived release simply leaves the
  mirror API, so a medium configured before the move kept pointing at
  mirrors that had purged it and only a hand edit could repair it.
  The archive roots are held as data, overridable with
  `[server] archive_roots`, and the API is asked once when every
  server of an official medium has refused the file outright.  That
  decision is taken on the HTTP status and never on a sentence written
  for a human, so a timeout or a certificate error repoints nothing.
  `urpm init --release 9` asks the archive rather than sending the
  operator to find a URL we already know, and `--distrib URL` accepts
  a distribution tree named outright, for which no list is fetched and
  no geographic filter applies.

- **A release is surveyed before its mirrors are trusted.**  The mesh
  rests on every official mirror carrying the whole tree, and that
  stops being true the day a release is archived: mirrors purge it one
  by one, some one architecture only.  Such a server answered every
  connection, served nothing, and was re-linked at the next media
  update.  Schema 41 records the absence as a fact, with the refusal
  that established it and the date, and the mesh linker leaves that
  one hole alone since it is the only one known false rather than
  unverified.  `urpm server test` asks for the survey and
  `urpm server list` shows the verdict.

- **A mounted disc is a source for the media it carries.**  A pressing
  is not a medium of its own: measured on a Mageia 10 x86_64 disc, its
  4488 core packages all match the mirror's Core Release at identical
  NEVRA.  So a disc is a `cdrom` server row linked to media we already
  know, with its own layout per pair, and it stores an identity rather
  than a mount point: every operation finds the disc now by reading
  the mount table and testing that the medium's own synthesis is
  readable underneath, as urpmi does.  Metadata keeps preferring a
  mirror, since a pressing is a subset and letting it win shrank a
  medium to 33 packages, while files prefer the disc: it is local and
  spares the shared mirrors.  The download plan takes a local source
  out of the bandwidth arithmetic entirely, where it had been entering
  at the 1 KB/s fallback and serving 359 packages of 2748 while
  carrying 70% of them.

- **The machine stays usable during a long operation.**  A tester's
  mga9 to mga10 upgrade froze the whole desktop for minutes, down to a
  D-Bus reply timing out, with swap untouched and 1.5 GB free: the
  device was saturated and the session starved behind it.  `ionice`
  could not prevent it, an I/O priority covering the reads and
  synchronous writes a process issues and never the gigabytes of dirty
  pages the kernel flushes later on its behalf.  Only per-cgroup
  accounting follows those, so the transaction and the download now
  run in a cgroup v2 of their own, through sysfs alone.  `io` without
  `memory` is refused rather than accepted as a fix, since it would
  govern reads only.  The weight is relative by design: urpm-ng runs
  on a 2 GB laptop and a 128 GB workstation and cannot know which.

- **One capability grammar, on both halves of the catalogue.**  0.9.14
  fixed the libsolv half and named what it left open.  The synthesis
  stores a dependency as one string, constraint included, and
  `whatrequires` compared the bare name for equality, so it never
  matched a versioned entry: 116 995 of the 516 011 requires rows on a
  full install, 22.7%.  The media-side verbs now bring their
  candidates with the prefix scan the capability index already serves
  and keep those the provider satisfies, with rpm's own rules.  On the
  parsing side, a capability name was stopped at its first `[`, which
  a PEP 508 extra puts inside the name: 400 provided capabilities and
  55 required ones are in that shape in mga10, and
  `python3dist(setuptools-scm[toml])` went in as something nothing can
  ask for.  A boolean dependency now goes to `pool.parserpmrichdep`,
  no `pool.select` flag evaluating one, not even `SELECTION_REL`.

- **`--json` is answered by `search` and `show`.**  The flag comes from
  the shared display parent, so thirty-three parsers accept it, and
  these two are the first to honour it.  Both answer before anything is
  phrased for a human, with a deliberate list of fields rather than the
  database row as it stands, which carries a primary key, a hash and
  timestamps of ours that would become a contract the day a script read
  them.  The thirty-one others accept the flag and ignore it, as
  before.

- **`[display] show_all` decides whether long lists come out whole**,
  for the install plan, the skip reasons, the dependencies of a
  history entry, the files of `urpm find` and the distupgrade plan.
  One key, since they are the same question asked by different
  commands, written by `urpm config show-all yes|no`, with
  `--show-all` and `--no-show-all` as a pair overriding it for a run.

- **A pasted package spec is arbitrated rather than cut.**  Mageia
  ships Names shaped exactly like a name-version-release,
  `kernel-desktop-devel-6.18.22-1.mga10` among them, so no syntactic
  rule tells those from a versioned spelling, and both sides were
  deciding by regular expression.  The media side asks the catalogue:
  among the token and every prefix of it ending before a hyphen, the
  longest one the media carry wins, in one indexed query.  The
  installed side asks rpm's own `RPMDBI_LABEL` index, the one `rpm -q`
  looks through, so `urpm mark auto $(rpm -qa | grep firefox)` stops
  reporting every one of them as not installed.

### Bug Fixes

- **A committed transaction was failed by its own tail.**  Upgrading
  urpm-ng with urpm replaces its own files mid-transaction, so from
  the commit onwards the process holds two generations: the modules it
  had already imported, and the ones it imports afterwards, read from
  the new files.  The new tail called an in-memory object with an
  argument its class did not have yet, and a committed, recorded
  transaction ended on a `TypeError` and exit code 1.  Nothing in the
  old version could prevent it, the call being written in the new one.
  `urpm/core/mixed_code.py` owns the four shapes this takes, and a
  probe replays a real 0.9.13 upgrade in a child interpreter, which
  found three of them.  The tail can no longer fail a committed
  operation, nor can a second Ctrl+C unmake one.

- **The per-package verdicts reach the parent under smart sync.**
  There the parent returns to its caller as soon as the extractions
  are over, so it never reads the message that ends the operation and
  the list of what rpm was asked to do has to reach it earlier.  That
  message was only sent when it had a README to deliver, so a
  transaction without one left every package row on the `planned`
  status it was opened with: 24 rows out of 1912 on a live machine had
  reached `done`.  Since every post-operation rule matches on `done`,
  the rules 0.9.14 brought to life could still not fire here.  The
  D-Bus path, the one an upgrade from Discover takes, now writes its
  history too, and answers its `GetUpdates` before stepping aside:
  packagekitd addresses us by our unique connection name, its call
  arrived five milliseconds before our own `ReleaseName`, and Discover
  reported a disconnection for an operation that had succeeded.

- **A deferred action handed over by the D-Bus service was killed
  before it could act**, every time, while the same action from the
  command line completed every time.  A process forked from a systemd
  unit stays in that unit's cgroup, `setsid` detaching the session and
  changing no cgroup, and `urpm-dbus.service` has the default
  `KillMode=control-group`: what the watcher waits for is that service
  going away, so it was signalled at the exact instant it was meant to
  act.  It now leaves for a cgroup of its own first, a sibling of the
  transaction's rather than the same one, so a deferred action is not
  throttled like bulk I/O.

- **urpmd stranded two descriptors per request.**  Reported from a beta
  tester: a core at 100% and a log filling with "Too many open files"
  on `/proc/loadavg`, on its own lock file and on the database.
  Closing the connections is not the fix, and measuring says so:
  SQLite's unix VFS defers closing the main database file while the
  process holds another connection to the same inode, because that
  close would drop every POSIX lock it holds.  A finished thread's
  connection is reused instead, after a rollback in case it was left
  mid-transaction, and 1000 sequential requests settle at 5
  descriptors where they used to need 2000.  The 100% CPU was the
  consequence: on `EMFILE`, socketserver swallows the accept error and
  selects again on a socket that stays readable.

- **A mirror in the middle of its rsync was imported as the truth.**
  `MD5SUM` sorts before `synthesis.hdlist.cz`, so such a mirror
  publishes the new checksums while still serving the previous
  synthesis.  Both files were downloaded in the same sync, the hash of
  the body was computed, the advertised hash was read, and the two
  were never compared: the medium went into the database short of
  several hundred packages and the freshness shortcut then answered
  "up to date" for good.  A packager hit it as a BuildRequires no
  package in the medium could satisfy.

- **A stalled mirror held an archived release undiscoverable.**  A
  mirror that times out says nothing about the file, yet counted as
  "did not refuse", so one slow server kept the verdict false for ever
  and the archive was never looked for.  Exhausted retries now charge
  the server and take it out of the pool, and the relocation a
  repointing causes is reported rather than silent.  A certificate
  that does not cover its own host name is a permanent condition of
  the host: twenty-one packages had cost some sixty attempts and a
  minute of waiting for an answer that could not change.

- **SQLite's parameter ceiling, hit in the field at 34 373 values.**
  A medium whose metadata source changed to a smaller one left that
  many obsolete rows to drop, and `media update` died on "too many SQL
  variables" after the download had already succeeded.  The large sets
  are bound as a single JSON array that `json_each` unrolls; JSON1 is
  built into SQLite by default since 3.38 and mga9 ships 3.40.1, so
  the mga9 urpm-ng that runs during a distupgrade supports it.

- **A 32-bit machine came out of a release upgrade with every medium
  disabled.**  A release's x86_64 catalogue declares no 32-bit section
  at all, so the foreign tree was never fetched and nothing could
  inherit anything; stage 1 now lists the architectures the source
  media were enabled on and follows each of them, non-fatally.  A
  foreign tree is entered under the name it gives itself, release 10
  serving i586 as an alias of i686.  The inheritance key compared
  architectures as literal strings, and that tree was renamed between
  9 and 10, so it compares a slot now.  On the same path, inheritance
  had been keyed on a short name only our own catalogue produces, so a
  tester's sixty target media were created, none enabled, and libsolv
  was blamed for returning no action.

- **A custom medium was tagged with this machine's release number.**
  Wrong on a cauldron, where the release is called cauldron and the
  number is what it will be called later, which made a local medium
  tagged 11 among cauldron media refuse to resolve anything at all,
  and wrong on a foreign root, where this machine says nothing about
  the tree being configured.  The media already configured answer
  first, a release they agree on being the bucket the new row belongs
  in.  A URL whose tail is `SRPMS` now anchors the version and
  architecture split the way an architecture segment does, and the
  knowledge that decides all this moves out of five disagreeing copies
  into `release_segment.py`.

- **A local medium declared by a bare path was left behind** by the
  post-upgrade urpmi sync, so a release upgrade ended with urpmi still
  pointing at the previous release's discs.  A bare path is an address
  on a header line and nothing but a device or directory option
  elsewhere, which is what the configuration format actually says.  A
  local medium is also never disabled for being unreachable: a disc
  out of the drive is absent without being gone.

- **An image could not install urpm-ng-core from its own media.**  The
  probe asking whether a medium of the target provides the package ran
  `urpm q --qf`, and `q` is `search`, which has no `--qf`: it exited 2
  on every image ever built, so every image looked as if it had no
  media at all.  The order between the two sources was wrong too, the
  official media carrying an older urpm-ng, so `urpm image update`
  reported a refreshed image that had not moved.  A cached minimal
  image now records the sources phase 1 declared its media from, since
  the cache key could not tell October's live mirrors from December's
  archive.  And `podman unshare` is handed the operator's environment
  again: it resolves `HOME` and the `XDG_*` variables into its
  rootless storage before it execs anything, so the hermetic bootstrap
  environment sent it looking under the chroot.

- **The local medium of a chain build was never created.**  `urpm
  media add` takes one positional and the chain passed three, so
  argparse exited before doing anything, every time.  The RPMs were
  copied into its directory all the same and a package built at step N
  stayed invisible at step N+1, which is the one thing that medium is
  for.  A new guard takes every `urpm` command line the sources hand to
  a container, found in the tree rather than listed by hand, and
  requires that the real parser accept it and that a command defining a
  non-interactive switch be given it.

- **A transaction counted what it asked for, not what happened.**  rpm
  reports the end of an installation even when the payload failed to
  extract, so a transaction that installed nine of ten announced ten,
  and the removal paths counted the names handed to the child and
  returned 0 whatever rpm did with them.  The five removal paths share
  one outcome report now; install, remove, autoremove, cleandeps, undo
  and rollback judge their outcomes, name what stayed behind on stderr
  and exit 2.  `@System` is filled by `add_rpmdb` with
  `REPO_USE_ROOTDIR` instead of a loader written here, which dropped
  every path requirement: a chroot plan was computed against the host,
  3058 solvables without the flag and 2 with it.

- **`urpm install` answered "Nothing to do" where the medium carried a
  newer build.**  The held-back explanation asks the solver again in a
  shape that cannot stay silent, and tells a capability on its way out
  of the transaction from one nothing provides at all.

- **The bloc choice installed 8.9 out of 8.4, 8.9 and 8.10.**  The
  `--prefer` dialog had been taught rpm ordering, the bloc choice had
  not, and the bloc choice is the one that installs.

- **`urpm genmedia` stopped on "error reading package header"** and
  said nothing else: not which file, not why, with three hundred and
  forty packages in the directory and one of them a zero-length
  leftover from an interrupted copy.  The failure names the file and
  its size, and `--no-bad-rpm`, documented as skipping bad RPMs, is
  consulted at last.  Failing stays the default: a truncated package
  in a publishing tree is something to see, not to work around.

- **A spec's `%include` was resolved against `$HOME`.**  rpm derives
  `%_sourcedir` from it, which is wrong for a spec sitting in an
  rpmbuild tree, and gdb's spec includes a file kept in that tree's
  `SOURCES`.  The macro is defined only when the spec sits in a
  `SPECS/` with a `SOURCES/` next to it, since overriding it for a
  spec outside such a tree loses the include the default would have
  found.

- **A missing file index could not be repaired.**  `urpm f` told the
  operator to run `urpm media update`, which answered "up to date" and
  skipped the medium, the deferred half of a sync running only for
  media whose synthesis had moved.  That is true of an index that
  exists and false of one a failed tail never wrote, which left the
  operator inside a closed loop.  `cache stats` and `cache flush` were
  also looking under `~/.cache/urpm`, where no payload ever lives, and
  reported no cache on 1.3 GB of it.

- **The progress widget opened a blank band and erased the summary.**
  Defining a scroll region homes the cursor as part of its definition,
  so every region change is bracketed now and the cursor is hidden for
  the widget's lifetime.

- **A redirected log told the story backwards.**  Python buffers a
  redirected stdout in blocks where a container or an rpm scriptlet
  writes to the same descriptor directly, so in an image build log both
  phase announcements arrived after the 1265 lines of the container
  they introduced.  Stdout is line buffered when it is not a terminal,
  and before the first print.

- **`geturpm.sh` installs on a machine that has no urpm-ng, and stops
  there.**  Deducing where urpm-ng should come from was the mistake:
  the script short-circuited to an upgrade as soon as a medium offered
  the package, which stopped meaning "mgabiz is declared" once urpm-ng
  landed in the official repositories, so a tester asked for a test
  build was served the official one.  A machine that already has
  urpm-ng is now told so and pointed at the media add, update and
  upgrade commands, upgrading being urpm-ng's own job.

### Improvements

- **The shell completion describes the CLI that exists.**  An audit of
  the whole surface against argparse found drift in every direction:
  45 subcommands offered `--json`, `--flat` and `--show-all` where
  those sit on the parent of a group and not below it, `update`
  offered `--files` where the flag is `--force`, `media set` offered
  four flags that do not exist, three verbs of `urpm server` were
  never offered, `audit`, `genmedia` and `system` were routed to no
  handler at all, and some sixty real options were never proposed.
  The test now reads both sides for the 16 verb lists and for the
  options of every command and every branch of a group, where it used
  to compare five lists and, by its own docstring, no option at all.

- **Two installed builds of a package no longer merge into one size.**
  `rpm -q --qf "%{SIZE}"` with no newline in the format hands back the
  sizes of every installed build glued together, and `isdigit` accepts
  the result: a reference total came out at 166 TB while an upgrade
  held two builds for the length of its transaction.

- **The orchestrator tests stop reading the machine's own reboot
  state**, which made them pass or fail according to whether whoever
  ran them had rebooted.

- **Code and comments in English throughout.**  28 test files and 31
  product files were translated, the token streams compared before and
  after so that no string literal differs and no msgid moved.

### Packaging

- **`Requires: bm` is dropped.**  It was added on the premise that
  `urpm build` and `urpm image make` shell out to it, and nothing in
  the shipped code invokes bm anywhere, so every machine installing
  `urpm-ng-core` pulled a packaging wrapper, including the minimal and
  container case the subpackage targets.  `Requires: rpm-build` stays
  for a different reason than the one written: rpmbuild only ever runs
  inside the build container, but rpm-build also owns rpmspec, which
  `urpm install -b <spec>` runs on the host.

- **urpmd is restarted once on an upgrade**, `%post daemon` having
  carried two try-restart blocks doing the same job a few lines apart.

- **Schema v38 to v41**: a disc's layout per server and medium, the
  build a hold froze, the waiting line of a deferred action, and the
  record that a server no longer carries a release.  Each is an added
  column or a plain create, an operator's holds and history being
  their own decisions.

### Documentation

- **The seven manual pages are aligned with the CLI.**  Nothing
  generates them and nothing checked them, so man/en was missing
  eleven options and the whole `urpm system` section, four options
  dead since 0.7.x were still described, and the de/es/nl/pt pages
  were a generation further behind.  A test keeps it true in both
  directions.  Command-entry parity for the translations stays open:
  the pages diverge structurally, which is the first thing a po4a
  migration would need fixed.

- **The project left GitHub for Mageia's forge.**  The clone command,
  the issue tracker, the homepage and bugtracker of the five AppStream
  metainfo files and the BUGS section of the sixteen man pages all
  pointed at an address that is now wrong.  `urpm image make
  --urpm-ng-source` loses its `github` value with them, an image no
  longer being able to fetch urpm-ng-core from a GitHub release.

- **Each README points at `man urpm`** under its command-line section,
  documents the distribution upgrade from a declared disc with the two
  guard rails an operator meets, and drops `genmedia --incremental`,
  which has not existed since incremental became the default.
  `distro-switch` is documented as `urpm config version-mode`.

- **First-pass translations in the six languages** for every new
  message, and `po/POTFILES.in` now lists the helper modules whose
  strings had been shipping untranslated while msgfmt reported 100%.
  The word "obsoletes" leaves the hold messages: used as a noun it was
  read as a plural adjective by every catalogue, so the message told
  the user their packages would be replaced by outdated ones.

---

## [0.9.14] — 2026-09-28

A release about a mechanism that had never run.  The post-operation
rules shipped in the 0.9 cycle were inert on every machine: the
per-package verdicts they are conditioned on were never written, so
every condition keyed on a finished package was false.  They fire now,
and the first rule to use them keeps urpmi's own configuration on the
release you have just upgraded to.  A second defect surfaced on the
way: a dependency was matched on its capability name alone, and the
version constraint dropped.

### Major Features

- **Post-operation rules actually fire.**  The method that closes a
  package's history row had no caller.  Every row stayed `planned`,
  and a distupgrade recorded no package rows at all, so a rule waiting
  for a package to be installed waited forever.  The verdict is now
  read from the rpmdb once the transaction is over, rather than from
  rpm's callback, which reports the end of an installation even when
  the payload failed to extract.  Install, upgrade, erase, distupgrade
  and the Tx B retry all write it; a `--test` runs no transaction and
  leaves the history untouched.  Rules are read from
  `/usr/lib/urpm/hooks.d/` and can be masked by a file of the same
  name in `/etc/urpm/hooks.d/`.

- **urpmi's media follow the release.**  A distupgrade left urpmi
  pointing at the release you came from, so the two package managers
  disagreed about the machine they share.  The shipped rule moves the
  URL-direct media in the two shapes measured in the field: the
  release as a path segment (`/distrib/9/x86_64/media/…`, including
  the `mageia9` and `mga9` spellings community mirrors use) and the
  release inside the mirror API file name (`mageia.9.x86_64.list`),
  which is what `urpmi.addmedia --distrib` leaves behind for every
  official medium.  A number that only looks like a release is left
  alone: a mirror publishing Mageia under its own numbered directory
  keeps it.  An entry no rule could move is named to the operator
  rather than silently skipped, and the previous file is kept as
  `urpmi.cfg.urpm-ng.bak`.

- **A medium with nothing published for the new release is switched
  off.**  A third-party repository is free to lag behind a release, or
  to publish it under another URL scheme, and the entry just rewritten
  then answers 404 on every urpmi run.  Each rewritten URL is checked
  with a single `HEAD` on its `media_info/synthesis.hdlist.cz`; a 404
  adds `ignore` to the block and names the medium, because putting it
  back means finding the new URL by hand.  Any other answer, and an
  unreachable server, change nothing.  The official media travel by
  mirror list and are cloned from one reference, so they are not
  checked: an absent one is absent everywhere.

- **The end-of-distupgrade report covers the whole distupgrade.**  Tx B
  does not commit once, it commits in batches, twenty-two of them on
  the machine this was measured on.  A single transaction id named
  only the last, so the scriptlet output and the `.rpmnew` list
  dropped the other twenty-one.  The perimeter is now read from the
  history, from a boundary kept in the distupgrade state.

- **Phase A is treated as the upgrade it is.**  The preparatory
  upgrade runs its own post-upgrade rules, and keeps the scriptlet
  output it used to discard.

### Bug Fixes

- **A dependency was matched on its name, and its version dropped.**
  Two packages installable side by side provide the same capability at
  two versions: `lib64gnome-desktop-gir3.0` provides
  `typelib(GnomeDesktop) = 3.0`, `lib64gnome-desktop-gir4.0` the same
  name at `4.0`, and each consumer asks for one of them precisely.
  Every reverse-dependency walk compared capability names alone, so
  the dead package looked required by every consumer of the live one:
  `urpm autoremove` never proposed it, `urpm rdepends` named a package
  as its own predecessor's dependent, and `urpm e` could offer to
  remove the version that was still in use.  On a machine fresh out of
  a distupgrade, `urpme --auto-orphans` found two leftovers that
  `urpm autoremove` could not see.

  One module now answers the question, with rpm's own comparison
  rules, for the six orphan detectors, the reverse-dependency verbs
  and the install-ordering graph; the two paths that already held a
  libsolv pool ask it rather than rebuilding an index by hand.
  Measured on a full pool: 10 652 of 225 628 dependency edges were
  imaginary.  The orphan list of a 3 116-package system is unchanged,
  which is the expected outcome where no two versions of a capability
  coexist.  The database-side query is not covered yet: on the media
  half, `urpm rdepends` still misses the requirements that carry a
  version.

- **A service restart asked for during a distupgrade is declined**, and
  said so as a notice: the running session is still on the previous
  release, so restarting is a policy decision rather than a failure.

### Packaging

- **A lighter core.**  The container tools (`urpm build`,
  `urpm image`, `urpm mkimage`), the image profiles and the five
  modules behind them move to `urpm-ng-build`, on the pattern
  `urpm-ng-genmedia` already used.  The verbs stay in `urpm --help` on
  a machine without it, and answer with the name of the package to
  install instead of a traceback.

- **`urpm cleanup` was two unrelated jobs behind one flag**, a chroot
  unmount that belongs to the build side and a history migration that
  belongs to core.  They no longer share a code path.  Splitting them
  at the level of the public verb belongs to the history rework.

### Documentation

- **First-pass translations in the six languages** for every new
  message.

---

## [0.9.13] — 2026-09-24

A release about waiting less and removing less.  `urpm media update`
hands the terminal back once the synthesis is in, instead of holding it
for two minutes over a file the next install will never open.  And
`urpm autoremove` stopped offering to remove packages that are still in
use.  It did so on any machine carrying two versions of a same name,
which is what a distupgrade leaves behind.

### Major Features

- **`urpm media update` returns once the synthesis is in.**  A refresh
  moves two very different piles: 4.8 MB of synthesis across a typical
  fifteen media, which a resolution reads, and 36.3 MB of
  `files.xml.lzma` plus the AppStream catalogue built from it, which
  only `urpm f`, `urpm show --files` and the distupgrade file-provides
  injection read, later.  That tail is one file, 23 MB for
  core/release, on a four-worker pool where the other three finish
  early and wait; at 300 kB/s it is two minutes of waiting.  A bare
  `urpm media update` now returns after the head and hands the tail to
  urpmd.  Without urpmd it runs synchronously, as before, and a named
  medium is always synchronous.

- **Sizes say what is left to fetch.**  The download total was summed
  over the whole plan and shown before anything looked at the cache, so
  a resumed distupgrade announced it would download everything again.
  The summary now splits what is already on disk from what will really
  cross the network, at all four confirmation sites.

- **`urpm f` says which media it could not search.**  It answers from
  the indexes already on disk and never downloads, so a medium whose
  index is absent, unreadable or an empty stub was skipped in silence,
  and "no package contains X" read as a complete search.  Skipped media
  are listed after the results, with the reason, in full, whatever the
  outcome.

### Bug Fixes

- **`urpm autoremove` offered to remove packages that were still in
  use**, and rpm refused the transaction after the operator had
  confirmed it.  Two independent causes.  The dependency maps were
  keyed on the package name with a plain assignment, so a name
  installed twice lost one of the two sets of requires and the packages
  it needed looked unreferenced; the verdict even depended on the order
  rpm happened to enumerate the rpmdb in.  And taking a package out of
  the removal list did not take out what it depends on: declining to
  remove `dhcp-client` still queued `dhcp-common`, which it requires
  exactly.

- **The protection lists applied to one removal path out of three.**
  Auditing every erase site turned up a hole wider than the report
  that started it: the blacklist and the redlist were read in exactly
  one place, so `autoremove --interactive` and `cleandeps` were free
  to offer a package the classic path refuses to touch.  A list whose
  purpose is to keep a system bootable did not apply to the flow most
  likely to be used right after a distupgrade, which is when the
  orphans appear.  The three paths now share one reading of both
  lists and one rescue of what the survivors still need; the triage
  reports what it pulls back at planning time rather than leaving rpm
  to reject the transaction after the confirmation.

- **A rejected removal truncated its own diagnosis.**  Each line names
  a package that has to be kept, and the report stopped after three of
  them, so 36 unsatisfied dependencies read as a puzzle.  The removal
  paths now print all of them.

- **Install sizes were wrong in three ways.**  A local `.rpm` announced
  a 0 B footprint and 390.9 MB freed on an upgrade that in fact left
  the disk 2 MB heavier: the compressed payload was read as the space
  the root filesystem would hold, a local package had no file size at
  all, and the freed volume was gross rather than net.

- **Commands the machine cannot run were handed out.**  Mageia installs
  neither `sudo` by default nor the first user into a sudoer group, yet
  eight messages spelled out `sudo …`, the quick-start guide being four
  of them in a row.  Each command is now rendered with the escalation
  this machine can actually offer, or named bare.

- **A `media_info` file left at 0600 by an older build stayed that
  way**, because a download path only chmods what it actually fetches
  and a file is fetched when its MD5 changes.  `urpm f` then answered
  "nothing found" instead of "I cannot read this index".  A sync now
  restores the published mode on a named, closed list of artefacts.

- **Yes/no prompts only understood English and French.**  A prompt that
  defaults to yes needs its own answer reader; a German or Dutch "no"
  was taken for a "yes".

- **A failed removal claimed it had succeeded.**  Six call sites in
  `cleanup.py` and `history.py` printed `[N/N] done` unconditionally,
  one line before reporting the failure, and rpm rejects a transaction
  at `ts.check()`, before touching a single package.  The dependency
  error itself was a raw rpmlib tuple, and now names the package, the
  capability and the version constraint.

- **`urpm distupgrade --help` was half French in the English text.**

- **`media add --import-key` announced a URL it would not fetch**, a
  doubled slash when one was typed.

### Improvements

- **The translation backlog is cleared**, six languages complete, zero
  fuzzy.  `urpm/core/resolution/diagnose.py` was the only module
  calling `_()` that was missing from `POTFILES.in`, and its msgids
  were written in French, so every user in every locale read French
  there.

- **One home for `@System` and `@LocalRPMs`**, the two libsolv
  pseudo-repositories, instead of thirty-six literals.

- **The test suite no longer depends on translated wording**, so a
  rephrasing by a translator cannot break it, and the rpmsrate parser
  is now exercised against the file the distribution ships rather than
  a hand-placed copy.

---

## [0.9.12] — 2026-09-18

`urpm install` now takes a URL.  And building got unblocked: `urpm build`
could not compile python, whose `%prep` died restoring file ownership
and whose test suite could not run in a rootless container, while
`urpm image make` stalled on a key confirmation nobody could answer.  A
Mageia spec now builds untouched with its `%check` passing, and the
packaging review is applied.

### Major Features

- **`urpm install` accepts a URL.**  `urpm i
  https://host/path/pkg.rpm`, mixed freely with package names and local
  files.  A URL used to satisfy `is_local_rpm` (it ends in `.rpm` and
  holds a slash), so it was handed to `Path()` and the command died on
  « file not found » having never tried to fetch anything.
  `file:///path/pkg.rpm` failed the same way, the scheme never being
  stripped.

  The package is fetched first, then treated exactly like a file
  already on disk: header read, signature verified unless
  `--nosignature`, dependencies resolved from the configured media.
  That is the point of fetching it rather than teaching the resolver
  about URLs.  A body that is not an RPM, the usual shape of a mirror
  answering 404 with an HTML page, is refused and leaves nothing
  behind, and neither does a failed transfer: no partial file, so a
  retry never resumes onto a truncated body.

  The file lands in `/var/lib/urpm/downloads/`, beside `medias/` and
  never inside it.  That tree mirrors a remote one medium by medium and
  every file in it is expected to correspond to something its mirror
  serves; a package named by a URL belongs to no medium, so filing it
  under one would leave that medium's cache disagreeing with its source
  for no benefit.  It is cache all the same, so `urpm cache flush`
  sweeps it and `urpm cache clean` counts it as an orphan, no medium
  claiming it.

  Dependencies are not looked for next to the URL: for a local file the
  sibling directory is scanned for candidates, and there is no remote
  equivalent.  `--install-src` takes a URL too, for symmetry — that
  option is redundant in the first place, a `.src.rpm` being
  recognisable from a binary one, and is to be revisited.

### Bug Fixes

- **Network isolation made non-root file ownership unrestorable.**
  Every `rpmbuild` ran under `unshare --user --map-root-user --net`, a
  detour taken because `unshare --net` needs `CAP_SYS_ADMIN` and the
  container had none, while creating a nested user namespace grants it
  for free.  The detour cost more than it bought: `--map-root-user`
  writes a one-line `uid_map` (`0 0 1`), so uid 0 is the only
  translatable identity in there and every `chown` towards another uid
  answers `EINVAL`.  python's `%prep` died unpacking its documentation
  tarball, whose files belong to uid 1000:

      tar: …/genindex-T.html: Cannot change ownership to uid 1000,
           gid 1000: Invalid argument

  Every spec unpacking an archive owned by a non-root user, or chowning
  to a system user in `%install`, hit the same wall.

  The capabilities now come from the container itself: `SYS_ADMIN` to
  create the network namespace, `NET_ADMIN` to bring its loopback up,
  and `NET_RAW` in every mode because `ping` opens a raw socket that
  podman no longer grants by default and a `%check` pinging localhost
  would otherwise fail.  No user namespace is created, the identity map
  stays whole, and the network is still cut: only `lo` is present, name
  resolution is dead, and a raw socket reaches the loopback and nothing
  else.

  `--net-isolation auto|strict|off` exposes the choice.  `auto`, the
  default, isolates and falls back to an open network with a visible
  warning on a runtime that cannot; `strict` refuses to build in that
  case; `off` leaves the network open.  `--with-network` is kept as an
  alias for `off`, so no existing command line changes behaviour.  The
  verdict comes from running `unshare --net true` in the container
  rather than from what podman was asked for.

- **`urpm image make --import-key` asked a question nobody could
  answer.**  The confirmation ran inside the container: `media add
  --import-key` prints the key's id, fingerprint and uid, then asks.
  But it is run through `podman exec`, which gets a pseudo-terminal for
  its output and no stdin, so the question appeared, waited, and the
  media add aborted on end-of-file — failing the whole image build on
  an operation the operator had already consented to.

  `--import-key` on the `urpm image make` command line *is* the
  consent, so the second question is gone.  The key's identity is still
  printed, the container's output being streamed through.  `--auto`
  travels with `--import-key` and only with it: without a key to
  import, that command asks nothing, and a blanket yes would be one
  nobody requested.  Every other `urpm` command run inside a container
  was audited; `install`, `upgrade`, `erase` and `rollback` already
  carried `--auto`, and this was the only site.

### Improvements

- **`urpm build` checks the id delegation before starting.**  A
  rootless container can only name the uids its user namespace
  translates, and `/etc/subuid` delegates 65536 by default.  That is
  plenty for system users and short for a `%check`, which is ordinary
  code and may name any uid the kernel accepts: python's `test_posix`
  chowns to 2³¹ on purpose, to exercise large values.  Past the
  delegated range the kernel answers `EINVAL` and the build dies eleven
  thousand log lines into a test suite, on an error that never mentions
  delegation.

  The check reads the width first and, when it is too narrow, names the
  exact `/etc/subuid` line to replace, gives the commands for a root
  shell (not `sudo`, since the `podman system migrate` that follows has
  to run back as the packager), and asks whether to build anyway.  An
  uncanonical layout, several ranges or uid and gid delegated
  differently, gets prose instead of a `sed`: a wrong `sed` there locks
  a user out of rootless containers entirely.

  Widening keeps the range start, so the first ids keep the same
  translation and images already on disk stay valid.  The change takes
  effect through `podman system migrate`, which needs no container
  running: until then the pause process holds the old map alive, which
  is why the edit can look ignored.  With the delegation widened,
  python 2.7.18 builds with its full test suite passing, spec
  untouched.

- **`--auto` / `-y` on `urpm build`.**  Answers confirmations yes.
  Today that is the delegation warning: the recommendation is still
  printed, the build simply does not stop to ask.  A run with no
  terminal behaves the same way, a scripted build having nobody to
  answer.

- **`--nocheck` skips a spec's `%check` section.**  Handed to
  `rpmbuild`, so it is all or nothing: rpm has no notion of an
  individual test.  For a suite that cannot pass in a rootless
  container, or simply to shorten a development iteration.  Only the
  `-ba` pass takes the flag, `-br` stopping before `%build`.  The
  packages produced are untested and the build line says so.

### Packaging & Distribution

- **The spec review is applied**, seven points of eight, each checked
  against the packages on a Mageia 10 machine rather than taken on
  trust, then built and installed before committing.

  `Requires: python3` is redundant in both specs: rpm generates
  `python(abi) = 3.13` from the `.py` files and only python3 satisfies
  it.  rpmdrake-ng's `%post` and `%postun` are gone entirely, since
  desktop-file-utils ships a `transfiletriggerin` on
  `/usr/share/applications/` and hicolor-icon-theme ships both a
  `transfiletriggerin` and a `transfiletriggerpostun` on
  `/usr/share/icons/hicolor/`; that also drops two generated `Requires`
  on `/bin/sh`.  `%setup` gives way to `%autosetup -p1`, and to
  `-a 1` for urpm-ng's second source.  `python3-setuptools` and
  `python3-wheel` are hard requirements of pyproject-rpm-macros.

  Two points were not applied.  pyproject-rpm-macros stays: on Mageia
  `python3-devel` is provided by `lib64python3-devel`, which pulls
  nothing that would expand `%pyproject_install`.  And `python3dist()`
  fits four dependencies out of seven: `python3-curl` provides
  `python3dist(pycurl)`, not `(curl)`, and the three
  `python3-pyside6-*` provide no `python3dist` capability at all, so
  converting them would make rpmdrake-ng uninstallable.

---

## [0.9.11] — 2026-09-15

Three bug fixes, all from beta-tester reports on 0.9.10.  A fresh
install on cauldron could reach no mirror at all, `urpm genmedia -v`
printed a traceback instead of a log line, and the spec carried
seventeen rpmlint warnings.

### Bug Fixes

- **A fresh cauldron install reached no mirror at all.**  Every enabled
  medium was listed as having no server, and `urpm media update` failed
  on all of them.  The servers were never at fault: the mirror list was
  fetched correctly and six mirrors added.  The media pointed at
  `11/x86_64/media/…`, a tree no mirror serves until release day, so the
  server probe — a HEAD on `<server>/<path>/media_info/MD5SUM` — answered
  404 for all forty-five and not one link was created.

  The `%post` imports `urpmi.cfg`, whose mirrorlist-based entries carry
  no URL, so an identity has to be derived for them.  It was read from
  `/etc/mageia-release`, whose line reads « Mageia release 11 (Cauldron)
  », with a pattern that returns whichever token comes first *in the
  string* — always the number.  `os-release` cannot tell the two apart
  either, since a cauldron announces the version it is *becoming*.
  `/etc/version`'s third field is the only thing on the system that
  names the branch:

      10 4 official
      11 0.0.5 cauldron

  Five sites answered this question independently, three of them wrong
  on a cauldron, which is why fixing them one at a time did not work.
  There is now a single authority carrying the whole cascade — branch,
  then `VERSION_ID`, then `mageia-release` for a chroot part-way through
  bootstrap — and a guard test refuses any new site that reads those
  files to reach a mirror.  Writing `/etc/version` moved next to reading
  it, so a `version-mode` switch no longer leaves the system telling one
  story while behaving another way.

  Four other readers are deliberately left alone: the orphan classifier
  wants the major for disttag comparison and returns nothing on cauldron
  on purpose, Stage 0 reads only the file's mtime, distupgrade computes
  the next release from a number, and build / image write into a chroot
  against an explicit target.

- **`urpm genmedia -v` printed a traceback after every hdlist write.**
  The debug call passed the path as a formatting argument to a message
  carrying no placeholder, so logging raised *not all arguments
  converted during string formatting* and the message was replaced by a
  stack trace.  Only the verbose output was affected; the metadata
  produced was always correct.  A guard test now walks the tree and
  refuses any logging call whose placeholder count does not match its
  arguments — a format string is just a string, so nothing else would
  have caught it.

### Packaging & Distribution

- **The spec is rpmlint-clean: 0 errors, 0 warnings, down from 17.**
  `Group` was `System/Configuration/Packaging`, which rpmlint does not
  know; `urpmi`, `rpm`, `rpmdrake` and `rpm-helper` all declare
  `System/Packaging`, and that is what urpm-ng is.  Four comments
  spelled a macro with a single `%`, which rpm expands.  The hooks
  drop-in directory is written `%{_exec_prefix}/lib` rather than
  `%{_prefix}/lib`: both expand to `/usr` and the installed path is
  unchanged, but rpmlint matches on the literal text.  `%{_libdir}`
  would be wrong — it is `/usr/lib64` here, while these rules are
  arch-independent and the code reads `/usr/lib`, as `tmpfiles.d` and
  `sysusers.d` do.

---

## [0.9.10] — 2026-09-13

Mostly a Discover release.  Updates through the graphical centre now
show a progress bar from the first byte, report their failures instead
of claiming success, and no longer kill the window they run in.
Packages can also ask for an action once the transaction is over, which
rpm's own scriptlets cannot do.

### Major Features

- **Post-operation hooks: a package can ask for an action once the
  operation is really over.**  None of rpm's own hooks can do this.
  `%post`, `%posttrans` and file triggers all run *inside* the
  transaction, so a scriptlet can neither act on the process driving it
  nor rely on the transaction having finished.  The model is APT's
  `DPkg::Post-Invoke`: actions run by the package manager once rpm has
  returned.  We diverge on one point, deliberately: no command lines,
  only a closed vocabulary of verbs, because a drop-in directory
  running as root is a privilege surface.

  Rules live in `/usr/lib/urpm/hooks.d/*.cfg` for packages and
  `/etc/urpm/hooks.d/*.cfg` for the administrator, the second masking
  the first by file name, the way tmpfiles and sysusers already work on
  Mageia.  A rule watches a capability and takes the subject of its
  action from that capability's value, so one generic rule covers every
  package: writing `Provides: restart-on-completion = my-service` in a
  spec is enough, and without a rule the capability does nothing at all
  — that is the line between declaring a need and instructing an
  action.  Reporting is the default, as `needrestart` does, since
  restarting sshd or a display manager underneath a live session is a
  proven way to break a machine; restarts are try-restart, so a service
  that was not running is never started.  Services are driven through
  Mageia's own `service` wrapper rather than `systemctl`, so the
  mechanism works whatever the init system is.

### Improvements

- **Discover draws a progress bar for updates and removals.**  Only the
  install path ever subscribed to progress signals; update and remove
  called their D-Bus method synchronously, which cannot dispatch a
  signal at all.  The per-package bars Discover draws come from
  `ItemProgress` alone, which needs a full package id, and the download
  callback only had a bare name, so nothing appeared for the whole
  download.  Scriptlets froze the package counter, so the bar looked
  hung exactly when the operation took longest, and they now get their
  own phase.  The overall percentage is computed from the resolved plan
  instead of a hardcoded half-and-half split, so an operation served
  from cache starts at zero and a removal gets the whole bar.  Speed,
  bytes remaining and per-package progress reach PackageKit at last;
  the download callback already received them and threw them away.

- **Searching a full media set is no longer unusable.**  SQLite has no
  cost estimate for a virtual table, so the planner re-ran the
  full-text query once per package of the enabled media: 61863 lookups
  for a query that asked for one.  `search('lib', 500)` never completed
  and was killed at 45 s, and now answers in 0.089 s;
  `search('firefox', 100)` goes from 1.69 s to 0.011 s.

- **Discover shows the version actually installed.**  "Is this
  installed?" was answered by package name, then handed back a *media*
  row's version under that flag, so an arbitrary old row was displayed
  as the installed one: `firefox 140.12.0 -> 153.2.0` on a machine
  running 153.1.0.  Resolving 3141 names goes from 1.6 s to 0.06 s
  along the way, one cached `rpm -qa` replacing a batch query per call.

- **Discover's Sources page is no longer empty.**  `GetRepoList` was
  implemented on neither side, so the daemon answered "not supported by
  backend" while urpm had the media in its database all along.

- **Thousands of redundant progress signals removed.**  rpm calls back
  once per cpio block: a one-package upgrade put 9800 signals on the
  bus in sixteen seconds, peaking at 3308 in a single second, nearly
  all carrying the value before them.

### Bug Fixes

- The `%post` of the PackageKit backend restarted `urpm-dbus`, which is
  the very service executing the transaction when the update comes from
  Discover.  The package decapitated itself: rpm was cut off halfway
  and the packages ordered after it were never installed.

- A failed upgrade through D-Bus reported success.  The result of the
  transaction was discarded, and a plan whose downloads had all failed
  fell into the "nothing to upgrade" branch.  Such a plan also could
  not go on to erase the obsoleted packages on its own, leaving a
  system without what was meant to replace them.

- The service ended its main loop without giving up its bus name, so
  the request Discover sends right after an upgrade reached a process
  on its way out and never got an answer.

- Installing urpm-ng killed the running Discover and stopped the
  PackageKit daemon, to make them re-read their settings.  Both made
  sense when urpm-ng was only installed from a terminal.

- The progress bar went backwards during header verification.
  PackageKit refuses a decreasing percentage and discards every later
  one, so the bar froze where it had peaked.

- Cache invalidation signals were emitted from a worker thread, where
  the API asserts and returns without emitting, so Discover kept
  redrawing stale lists.

- A double unreference on the install preview reply took a GLib
  object's refcount below zero, on every single install.

- Network isolation during builds left the loopback interface down, so
  every `%check` binding a local socket failed with an error that never
  mentions the network.

- `urpm image make --addmedia` built a command against a signature that
  had since changed, and a `file://` medium was invisible from inside
  the container.

### Packaging & Distribution

- `urpm/dbus` and `urpm/auth/polkit.py` now ship with
  `urpm-ng-packagekit-backend`, which owns the unit, the launcher and
  the bus activation file, instead of with `urpm-ng-daemon`, which
  imports neither.

- `ProtectHome=yes` removed from the D-Bus unit: a package manager runs
  rpm scriptlets as root, so sandboxing it is decorative, and this one
  made any `file://` medium under a home directory invisible to the
  service.

- New user-facing strings translated into the six supported languages
  (de, es, fr, it, nl, pt).

---

## [0.9.9] — 2026-09-09

A short bugfix release, all of it from beta-tester reports on 0.9.8.
Three figures the tool was getting wrong — a cauldron target it could
never match, an erase that claimed to free nothing, and capability
names cut in half — plus the distupgrade messages that still reached
every operator in English.

### Bug Fixes

- **`urpm distupgrade --to cauldron` refused every critical package.**
  The check looked for a release marker built as `mga` + the target's
  name, so it searched for `mgacauldron` — a tag that does not exist
  and never will, since cauldron packages are tagged `.mga11`.  The
  documented freeze form `--to cauldron:11` failed identically: the
  call site kept the identity and discarded the numeric.  Keying on
  the numeric would still have been wrong, because a cauldron
  repository ships `.mga10` and `.mga11` side by side — whatever has
  not been rebuilt keeps its previous tag, and a disttag names the
  release a package was *built for*, never the medium it came from.
  Nor is presence in the plan the right test: a package the target
  ships at the version already installed produces no action at all.
  The question is now whether each critical package will be on disk
  once the core transaction commits, and it is asked right after the
  solve instead of after the download — a refusal no longer costs
  2.2 GB.

- **`urpm erase` announced a few kilobytes for hundreds of megabytes.**
  Every removal weighed zero: an outgoing package is an *installed*
  one, and the size lookup only ever described packages coming from
  media.  Four call sites read it anyway and got zero back, silently,
  since zero is a plausible-looking number.  Beyond `urpm erase` this
  restores the « freed » figure on `upgrade` and `install`, and the
  distupgrade space estimate, whose deferred-erase term was summing
  zeros.  Verified against `rpm -q --qf %{SIZE}`: same total, to the
  byte.

- **A bracket inside a capability name was read as a version.**
  `python3dist(yt-dlp[secretstorage])[== 2026.6.9]` was cut at the
  first bracket, leaving a capability nothing provides — and every
  dependency edge through it vanished from the orphan graph.  Trailing
  groups are now peeled from the right and only while they are
  recognised; anything else is part of the name.  Measured over the 14
  synthesis files of a mga10 install: 212 984 distinct capabilities,
  12 truncated by the old split, all Python extras.

- Media whose URL carries the release as a glued prefix (`mga10`,
  `mageia9`) are no longer transposed onto a target that has no
  number.  A mirror serves `/cauldron/`, never `/mageiacauldron/`.

- The disttag parser no longer accepts a `.mgacauldron` suffix, and a
  dead `mga<identity>` term left the third-party media query.

### Documentation

- Twenty-two distupgrade strings had no translation and reached every
  operator in English whatever their locale — « Rolling back Stage 1
  media changes… » in the middle of a French run being the one testers
  kept reporting.  Now 137/137 on that path, in the six shipped
  languages: the resume and abort messages, the Stage 0 and Stage 4
  summaries, the empty-plan diagnosis, the rollback report, and the
  missing-anchor refusal.

## [0.9.8] — 2026-09-08

A distupgrade release, written almost entirely from beta-tester
reports on real mga9 → mga10 migrations: a frozen desktop, a filled
root partition, a progress bar past its own total, and figures that
announced three times what a migration actually needed.  Plus
disk-space reporting that was wrong everywhere, not only during a
migration.

### Features

- **Erases are ranked by what the running system needs.**
  Tx B runs in batches, so an erase applied at its libsolv position is
  gone from disk while later batches run — and the X server, the
  display manager and the terminal driving the upgrade may still be
  using it.  A tester's desktop froze there.  Deferring every erase to
  the last batch is not the alternative: that is what doubled the
  on-disk footprint and filled another tester's root partition.  Three
  ranks instead — not running travels at its libsolv position and
  frees space early, running but expendable (Firefox, LibreOffice)
  goes in the penultimate batch, load-bearing goes last.  The critical
  set is derived from `/proc` rather than listed: our own ancestor
  chain protects the terminal without naming it, so `su -` in a
  Konsole works like any other.  Wayland compositors resist
  derivation — they run as the session user, children of the session,
  indistinguishable from Firefox by every process attribute — so they
  are named as Provides in the manifest.

- **Every filesystem is measured before anything is downloaded.**
  Nothing checked whether `/usr` could hold a cross-release upgrade:
  the payload check sizes the download directory, `check_boot_space`
  sizes `/boot`, and rpm only notices at commit time, thousands of
  packages too late.  The filesystem carrying `/usr` and the one
  carrying the download cache get separate verdicts when they are
  separate partitions.  The payload and the footprint are never added
  together: Tx B unlinks each batch's `.rpm` as it commits, so the
  cache drains as the new files arrive and the peak is the larger of
  the two.  A recommended headroom of 10% of the installed footprint
  sits beside the estimate, never inside it.  Nothing is refused — a
  false refusal aborts an upgrade that would have worked, after the
  repositories have already been switched over, and the pre-flight
  cannot run any earlier because the plan needs the target-release
  synthesis.

- **`urpm cache flush`** drops every cached RPM payload and keeps the
  metadata.  The release-N payloads are freed automatically between
  the pre-upgrade and the target-release download; on a tight root
  that is the difference between a migration that fits and one that
  does not.

- `urpm build` runs with the network off by default.
- `--enablemedia` / `--disablemedia` per transaction.
- Relocatable download payload, with a space pre-flight.
- `--rootless` for chroot installs, with a subuid/subgid pre-flight.
- Integrity check registry, including a broken-links check.

### Bug Fixes

- **Disk-space figures were wrong across the whole CLI.**  An upgrade
  is a single libsolv step carrying only the new solvable, so the
  space its replaced version gives back appeared nowhere: 11 GB of
  apparent growth where the measured net was 4.9.  `urpm upgrade` and
  `urpm install` were affected too, not just `distupgrade`.  Download
  volume and installed footprint are now told apart, and what removals
  give back is shown.
- Progress counted rpm's implicit erases and ran past its own total;
  the bar also drew wider than the terminal and corrupted every line
  above it for the rest of a two-hour migration.
- A failed Phase A transaction stopped being treated as success, and
  failed transactions now report every error instead of the first one,
  truncated.
- A pending reboot after Phase A is detected and asked for, instead of
  mixing two glibc ABIs across one rpm transaction.
- `--abort` is refused past Tx A, where it could no longer restore
  anything; the plan is reconciled against the rpmdb on `--resume`.
- A content filter answering 200 with an HTML block page is recognised
  as such, instead of being handed to configparser.
- A missing AppStream blob is an expected absence on official media
  and no longer warns once per medium per sync.
- `urpm cache clean` looked under a path that predates the
  configurable payload directory and reported « no RPM cache found »
  on 6.1 GB of payloads.
- `--nodeps` skipped the resolver pool; `--reinstall` did not force
  past leftover state.
- rpm payload failures (`UNPACK_ERROR`) are detected instead of
  passing silently.
- `genmedia` matches `genhdlist2`'s `media_info` XML.
- AppStream `pkgname` must be the RPM name.
- Network isolation during a build needs a nested user namespace.

### Packaging & Distribution

- Bash completion offers `urpm cache flush`, and no longer offers
  `rebuild-fts`, which had no parser behind it.  A test now compares
  the completion's verb lists against argparse's subparser tree in
  both directions.
- Test media are regenerated when their inputs change, instead of
  going stale silently.

### Documentation

- The Stage 0 safety checks were never listed in `POTFILES.in`: the
  three refusals that stop a migration before it starts — `/boot` too
  small, kernel too old for the target glibc, critical package
  installed without rebooting — reached every operator in English
  whatever their locale.  Now translated.
- README and man pages document the space pre-flight in seven
  languages.
- First-pass translations for every string added since 0.9.7, in the
  six shipped languages.

## [0.9.7] — 2026-09-01

Robustness pass on the install / mkimage paths, plus the fix for
the silent-drop behaviour that spent several hours making
`urpm install` look like it was hallucinating installed packages.
Distupgrade gains a pre-reboot gate to catch the classic « bulk
urpmi + skipped reboot » scenario that used to brick machines mid-
transaction.

### Bug Fixes

- **`urpm install` silently discarded impossible requests.**
  When a requested package could not be installed (missing system
  dep, unresolved capability), libsolv's first suggested solution
  is « drop the user's install job ».  The atomic-retry loop
  applied it blindly, cmd_install printed « Nothing to do » while
  the user's request had vanished with no diagnostic.  In
  interactive mode the loop now refuses to touch a `user_explicit`
  job, propagates the problems to the caller, and prints an
  urpmi-style « The requested package(s) cannot be installed:
  <reason> » plus an optional partial-mode retry prompt.  `--auto`
  keeps the historical silent-drop for conflict resolution so
  urpmi -y semantics remain intact.

- **`urpm image make` Phase 1 skipped every scriptlet in the
  urpm-ng-core install cascade.**  `noscripts=True` was pinned
  unconditionally, so `update-alternatives` never fired for
  `gcc`/`python3`/`java` transitive deps and the finished image
  died at « gcc: command not found » on the first C build.  Flipped
  to `False` — filesystem/makedev/setup keep their own targeted
  `--noscripts` calls.

- **`podman import` was run inside a nested user namespace.**
  Wrapping both `tar` and `podman import` in a single
  `podman unshare sh -c '...'` redirected podman's rootless
  storage into an ephemeral directory the caller could not see ;
  the tag was registered nowhere, the subprocess returned 0, and
  Phase 2 died on « did not resolve to an alias ».  Split into
  `podman unshare tar | podman import` — only tar under the
  userns, import runs in the operator's normal context.

- **Operator `~/.rpmmacros` leaked into the mkimage chroot.**
  A packager whose macros redefined `%_topdir` via
  `$HOME/rpmbuild` broke the whole filesystem/shadow-utils/dbus/
  systemd scriptlet cascade at seed time.  New
  `urpm.core.userns_env.bootstrap_env` returns a hermetic env
  (whitelisted PATH/HOME/TMPDIR/LC_*/TZ/SYSTEMD_OFFLINE, opt-in
  proxy passthrough) threaded through every rpm and podman-unshare
  call in the mkimage path.

- **`urpm media discover` collapsed `noarch` siblings into their
  arch cousin.**  Short-name computation clashed on
  `core_release` — the last write won, blogdrake/mgabiz noarch
  media disappeared silently.  Noarch media now carry an arch
  suffix (`core_release_noarch`).  The `cauldron` URL segment is
  also recognised alongside numeric releases at probe time.

- **`urpm media link <name> +<server>` crashed with
  `NameError`.**  A helper (`check_server_has_media`) removed by
  the MD5-verified linking refactor was still called at one site,
  so every named-server add bombed before touching the DB.  Swap
  to the same `verify_media_match` the neighbouring
  `try_add_server` already uses.

- **`build_media_url` runtime substitution was a dormant-state
  hazard.**  Rewriting the first segment of `media.relative_path`
  with `server.url_version` at every download turned the mutable
  server cache into an authoritative rewrite layer ; a VM whose
  `url_version` was captured under one layout kept building wrong
  URLs long after the mirror had moved on.  Dropped —
  `relative_path` (written at add/discover time under « URL wins
  for release identity ») is the single source of truth.

- **`SQLITE_MISUSE` race in the container build path.**  SQLite
  opened with `check_same_thread=False` plus direct `self.conn`
  access from any caller thread bypassed the per-thread
  connection + RLock discipline the mixins already had.  Every
  `self.conn` call site across `database.py` + `db/*.py` now goes
  through `_conn_read()` / `_conn_write()`.

- **`urpm image make --release cauldron` failed on freshly-built
  urpm-ng.**  GitHub asset picker did not recognise cauldron
  target ; fixed alongside the discover-side cauldron detection.

### Features

- **Distupgrade refuses to start when a reboot is pending.**  New
  Stage 0 gate (`check_pending_reboot`) compares each load-bearing
  package's rpmdb `INSTALLTIME` to `/proc/stat`'s `btime` and
  refuses when glibc or systemd is younger than the last boot.
  Catches the « bulk urpmi + skipped reboot » scenario that used
  to mix two glibc ABIs in a single rpm transaction and brick the
  box.  Six unit tests via `boot_time` / `installed_times` seams.

- **`urpm image make --forward-proxy` / `--no-forward-proxy`.**
  Opt-in proxy forwarding for sites that can only reach Mageia
  mirrors through an outbound HTTP proxy.  Defaults to the
  `[image] forward_proxy` config key (off out of the box) so the
  chroot runs hermetic by default.

- **`urpm media update` shows the mirror that actually served each
  media.**  Removes the guesswork when a discover pass grabbed
  media from a mix of sources.

- **`urpm media discover --import-keys`.**  Auto-imports the
  media's GPG key alongside the discover pass.

- **Progress widget survives terminal resize.**  New VT100
  scroll-region implementation stays readable across resize
  events during long-running transactions (distupgrade,
  mkimage).

### Refactoring

- **Identity resolution unified over `version-mode`.**  The
  `mageia-version` config key and `distro-switch` verb are gone ;
  a single identity source drives every release-aware code path
  (media filter, cauldron/numeric probe, distupgrade target).

### Developer Experience

- **`--debug` traces every solve step in `resolve_install`.**  When
  the transaction comes back empty despite non-empty jobs, one
  line per job dumps the solvable + repo libsolv actually matched
  — makes silent-drop bugs debuggable at a glance.

---

## [0.9.6] — 2026-08-27

Hotfix release for four regressions surfaced by the 0.9.5 beta
runs — three of them on the `distupgrade` path, one on the build
side.  All are safe to apply mid-cycle.

### Bug Fixes

- **`distupgrade --resume` re-ran Stage 0 + Stage 1 on the already
  mutated DB.**  A `--resume` after a Stage 2 interruption fell
  through to the fresh entry point, replayed the Phase A preamble
  and re-transposed the media rows, which then produced a bogus
  small plan on the second solve.  Stage 1 is now idempotent
  (skips media rows already present at the target release), and
  the resume dispatcher inspects `.state.stage` to skip Phase A
  and Stage 1 when they were already applied.

- **Distupgrade Stage 2 downloads never hit LAN peers.**  The
  distupgrade downloader was instantiated without
  `target_version` / `target_arch`, so `query_peers_have` returned
  an empty availability map on every request and all traffic went
  upstream.  Both parameters are now threaded through
  `download_plan` → `download_packages` → `Downloader`.

- **Extraction sub-bar stayed grey during long transactions.**
  The Stage 3 progress dedup filter dropped the `bytes_done`
  component of each event, so INST_PROGRESS updates for big
  packages (LibreOffice, kernel) were coalesced away and the
  bottom bar never re-coloured.  The dedup key now includes
  `bytes_done`, throttled to ~30 Hz to keep the display fluid
  without flooding.  Header lines piling up between Tx B batches
  also fixed — the internal `Waiting for scriptlets…` print is
  now gated on the absence of a progress callback (the display
  already shows it).

### Packaging

- **`make install` picked up cross-release RPMs from
  `rpmbuild/RPMS`.**  The install-core / install / install-all
  find patterns now honour `%{?dist}` so a machine with mga9 +
  mga10 build artefacts on the same tree installs the current
  release only.
- **`urpm-ng-core` gained `Requires: rpm-build` and `Requires:
  bm`.**  Both are needed at runtime for `urpm build` and
  `urpm image make` respectively ; they were previously silently
  pulled by transitive dependencies and started missing on lean
  installs.

---

## [0.9.5] — 2026-08-27

> **⚠️ WARNING — the `distupgrade` feature is still young.**  Only
> use it on a machine you can afford to lose and reinstall, or on a
> machine you can snapshot and restore (VM, Clonezilla, btrfs/LVM
> snapshot…).  Every failure report makes the next version safer.

Distupgrade robustness pass.  Three independent silent-drop bugs
surfaced during real mga9→mga10 beta runs — synthesis metadata
that dropped cockpit + a few KDE apps, Tx B skipping 400+ packages
under disk pressure, and community mirrors left off the target
release — all three now diagnose cleanly and recover automatically.
New interactive orphans triage for post-distupgrade cleanup,
`--preserve-hw` on `system import`, and a full rework of the
`--custom` media add UX with auto-generated names.

### Major Features

- **Interactive orphans triage.**  `urpm autoremove --interactive`
  opens a TUI that walks through the orphans classified into
  previous-release relics, SONAME sublibs and user-facing packages
  with per-package keep/remove/skip decisions, batch shortcuts,
  filter language and a details view.  Distupgrade Stage 4 invites
  the user to run it right after a successful migration.

- **Tx B batching by 200 MB slices.**  Large distupgrade Tx B runs
  (2000+ packages) were exhausting `/var/cache/urpm/rpms` and
  triggering silent skips.  The commit / order phase now slices
  into 200 MB batches, purges each batch's RPMs after commit, and
  progresses a global counter across the slices so the display
  stays honest.

- **`--preserve-hw` on `urpm system import`.**  When importing a
  profile onto a machine with different hardware, keeps the
  target's hardware-specific packages (nvidia drivers, intel
  firmware, hardware-tied kernels) even when the source didn't
  have them.

- **Auto-generated names on `media add --custom`.**  The flag no
  longer requires positional `name` and `short_name` args ; both
  are derived from the URL (blogdrake plate URL →
  `short_name=blgrk_free`, `name=Blogdrake_Free`) via a vowel-drop
  compression rule with a mnemonic table for ambiguous hosts.
  `--name` / `--shortname` are optional overrides.

### Bug Fixes

- **File-provides silent drops in `distupgrade`.**  Mageia's
  `synthesis.hdlist.cz` omits most file-provides ; in a full DUP
  the mga9 rpmdb providers vanish and mga10 packages that
  `Require` a file path (`cockpit-system`, `elograf`, and their
  downstream `cockpit`, `cockpit-networkmanager`) become
  unresolvable and get silently ejected by libsolv.  New reactive
  rescue pass in `resolve_distupgrade` detects silent-drop
  victims, streams each target media's `files.xml.lzma` filtered
  on the missing paths, injects the missing provides on the
  matching solvables and re-solves.  Zero cost when nothing was
  dropped.

- **Community-mirror URL support.**  Version detection now
  recognises `mageia<N>` / `mga<N>` in addition to bare `<N>`,
  and parsers scan version and arch independently with a
  uniqueness guard.  Stage 1 URL transposition gained the
  `mageia<src>` → `mageia<tgt>` rewrite so a mga9 blogdrake media
  survives the migration to mga10.  `media discover` used to
  substring-match the bare version inside the URL — hitting `10`
  inside `mageia10` and losing the `mageia` prefix from every
  discovered media's `relative_path`, silently 404-ing at the
  next `media update`.  Now matches segment-wise and preserves
  the actual URL token.

- **Stage 1 mirror probe HEAD fallback.**  Some HTTP mirrors close
  the connection on directory `HEAD` requests
  (`CURLE_GOT_NOTHING`), silently orphaning perfectly reachable
  media.  Probe now falls back to a bounded `GET` (`Range: 0-0`)
  when `HEAD` returns empty, and the previously-swallowed pycurl
  exception is surfaced as a tagged
  `stage1 orphan[probe-unreachable]` warning.

- **Distupgrade robustness pass.**  `rpm-helper` anchored in Tx A
  (fixed `%pre` scriptlet race), silent-skipped packages retried
  automatically in Tx B, RPM cache purged between batches,
  `except` scope fix in the post-`execvp` path, stale
  `url_version` refresh in Stage 1 for cauldron-pinned media.

- **`urpm i --reinstall` on named packages.**  Was matching the
  RPM file path only and silently doing nothing when passed a
  package name.  Now resolves the name via the pool.

- **`urpm download --from-file` best-effort mode.**  Downloads
  what it can and reports failures instead of aborting the batch
  when some packages are unreachable.

- **`urpm history --detail` scriptlet rendering.**  `is_error`
  column crash was masking the scriptlet trace ; the detail view
  now prints the real output.

- **rpmdrake accepts the 9th progress argument.**  DBus signature
  drift crashed rpmdrake on every install progress update.

### System / Robustness

- Safe rpmdb access reworked so an interrupted `system import` no
  longer leaves the rpmdb in a partially-open state.

- Deep opt-in distupgrade diagnostics behind `--debug=distupgrade`
  for beta-tester bug reports.

### Packaging / Docs

- i18n first-pass refresh at 0.9.4 covered the ~1600 msgids of the
  distupgrade UX rework across the six shipped locales
  (de/es/fr/it/nl/pt).  A ~150-msgid delta from the 0.9.5
  additions (rescue, community URLs, orphans triage tweaks) is
  documented in the backlog for the 0.9.6 catch-up, along with
  `urpm.1` de/es/nl/pt content parity with en/fr/it.

---

## [0.9.2] — 2026-08-15

> **⚠️ WARNING — the `distupgrade` feature is very young.**  Only use
> it on a machine you can afford to lose and reinstall, or on a machine
> you can snapshot and restore (Virtual Machine, Clonezilla,
> btrfs/LVM snapshot…).  Every failure report makes the next version
> safer.

Bugfix + one new feature.  The distupgrade pipeline now handles the
mga9→mga10 kernel-desktop rename ambiguity that silently emptied the
plan in 0.9.1.  New `urpm system export` / `urpm system import` verbs
snapshot and restore a machine's package selection + media/server
catalogue via JSON.

### Major Features

- **`urpm system export` and `urpm system import`.**  Clone one
  machine's package selection + media/server catalogue onto another
  via a JSON snapshot.  Export dumps installed pkgs classified into
  explicit / dependency / buildrequires (source of truth = the flat
  files that already drive `urpm autoremove`) + a slimmed media/server
  DB dump.  Import validates the profile, backs up the current state
  to `/var/lib/urpm/system-backup-<timestamp>.json` (skippable via
  `--no-backup`), computes a three-section diff (replace by default,
  `--merge-media` to keep local extras), prompts unless `--yes`, then
  applies : servers → media → sync → install missing → remove local
  explicit extras → rewrite the reason files so future `autoremove`
  behaves the same on the target as on the source.  Names-only
  matching (no NEVRA pinning) — the importer resolves each requested
  name to the best available in its freshly-imported media set.
  `--dry-run` inspects the plan without applying.

### Bug Fixes

- **DUP rename disambiguation for kernel-desktop mga9→mga10.**
  Mageia flipped the kernel packaging convention between mga9 and
  mga10 : mga9 kernels have `Name=kernel-desktop` (short, with the
  kernel version in `Version`), mga10 kernels have
  `Name=kernel-desktop-<version>-1.mga10` (long, version-in-name).
  Each mga10 candidate still provides the unversioned capability
  `kernel-desktop`.  A mga9→mga10 distupgrade thus found no target
  with the same Name ; `DUP_ALLOW_NAMECHANGE` fell back to Provides
  matching but found N+ candidates for the same capability, and
  libsolv silently held every one — Stage 2 returned zero actions
  with no diagnostic (reported by the first beta tester).  New
  pre-solve pass in `resolve_distupgrade` scans installed pkgs and,
  when no same-Name target exists but a Provides capability is
  satisfied by two or more target candidates, pins the highest-EVR
  candidate via `SOLVER_INSTALL`.  libsolv then treats the rename as
  deterministic and the plan comes out non-empty.

---

## [0.9.1] — 2026-08-11

Bugfix release addressing two safety issues surfaced by the first
`urpm distupgrade` beta reports.

### Bug Fixes

- **Stage 2 refuses to proceed on an empty plan.**  When libsolv
  silently held every candidate (real beta case : a kernel-desktop
  hold that produced a Resolution with zero actions), Stage 4
  previously ran to completion and flagged the mga N media for
  deferred deletion — with the machine still entirely on mga N.  A
  reboot-time cleanup would then have removed every mga N repo while
  the system still needed them, bricking the machine.  A new
  `Stage2EmptyPlanError` now aborts the pipeline before Stage 3,
  prints the resolver's skipped-jobs diagnosis, and **auto-rolls back
  Stage 1** via the shared `_rollback_stage1` helper (extracted from
  `_cmd_abort` for reuse).  The DB is left bit-for-bit in the
  pre-distupgrade state ; no manual recovery step for the user.

- **libsolv silent-hold diagnostic in distupgrade solve.**
  `resolve_distupgrade` used to return `Resolution(actions=[],
  skipped=None)` on a silent hold, leaving the CLI with the useless
  `"resolver anomaly; see log for details"` message.  New
  `_diagnose_distupgrade_holdback` runs when the DUP transaction
  comes out empty : walks installed packages, finds strictly-newer
  target-repo candidates, runs a fresh targeted `SOLVER_INSTALL` solve
  on the best candidate, and captures libsolv's `Problem` list — the
  concrete reason the DUP wouldn't take it (Conflicts against an
  installed package, unsatisfied requires, etc.).  Wired to
  `Resolution.skipped` so the CLI's existing empty-plan renderer
  surfaces it verbatim.  Zero cost on the happy path (only fires when
  the transaction is empty).

---

## [0.9.0] — 2026-08-10

> **⚠️ WARNING — the `distupgrade` feature is very young.**  Only use
> it on a machine you can afford to lose and reinstall, or on a machine
> you can snapshot and restore (Virtual Machine, Clonezilla,
> btrfs/LVM snapshot…).  Do **not** run it on your daily driver without
> a fresh backup.  Every failure report makes the next version safer.

First release of the `urpm distupgrade` pipeline (mga N → N+1), full
Stage 0 → Stage 5 implementation with target auto-detection, maturity
gate, media transposition, Tx A / Tx B split, execvp handoff,
structured Stage 4 report, and post-reboot deferred cleanup.
Cross-cuts: history vocabulary overhaul, six-language i18n, docs +
man pages + bash completion refresh.

### Major Features

- **`urpm distupgrade` — mga N → N+1 migration.**
  End-to-end pipeline: Stage 0 pre-checks (clock, `--to` auto-detect,
  §591 refuse-downgrade, §592 multi-jump prompt, target maturity
  gate, Phase A live progress) → Stage 1 media swap and third-party
  transposition → Stage 2 solve + download with peer-cache splits and
  `--export-plan` for bandwidth-limited peer preload → Stage 3
  Tx A / Tx B via libsolv transitive closure + `os.execvp` handoff
  (`--yes` propagated across argv) → Stage 4 structured report (rpmnew,
  `.mga<old>` residuals, orphan media, failed scriptlets) → Stage 5
  post-boot fire-and-forget scripts.  New verbs: `urpm distupgrade`
  (with `--to`, `--yes`, `--dry-run`, `--export-plan`, `--resume`,
  `--abort`, `--continue`), `urpm recover`.  New `--distupgraded` on
  `urpm media remove` for post-hoc cleanup ; new `--from-file` on
  `urpm download` to consume a peer-preloaded plan.

- **Deferred post-reboot cleanup of old media.**  Stage 4 no longer
  synchronously purges the transposed old media rows (which on a 40k-
  package DB with 50 media cost 30+ s while the user was about to
  reboot).  Stage 4 just flips `media.disabled_by` to `pending_drop`
  and returns instantly.  A new `urpm/core/deferred_cleanup.py`
  module owns the physical purge, fcntl-serialized on
  `/run/urpm/deferred_cleanup.lock`, fired once at urpmd startup and
  on every subsequent `urpm` CLI invocation.  Post-reboot the daemon
  absorbs the wait during boot ; users don't notice.

### Improvements

- **Six-language i18n first pass** for the distupgrade user-facing
  flow — 60+ new msgids covering phase markers, Stage 2 summary +
  prompt, download callbacks, Tx A/B headers, Stage 4 report,
  maturity gate, multi-jump prompt, cleanup — translated in
  de / es / fr / it / nl / pt per project convention.
- **History status vocabulary alignment.**  New
  `history_packages.status` column with `planned` / `done` / `failed`
  / `skipped` values ; `urpm history` colours realigned to what the
  DB actually writes back (previous mismatch showed everything grey).
- **PackageAction carries `solvable_id`** for O(1) local-RPM lookup
  during resolve, replacing an O(N) per-package scan.
- **P2P download stats surfaced.**  Stage 2 forwards `peer_stats`
  (from_peers / from_upstream) into the summary dict, CLI renders
  the split like `urpm i` does.
- **AppStream: `URLError` demoted to debug** so `file://` media
  without an appstream blob fall back cleanly.
- **`urpm show` gains `--files` and `--changelog`.**
- **Container-based build chain** : shared container for multi-spec
  `urpm build`, `--exclude PKG` on `urpm image make`, CPU / mem /
  swap flags plumbed through, TMPDIR routed via workdir for large
  `podman commit`.

### Bug Fixes

- **Stage 1 : stale media survived migration.**
  `_disable_source_media` scoped to `is_official=1` so it stops
  overriding the `distupgrade_orphan` tag ; both stage-1 helpers
  dropped the `enabled=1` filter so mga N variants slurped in by
  `urpm media autoconfig` but never activated (debug, backports,
  testing, 32bit) get tagged `distupgrade` and become cleanup-eligible.
- **BuildRequires parser** now uses `rpmspec` and honours `%if`
  guards, matching the resolved deps of an actual build.
- **`urpm build` container** now propagates LANG / LC_ALL for
  correctly-translated `%description` and error messages.
- **`_resolve_version`** : URL wins for release identity (fixes edge
  case where the mirrorlist API and the media URL disagree).
- **`autoconfig_servers`** strip logic corrected — no more duplicated
  arch segments in constructed catalogue URLs.

### Packaging & Distribution

- **Schema migrations v33 → v36.**  v33 : `history.pid_running` for
  orphan-transaction detection ; v34 : `history_scriptlets` (Phase C
  scriptlet capture) ; v35 : `media.disabled_by` (Stage 1 tagging) ;
  v36 : `pkg_id` indexes on `recommends`, `suggests`, `supplements`,
  `enhances` — without them a `DELETE FROM packages` full-scans
  these tables for FK integrity.
- **`urpm-ng-packagekit-backend`** DBus JSON enriched with
  `media_name` ; RPM Group → PK Group enum mapping ; progress
  emission on install / update paths ; refresh signals for Discover
  cache invalidation.

### Documentation

- **README (EN) + six translations** : new « Distribution upgrade
  (mga N → N+1) » section covering every flag and cleanup verb.
- **QUICKSTART.md** : distupgrade quickstart with interactive default
  + `--export-plan` / `--from-file` bandwidth-friendly workflow.
- **man/{en,de,es,fr,it,nl,pt}/man1/urpm.1** : `distupgrade` and
  `recover` sub-commands ; `--distupgraded` on `media remove` ;
  `--from-file` on `download`.
- **`completion/urpm.bash`** : `distupgrade` + `recover` verbs,
  per-verb handlers (release completion on `--to`, file completion
  on `--export-plan` and `--from-file`).

---

## [0.8.7] — 2026-08-02

Bugfix release.  Fixes malformed URL construction when the mirrorlist
API returns freeze-era paths (e.g. `.../distrib/cauldron/x86_64/` for
`--release 11`), which had `urpm mkimage --release 11` 404-ing on
every mirror because the reconstructed discover URL doubled the arch
segment.

### Bug Fixes

- **`urpm mkimage --release 11` no longer builds a malformed URL.**
  During a freeze the mirrorlist API returns URLs pointing to
  `.../distrib/cauldron/x86_64/` for `--release 11`.  The previous
  code appended `/{release}/{arch}/media/` on top of the mirror's own
  path, producing `.../distrib/cauldron/x86_64/11/x86_64/media/` and
  failing every reachability check.  The mirror-side URL segment is
  now detected at server-add time (regardless of whether it matches
  the target identity) and persisted per server; URL reconstruction
  uses that segment and falls back to the release identity for legacy
  rows.

### Packaging & Distribution

- **Schema migration v31 → v32.**  Adds `server.url_version` (nullable
  TEXT).  Fully backward-compatible: existing rows keep working via a
  fallback to the release identity when the column is NULL.

---

## [0.8.6] — 2026-08-01

Bugfix release.  Restores `urpm build` on specs that declare no
BuildRequires — a legitimate case for trivial noarch packages —
that had been failing since the recent BuildRequires parser
refactor with an unhelpful `Aborted.` message.  `urpm install
--buildrequires` and `urpm download --buildrequires` now
short-circuit cleanly with a clear informational message on an
empty BR list.

### Bug Fixes

- **`urpm build` on specs without BuildRequires no longer aborts.**
  Internal `urpm install --buildrequires <spec>` now returns
  cleanly with "Spec has no BuildRequires — nothing to install."
  and exit 0 when the parser returns an empty list, instead of
  falling through to the generic install path that would print
  `Aborted.` (empty resolved-packages list) and exit 1.  Symmetric
  fix applied to `urpm download --buildrequires`.

---

## [0.8.5] — 2026-07-24

Cauldron release.  urpm-ng gains a proper release-identity model
that lets a single machine ride cauldron or a numeric stable
without the resolver confusing the two.  Ships `urpm distro-switch`
to bascule, a `--release cauldron:N` syntax for explicit numeric
targets, plus a set of build-container robustness fixes that
finally make `urpm build` a first-class replacement for mock on
Mageia hosts.

### Major Features

- **Cauldron identity + `urpm distro-switch`.**  A machine now
  carries a single release identity at a time (`cauldron`, `10`,
  `11`, …) that pins which media the resolver considers.  Media
  whose `mageia_version` doesn't match are left out of the
  candidate pool even if they stay enabled in the DB — no more
  ambiguous-media aborts on a cauldron chroot.  Switching is a
  deliberate act, exposed as a dedicated verb:
  `urpm distro-switch cauldron` / `urpm distro-switch 11` /
  `urpm distro-switch cauldron:12`.  Preflight verifies the
  target has enabled media, warns about stale media of the
  previous identity, and best-effort refreshes `system-numeric`
  via a `media.cfg` probe.  Underlying fix: `_resolve_version`
  now treats the URL as the source of truth for the release
  directory, undoing the regression where a catalogue's numeric
  version silently overwrote `cauldron` on every media served
  under `/distrib/cauldron/`.
- **`--release cauldron:N` syntax.**  `urpm image make` and
  `urpm init` accept an explicit numeric target alongside the
  cauldron identity, so a packager working offline or during a
  flip window can force the numeric that `.mgaN` release tags
  and `%mgaversion` will resolve to, without depending on the
  mirror catching up.  When omitted, the numeric is probed
  best-effort at init time and cached in `system-numeric`.
  Phase 1 mkimage seeds `/etc/mageia-release` from that value so
  images built from a mid-flip cauldron still emit `.mgaN`
  correctly at rpmbuild time.
- **`urpm build` container resource caps.**  `--build-cpus N`,
  `--build-memory SIZE`, `--full-throttle` cap CPU count and
  container RAM via `podman --cpus` / `--memory`; `--build-cpus`
  also injects `rpmbuild --define '_smp_mflags -jN'` so `%build`
  honours the cap.  Defaults leave two CPUs and two GB of RAM
  free for the host so it stays usable during heavy builds
  (firefox, thunderbird).  Swap is unbounded by default,
  matching mock's systemd-nspawn wrapper — the container can
  spill cold pages onto host swap the way mock does, which is
  what closes the gap on <16 GB hosts.  `--strict-memory`
  re-ties `--memory-swap` for CI use.
- **rpmbuild bcond passthrough.**  `--with FEATURE` and
  `--without FEATURE` on `urpm build` forward verbatim to
  rpmbuild so specs using `%bcond_with` / `%bcond_without`
  can be flipped without shelling out.

### Improvements

- **Server↔media official mesh.**  `cmd_init` now runs a
  full-mesh link between every `is_official=1` server and every
  `is_official=1` media at the end of discovery.  Mageia's
  mirror convention is that any mirror carrying
  `/distrib/<release>/<arch>/media/` also carries the full
  sub-tree at the same relative paths; discovery, however, only
  linked pairs whose catalogue lookup succeeded at that specific
  server, leaving holes whenever a mirror's catalogue timed out.
  In the field this showed up as "All servers failed" on a
  single hard 404 from one CDN clone even though other perfectly
  good mirrors were configured.  The mesh restores the
  assumption the download failover implicitly relies on.
- **Local-RPM disttag N-1 window on cauldron targets.**
  `urpm image make --urpm-ng-source local` now accepts an
  `urpm-ng-core` RPM built for the previous stable when
  targeting cauldron.  Numeric-target images stay strict (only
  `.mgaN.`).  `--allow-disttag-mismatch` bypasses the check
  entirely for the rare cross-release noarch case.
- **`urpm image make --exclude PKG`.**  Repeatable flag that
  removes PKG from the finished image via `urpm erase --force
  --keep-orphans --sync`.  Canonical case:
  `--exclude python3-zstandard` so firefox's `mach` does not
  trip on its own version pin against the system-installed one.
- **`podman commit` uses workdir as TMPDIR.**
  `Container.commit` routes `TMPDIR` through the mkimage
  workdir at both call sites (image make + image update), so
  podman's blob-staging directory doesn't spill onto a small
  `/tmp` partition during the final commit stage.  Symmetric
  with what `Container.import_from_dir` already did.
- **`urpm show --files` and `--changelog` now honoured.**  Both
  flags were registered on the argparse but silently ignored.
  `--files` uses `rpm -ql` for installed packages, parses the
  media's `files.xml.lzma` for available ones.  `--changelog`
  uses `rpm -q --changelog` for installed packages.
- **`crypto-policies` pulled into the bootstrap profile.**
  openssl on mga9 doesn't declare `Requires: crypto-policies`,
  so every openssl invocation in a fresh mga9-64 container died
  at startup.  The bootstrap profile now tugs
  `crypto-policies` + `crypto-policies-scripts` explicitly.
- **PackageKit backend polish.**  `emit_packages_from_json`
  honours the client's `INSTALLED` / `NOT_INSTALLED` filter
  (Discover no longer serves the two categories mixed together);
  `gpg-pubkey` rpmdb entries are skipped (their `arch=(none)`
  broke the PackageKit `package_id` format); download progress
  now reports bytes instead of package counts, so Discover's
  bar advances continuously.

### Bug Fixes

- **`BuildRequires:` parser respects `%if` / `%{?flag:…}` /
  macros.**  The regex-based scanner used by
  `urpm install --buildrequires` extracted every literal
  `BuildRequires:` line regardless of the surrounding
  conditional block, silently pulling packages the spec author
  had explicitly guarded away.  Real hit:
  `selinux-policy-devel` under `%if 0%{?with_selinux}` dragged
  in `python3-dnf` → `mageia-dnf-conf` → `dnf-data`, which
  itself has a broken auto-Requires and killed the transaction.
  Replaced by a delegation to `rpmspec -q --buildrequires`,
  which evaluates the spec the way rpmbuild will at build time.
  Ships a unit test that reproduces the historical bug case.
- **Ambiguous-media resolver.**  `get_accepted_versions` now
  consults the `mageia-version` pin at the top, so a cauldron
  chroot with mixed-tag media rows no longer hits the "both 11
  and cauldron media are enabled" abort.
- **`coordinator_speed` in download callbacks.**  Five
  `dl_progress` sites refused the 9th positional argument
  that `Container.download_all` had grown, so every Discover
  upgrade died with a `TypeError` mid-transaction.

### Packaging & Distribution

- Version bumped to 0.8.5 across `urpm-ng` and `rpmdrake-ng`.

### Documentation

- New `distro-switch` chapter and `--release cauldron:N`
  syntax section added to all seven READMEs (English +
  fr / de / es / it / nl / pt) and seven man pages.
- Build resource caps + bcond passthrough sections added to
  the same set.
- 42 new msgids across six `.po` files (build-cap argparse
  help, distro-switch messages, cauldron probe status,
  seed-mageia-release confirmation, exclude runtime).  Parity
  1490 msgstrs per locale.

---

## [0.8.4] — 2026-07-17

Discover / GNOME Software integration release.  urpm-ng ships
AppStream metainfo, the PackageKit backend gains cache-refresh
signals, accurate progress reporting, an rpmdb fast path for
`GetFiles`, and correct RPM-Group → PK-enum mapping.  The
AppStream catalog now scans `files.xml` for
`/usr/share/applications` so libreoffice and other lib-prefixed
apps finally show up.  A three-tier zstd decompression fallback
(cext → cffi → `zstdcat`) makes urpm survive a `lib64zstd1` ABI
bump without a matching `python3-zstandard` rebuild.

### Major Features

- **AppStream metainfo shipped.**  Five metainfo files land in
  the right sub-packages so Discover and GNOME Software surface
  our components: `rpmdrake-ng` (desktop-application),
  `urpm-ng-core` (console-application), `urpm-ng-daemon`
  (service, launchable `urpmd.service`),
  `urpm-ng-packagekit-backend` (addon of PackageKit),
  `urpm-ng-appstream` (addon of AppStream).  All six languages
  get name / summary / description translations; a shared
  128×128 icon lands under `hicolor/` via `-core`.  All five
  files pass `appstreamcli validate --no-net`.
- **Scan-based AppStream catalog generation.**  Selects
  packages for the mageia-urpm catalog by scanning each
  media's `files.xml.lzma` for
  `/usr/share/applications/*.desktop` or `metainfo/appdata`
  XML, instead of the previous name / group heuristic that
  dropped every package starting with `lib` (libreoffice-*,
  librecad…).  Two-pass `xzgrep + awk` pipeline returns ~2200
  candidates in under a second on `core.release`; result
  cached per media in a new `appstream_scan_cache` table keyed
  on `(mtime, size)` of the `.lzma`.  Ships with 17 new unit
  tests.

### Improvements

- **PackageKit backend — Discover UX overhaul.**  Write paths
  now emit `installed_db_changed` / `updates_changed` /
  `repo_list_changed` at the end of each successful
  install / remove / upgrade / refresh, so Discover no longer
  serves its pre-transaction cache after the operation lands.
  The `package_id` `data` field carries the actual repository
  origin (or `installed`) instead of a hardcoded `urpm`,
  restoring the installed / available split and AppStream
  matching.  A new `rpm_group_to_pk_enum()` maps the RPM Group
  tag to the closest `PkGroupEnum`, so categories in Discover
  finally populate instead of being all-Other.  D-Bus payloads
  now include `media_name`, batch-resolved in a single SQL
  round-trip.
- **`GetPackageFiles` fast path via rpmdb.**  Tries `rpm -ql
  <name>` before scanning the media `files.xml.lzma`.
  Measurement on grisbi post-install: 815 ms → 12 ms,
  0 → 572 files.  The lzma scan stays as fallback for packages
  that are not installed.
- **Progress reporting matches actual state on
  install / upgrade / erase.**  D-Bus write paths switched
  from `full_sync=True` to `full_sync=False`: the bar tracks
  extraction, post-install triggers run in the background via
  urpmd.  Discover's bar no longer sits at 100 % for several
  seconds after the payload lands.
- **`RefreshMetadata` no longer forces a full re-download.**
  Switched the D-Bus method from `sync_all_media(force=True)`
  to `force=False` (`If-Modified-Since` HEAD).  Discover's
  periodic `RefreshCache` drops from ~17 s to ~3 s and stops
  blocking the UI.  The `pkexec-refresh` path
  (`urpm media update --force`) is unaffected.
- **Robust zstd decompression on ABI breaks.**
  `_ZstdWrapper` tries the cext first (fastest), then
  re-imports with `PYTHON_ZSTANDARD_IMPORT_POLICY=cffi`
  (survives any `lib64zstd1` ABI change), then falls back to
  a `zstdcat` subprocess.  `check_dependencies` exercises the
  full chain and surfaces the actual `ImportError` string when
  everything fails, so the next packaging break doesn't
  wrongly point at urpm.

### Bug Fixes

- **Permissions on `/var/lib/urpm/medias/*/media_info/`.**
  `shutil.move` from a `NamedTemporaryFile` carries `0o600`
  and `shutil.copy2` preserves the source mode; both left the
  media metadata unreadable outside root, breaking
  unprivileged `urpm f`, AppStream generation, and any client
  reading the media metadata.  Explicit `chmod` after each
  move / copy on `files.xml.lzma`, `synthesis.hdlist.cz`,
  `hdlist.cz` and `MD5SUM`, plus `0755` on the `media_info`
  directory itself.
- **Services restart on upgrade.**  `%post daemon` and `%post
  packagekit-backend` only ran `systemctl daemon-reload`, so
  after an upgrade the previous urpmd / urpm-dbus / packagekit
  processes kept serving the pre-upgrade Python code.  Added
  `systemctl try-restart <svc>` in both scriptlets, gated on
  `$1 -ge 2` so fresh installs are not disturbed.

### Packaging & Distribution

- Version bumped to 0.8.4 across `urpm-ng` and `rpmdrake-ng`.
- `Recommends: python3-cffi` and `Requires: zstd` added to
  `-core` to back the zstd fallback chain.  `zstd` is
  `Requires:` (not `Recommends:`) because `zstdcat` is the
  last-resort subprocess when both cext and cffi fail.
- Shared `urpm-ng.svg` / `.png` icon installed into
  `hicolor/{scalable,128x128}/apps/` via `-core`.

### Documentation

- All six languages (fr / de / es / it / nl / pt) refreshed
  for the new metainfo strings.

---

## [0.8.3] — 2026-07-12

Focus release on the daily-use surface.  `urpm build` chains
multi-spec runs in a single container, LocalRPM installation is
O(1) instead of scanning the whole pool, the "not enough mirrors"
warning stops shouting at admins who configured their own setup,
and the test suite runs 5× faster after mirror auto-discovery is
inhibited off-network.

### Major Features

- **Shared-container multi-spec build** — `urpm build spec1
  spec2 ...` now instantiates a single container for the whole
  run.  Shared setup (`urpm media update`, `urpm upgrade`,
  `rpm-build` install) executes once; each spec then compiles
  inside its own `/root/<pkg>` topdir, and the RPMs produced by
  an earlier spec are re-injected as a local media so a later
  spec whose BuildRequires depend on them picks them up via the
  resolver.  Two new flags cover the failure and cleanup cases:
  `--stop-on-fail` aborts the chain at the first failing spec
  instead of trying the remaining ones; `--rollback-between-
  builds` / `--rbb` rewinds per-spec BuildRequires between builds
  while keeping the shared setup.  `--parallel N` is kept for
  isolated multi-container experiments.
- **`urpm upgrade --with-suggests` finally wired.**  The flag
  was parsed but never consumed on the upgrade path.  Extracted
  the iterative resolution into `cli/helpers/suggests.py`
  (dropping ~185 lines of duplicated `PackageAction`
  construction) and hooked it into both `install.py` and
  `upgrade.py`.

### Improvements

- **LocalRPM install pipeline — O(N) → O(1).**  `PackageAction`
  now carries a `solvable_id`, populated at every construction
  site.  `operations.build_download_items` resolves LocalRPM
  paths via a proper index instead of scanning the whole
  `_solvable_to_pkg` dict on every action.  Historical impact
  grew with the pool size — measurable already at ~20 local
  RPMs, painful (tens of seconds) at 2000 (build-system-in-
  container scenarios).  The defensive fallback stays but now
  emits a loud orange warning when it fires, so a broken
  `solvable_id` chain surfaces instead of silently degrading.
- **`depends` / `rdepends` orthogonalised.**  `--tree` now
  controls format, `--all` controls scope; combining them yields
  an unlimited-depth tree (previously inconsistent between the
  two commands — one gave a flat list, the other a tree).
  `rdepends` default depth aligned to 5 (was 3); a header prints
  the active depth so users know how to raise it.
  `--hide-uninstalled` now also applies inside `depends --tree`.
- **`rdepends` performance rewrite.**  Full pool rdeps map is
  built once instead of scanned per package.  `rdepends --all
  openssl` returns 18074 rdeps in 2.7 s (was minutes-or-worse
  on a heavy cauldron pool).  BFS switched to a deque with
  visited-at-enqueue so cyclic ancestors no longer inflate the
  queue.
- **Container locale propagation for `urpm build`.**  `LANGUAGE`
  is now forwarded verbatim from the host instead of being
  derived from a single code out of `LANG` — a bilingual
  `en_US:fr_FR:fr` no longer loses its fallback chain in the
  container.  `C.UTF-8` availability is probed once per
  container (cached); mga9-minimal images now fall back to
  `LC_ALL=C` instead of spamming "Setting locale failed" from
  every perl spec-helper.

### Bug Fixes

- **"Not enough mirrors" warning silenced when
  `[server] auto_add = false`.**  The admin has made a
  deliberate choice; the CLI now shows a factual dim line
  ("Not adding servers to reach N (auto_add disabled)")
  instead of the anxious warning.
- **Multi-version dialog under `--prefer` sorts RPM-style.**
  `sorted()` on version strings gave `"5.10" < "5.9"` under
  lex sort.  Wrapped with `cmp_to_key(rpm.labelCompare)` on
  that call site; the broader helper refactor is captured in
  `doc/TODO_RPM_VERSION_HELPER.md` for the 0.9.x cycle (four
  other latent sort sites still use lex on `epoch:version`
  keys).
- **SRPMS URL on `urpm media add` gets a dedicated hint.**  The
  official parser rightly rejects `.../SRPMS/...` URLs (no
  arch segment), but the generic "URL not recognized" message
  sent users hunting for a formatting bug.  Now detects the
  `/SRPMS/` segment and explains that SRPMS are sources, not
  installable binary media, with a pointer to `--custom` for
  the mirroring use case.
- **Test suite: mirror auto-discovery inhibited.**  A new
  `URPM_SKIP_MIRROR_DISCOVERY=1` env var short-circuits
  `ensure_minimum_servers` before any network work; a pytest
  autouse fixture sets it for every test.  Full suite drops
  from ~32 min to under 6 min because the offline mirrorlist
  retries are gone.

### Packaging & Distribution

- Version bumped to 0.8.3 across `urpm-ng` and `rpmdrake-ng`.
- `install_recommends` config comment reworded to a self-
  contained description; the cross-manager reference is gone.

### Documentation

- Man page updated with the chained build mode and the new
  flags.
- READMEs (en + fr / de / es / it / nl / pt) list the new
  build flags in their Options tables; English gets the full
  descriptive paragraph and worked examples.
- `doc/TODO_LOCAL_RPM_INDEX.md` captures the LocalRPM audit
  that led to the O(1) rewrite (kept as a reference for the
  0.9.x resilient-install chantier).
- `doc/TODO_RPM_VERSION_HELPER.md` captures the wider
  version-sort refactor deferred to 0.9.x.
- `doc/TODO_BUILD_MULTI_IMAGE_DASHBOARD.md` captures the
  long-term multi-image + dashboard vision for `urpm build`.
- Full i18n refresh: 1442 messages translated across the six
  languages; 0 untranslated, 0 fuzzy.

---

## [0.8.2] — 2026-07-11

Mkimage tightening pass.  Cross-version chroots (mga9 built from a
mga10 host) work, the `-minimal` image drops from ~1 GB to ~380 MB,
and the whole pipeline runs cleanly rootless.  Under the hood a
critical `PackageDatabase.close()` leak that was shipping ~90 MB
of stale SQLite WAL in every image is fixed, and `urpm install
--nodeps` finally behaves like `rpm -i --nodeps` has since
forever.  `urpm-ng-core` inclusion in fresh images is rewritten
around an explicit four-rule matrix (local / media / github /
auto) with source-override flags.

### Major Features

- **Mkimage cross-version chroot** — `urpm mkimage --release 9`
  from a mga10 host used to blow up at stage 0 with "Package not
  found" because every `get_package` query filtered by the host
  release.  `cmd_init` now pins `mageia-version` into the chroot
  DB's own config; `_get_accepted_versions` honours that pin over
  auto-detect and the host os-release fallback.
- **`urpm-ng-core` inclusion — 4-rule matrix** — explicit decision
  tree deterministic across `urpm image make` and `urpm image
  update`: (1) local match + no target media → local, (2) local
  matches + target media + local newer → prompt (auto keeps
  media), (3) host media covers target arch+release → replicate
  into the container, (4) otherwise → GitHub Releases.  Two new
  flags override the waterfall: `--urpm-ng-source={auto,local,
  media,github}` and `--urpm-ng-core=<path>`.  Media reachability
  is now HEAD-probed against `media_info/media.cfg` before rule 3
  fires, so a third-party repo that publishes mga10/x86_64 but
  nothing for mga9/aarch64 falls through to github instead of
  shipping a doomed media into the container.
- **`-minimal` image size divided by ~2.5** — several cumulative
  wins land together: `basesystem-minimal` → `basesystem-minimal-
  core` in the bootstrap profile (drops cronie / logrotate /
  initscripts / kbd / kmod / iproute2 / binutils via file /
  ncurses full, ~30 MB); `urpm/dbus/` + `urpm/auth/polkit.py`
  moved out of `-core` into `-daemon` so headless containers no
  longer pay for polkit + typelib(Polkit) they never load
  (~10 MB); every file under `/var/lib/urpm/medias/` flushed
  before commit (packages.db alone drives the solver, ~150 MB);
  stage-0 `setup` seed via `--noscripts --nodeps` before
  filesystem, so glibc's Lua `%preinstall` finds `/etc/passwd`
  and `/etc/group` posed and doesn't emit cross-package group
  lookup warnings; SQLite databases compacted at commit
  (`wal_checkpoint(TRUNCATE)` + `journal_mode=DELETE` + `VACUUM`;
  ~90 MB WAL alone); `podman commit --squash` on `urpm image
  update` so successive updates don't snowball the on-disk
  footprint.

### Improvements

- `urpm install --nodeps` now works standalone.  The previous
  guard rejected it outside `--download-only` but the underlying
  implementation already knew how to build the action list
  without a solver pass, mirroring `rpm -i --nodeps`.  Guard
  gone; a warning informs the operator that dep resolution was
  skipped.
- New `urpm install --no-readme` flag surfaces the internal
  `args.no_readme` toggle so `urpm image update` and phase 2 of
  `urpm mkimage` can suppress the "package X's lesspipe.sh is
  available" post-install noise without going through
  argparse.Namespace kludges.  Detection is dynamic on older
  `urpm-ng-core` inside containers (mgabiz mga9 still ships
  `urpm-ng-core-0.8.1-1.mga9`, which predates the flag).
- Phase-1 stderr silencer — benign `rpm` and systemd-sysusers
  messages that fire during `setup` extraction and basesystem
  install (`failed to open /etc/group for id/name lookup`,
  `Creating group X`, `/proc/ is not mounted`, `systemd.catalog:
  No such file`) are filtered behind an `URPM_MKIMAGE_SILENCE=1`
  env var, scoped to phase 1 only.  `urpm install` outside
  mkimage is unaffected.

### Bug Fixes

- **`PackageDatabase.close()` leaked worker-thread connections.**
  The main-thread close only released one connection; every
  connection created by `ThreadPoolExecutor` workers (download,
  resolver, import) stayed open until process exit.  In mkimage
  that left ~13 fd on `packages.db{,-wal,-shm}` at cleanup time,
  which blocked the WAL checkpoint and shipped ~90 MB of stale
  WAL in every committed image.  Fixed by tracking every
  connection in a lock-guarded list and closing them all in
  `close()`.
- `cmd_media_update` honours `args.allow_no_root` for its
  `require_privileges` guard AND skips the `/run/urpm/`
  sync_lock in the same path — the lock file lives on the host,
  is unwritable from rootless podman-unshare, and the mkimage
  pipeline is single-threaded anyway.
- `cmd_media_update` in "update all media" mode was missing
  `urpm_root=` on its `sync_all_media` call (the single-media
  branch had it); sync tried to write synthesis under the host's
  `/var/lib/urpm/` and hit EACCES.  Now propagated.
- `cmd_media_discover` honours `args.allow_no_root` too, so the
  mkimage stage that replicates the host's mgabiz media into a
  fresh chroot can run rootless.
- `_detect_host_source` used to preserve the host's own sub-repo
  suffix (e.g. `urpm/release`) when rebuilding the target URL,
  so `cmd_media_discover` ended up asking for
  `.../media/urpm/release/media_info/media.cfg` — a 404 because
  the real manifest sits one level up.  Rebuild from scratch
  using target release + arch.
- `container.commit(squash=True)` used `--squash-all`, a flag
  that exists on `podman build` but not on `podman commit` —
  every `urpm image update` aborted with "unknown flag" on
  recent podman.  Now uses `--squash`.
- `podman exec` in `container.exec_stream` allocates a
  pseudo-TTY (`-t`) when the host stdout is a terminal, so
  programs run inside the container inherit the real terminal
  width via TIOCGWINSZ instead of drawing truncated progress
  bars at the runtime's 80-column fallback.  Piped or
  redirected stdout still runs without `-t` to keep
  `urpm build 2>&1 | tee log` and CI paths working.

### Packaging

- `urpm-ng-daemon` now declares strict `Requires: polkit` and
  `python3-gobject`, since `urpm/dbus/` + `urpm/auth/polkit.py`
  moved there from `urpm-ng-core`.
- Bootstrap and minimal profiles (`data/profiles/*.yaml`)
  switched to `basesystem-minimal-core`.

### Documentation

- New `doc/TODO_OPTIMIZE_CONTAINER_SIZE.md` in the parent repo
  captures the container-size playbook: what worked this cycle,
  what remains (Recommends-off at the solver level,
  `containersystem-minimal` upstream package, file-level
  stripping à la buildah), and the roof set by python-stdlib +
  glibc + icu when `urpm-ng-core` is kept in the image.

---

## [0.8.1] — 2026-07-04

First 0.8.x tag.  Ships the `genmedia` subsystem, a from-scratch
rewrite of the media-creation pipeline unified behind a single
primitive with four hard invariants, and a mkimage bootstrap that
finally delegates chroot setup to the Mageia packages themselves
(`filesystem`, `setup`, `basesystem-minimal`) instead of
hand-rolling the FHS layout.  Six translation catalogues reach
100%.

### Major Features

- **`urpm genmedia`** — regenerate full media metadata (hdlist.cz,
  synthesis.hdlist.cz, files.xml.lzma, info.xml.lzma,
  changelog.xml.lzma, MD5SUM) from a directory of RPMs. Packaged
  separately as `urpm-ng-genmedia` to keep the base client lean.
  Idempotent: a second run detects an unchanged tree and re-scans
  only new / removed / touched RPMs.  Documented in the `urpm(1)`
  man page for all seven locales.
- **AppStream extraction** — picks up the `metainfo.xml` shipped
  by upstream applications, falls back to a minimal component
  derived from RPM header fields when missing, structurally
  filters out packages whose content is entirely non-user-facing
  (devel headers, debug symbols, static libs, pure runtime
  libraries) so they no longer pollute GNOME Software / Discover
  under a generic `System` category.
- **Media pipeline refactor** — new `upsert_media_tree` primitive
  in `urpm/core/media_pipeline.py` is the single canonical entry
  point for every command that creates a media row (`init`,
  `media add`, `media discover`, `media autoconfig`, `media
  import`). Four invariants enforced: (a) no orphan media,
  (b) no ugly `mga9-core-release`-style names, (c) no `unknown`
  placeholders, (d) no legacy `add_media_legacy` fallback path.
  45 `MIRRORLIST` entries from a typical `urpmi.cfg`
  (Debug/Testing/Backports/32bit) used to be silently dropped on
  `urpm media import`; they now import as pending media and get
  server links from a subsequent `urpm server autoconfig`, which
  HEAD-probes every media against every candidate mirror,
  disabled ones included.
- **`urpm mkimage` — chroot bootstrap delegated to RPM helpers**
  — Phase 1 no longer pre-creates the FHS layout, UsrMove
  symlinks or `/etc/passwd` system-account entries by hand.
  `filesystem` is installed first with scriptlets active (its
  pure-Lua `%pretrans` lays down `/usr/{bin,sbin,lib,lib64}` and
  the UsrMove symlinks); `setup` ships `/etc/passwd/group/shadow`
  via `%files`; only `makedev` keeps `--noscripts` because its
  shell `%posttrans` needs a populated chroot.

### Improvements

- `urpm download --show-all` and `urpm media remove --all`
  (`ae89031`) — the download flag lifts the 20-row truncation
  the parser already advertised but the code ignored;
  `media remove --all` bulk-removes with a refuse-by-default
  `[y/N]` confirmation (`-y`/`--auto` skips it), and cascades
  orphan servers (no media left) in the same pass.
- **Disabled-media availability probe** — after `urpm init` and
  `urpm media import`, every disabled media is HEAD-probed
  against every mirror it is linked to (one worker per server,
  sequential intra-server to stay respectful with per-mirror
  load).  Report is compact: `N/N covered by at least one
  mirror`, with explicit lines for partial-coverage and orphan
  media.
- **Six translation catalogues (fr/de/es/it/nl/pt) hit 100%** —
  message extraction now catches sources outside `POTFILES.in`
  that had been silently skipping the `.pot` build.
- `TransactionQueue._script_error_packages` is initialised in
  `__init__`, so a scriptlet error callback firing via the
  userns child path no longer crashes rpm's Python callback
  with `FATAL ERROR: python callback ??? failed, aborting!`.

### Bug Fixes

- `urpm media import` no longer silently drops the 45
  mirrorlist-based entries of a typical `urpmi.cfg` (`16378db`).
- The child `podman unshare python3 -c ...` used by
  `TransactionQueue` scrubs `sys.path[0]` before importing urpm
  — a source checkout at CWD can no longer shadow the
  RPM-installed package during `urpm image make` (`79d2c76`).
- `extract_from_rpm` opens the real RPM file path (not the
  `cache_dir / basename` it formerly used), so RPMs that ship
  an embedded `metainfo.xml` actually have their content
  extracted (`52fa8ad`).
- The scanner no longer pre-escapes `license`, `url`,
  `sourcerpm` and changelog fields — the writer in `files_xml`
  already handles escaping, the double pass was producing
  `&amp;amp;` for any URL containing an ampersand (`ec06bd0`).
- `AppStreamManager` filters non-user-facing packages
  structurally instead of emitting a fallback `System`
  component (`1eb8c3b`).
- `pytest -n auto` no longer races on `/var/lib/rpm`: tests set
  up their own tmpdir-scoped rpmdb (`5194678`).

### Packaging & Distribution

- The RPM `%install` post-processes the auto-generated `urpm` /
  `urpmd` / `urpm-dbus-service` wrappers to normalise the shebang
  to `#! /usr/bin/python3 -s` and insert an explicit
  `sys.path[0]` CWD scrub — equivalent to what Python 3.11+
  `-P` does, but works on mga9's Python 3.10 too (`ea7bc3e`).
- Test isolation: rpmdb writes moved to per-test tmpdirs — the
  suite now runs in parallel without races (`5194678`,
  `aca26ca`).
- DNF references purged from the documentation, source comments,
  and translatable strings — the Mageia ecosystem stands on its
  own vocabulary (`44810da`).

### Documentation

- `CONTRIBUTING.md` added in seven languages (`dcd2870`).
- Man pages document `urpm genmedia` in all seven locales
  (`a9a7da3`).
- `FEATURES.md` split off from `CHANGELOG.md` (`c25b3e1`) so
  this file stays release-focused; the cumulative feature
  catalogue lives in [`FEATURES.md`](FEATURES.md).
- `README.md` adds a `Media generation (urpm genmedia)` section
  and documents the new `--show-all` / `--all` flags.
- `doc/ROADMAP.md` lists genmedia under the shipped features.
- `doc/TESTING.md` aligns with the actual `urpm/tests/` layout
  and gives an honest assessment of remaining coverage gaps.
- `doc/TODO_DASHBOARD.md` is now an index into the thematic
  TODO files instead of a duplicated tracker.

**Full Changelog**: https://github.com/pvi-github/urpm-ng/compare/0.7.15...0.8.1

---

## [0.7.15] — 2026-06-12

Mirror handling grows teeth: corrupt cached RPMs retry across distinct
mirrors, signature failures quarantine the offending mirror, and a
sliding-window reputation score reorders the pool.  Media display
names stop showing `mga10-common_release` artefacts.  The install /
upgrade / download stack gets a deep modernisation pass.  `urpm build`
adds `--subrel` and `--rpmmacros` for third-party builders.

### Major Features

- **Trustworthy mirror pipeline** (bug #3, full plan: iterations A + B)
  - Cached RPMs that fail signature or structural verification retry
    across up to `[download] max_retries` (default 3) distinct mirrors,
    with a cheap preflight (size + 4-byte RPM magic) catching empty
    bodies and HTML-error-pages-served-as-RPM before rpmlib.
  - Signature failures auto-blacklist the serving server; reactivation
    requires explicit `urpm server unblacklist` after manual GPG /
    source verification — no time-based auto-unblock.
  - Sliding 24h reputation score (baseline 100) drains on corrupt
    bodies, HTTP 4xx/5xx, network errors and slow transfers; the
    mirror selector orders the pool by score without excluding outright.
  - `cache_files.served_by_server_id` provenance survives restarts:
    the retry loop excludes the bad mirror on the FIRST attempt.
  - New CLI: `urpm server status` / `unblacklist` / `ack-blacklist`;
    `server list` flags blacklisted servers in red.
  - Persistent red banner at install / upgrade / media-update entry
    naming every unacknowledged blacklist, with reactivation
    instructions.
  - Schema v29 → v30; ~50 new tests covering migration, scoring,
    blacklist lifecycle, provenance routing and the preflight loop.

- **Daemon scheduler** — opt-out knobs for automatic media traffic
  - Five new `[daemon]` options: `auto_update_metadata`,
    `auto_predownload`, `auto_replication`,
    `auto_fetch_server_dates`, `metadata_interval`.
  - Manual `urpm media update` is unaffected by any knob.

- **`urpm build`** — `--subrel` and `--rpmmacros` for third-party
  builders
  - `--subrel TAG` injects `%subrel TAG` so Mageia `%mkrel`-using specs
    produce `NAME-VERSION-RELEASE.TAG.DIST.ARCH.rpm`.
  - `--rpmmacros FILE` drops FILE as `/root/.rpmmacros` inside the
    build container to override `%packager` / `%vendor` / `%dist`
    without touching the spec.

### Improvements

- **Modernised install / download / resilient_install stack**:
  unified `InstallResult` / `ResilientInstallResult`,
  `retry_failed_downloads` honours `exclude_server_ids`, `cmd_download`
  shares `ops.build_download_items`, typed `DownloadError` /
  `DownloadErrorKind` replaces `error.startswith("HTTP")`
  discrimination, six `except Exception: pass` blocks now log at
  WARNING.  Drops the string-match signature detection in
  `Installer.install` in favour of a clean two-pass install.
- **Shared post-resolution transaction pipeline**: extracted
  `run_install_transaction` covering SIGINT, `InstallLock`,
  progress, resilient install, classification, scriptlets, restart
  advice and `mark_dependencies`; cmd_install and cmd_upgrade lose
  ~120 lines of duplication.
- **Test suite hygiene**: `test_download_progress_samples_and_speed`
  deflaked with a deterministic `time.time` monkeypatch; four
  drifted assertions repaired (locale pinning, `urpm find`
  classification, `system_arch` patching).

### Bug Fixes

- **Human-readable media display names end-to-end**:
  `urpm media discover` no longer rewrites the upstream `name=`
  field as `f"mga{version}-{short_name}"`; one-shot rename of
  databases poisoned by the pre-3fafe62 discover via a self-deleting
  `/var/lib/urpm/pending-name-cleanup.list` queue; cleanup hook
  runs through a new `read_only=True` kwarg on `PackageDatabase`
  to avoid contention with running urpmd.
- **`urpm media add --name FOO`** honoured on official-layout URLs
  (URL-derived label no longer silently wins); explicit `--name`
  collisions raise a clear error instead of auto-suffixing.

### Packaging & Distribution

- Translated man pages refreshed for the new `urpm build` flags in
  six locales (de / es / fr / it / nl / pt) with matching `.po`
  files; README and English man page updated in lockstep.

**Full Changelog**: https://github.com/pvi-github/urpm-ng/compare/0.7.14...0.7.15

---

## [0.7.14] and earlier — historical

Earlier release notes were published on GitHub Releases.  Their content
should be reimported here over time.  Until then, see the canonical
sources:

- [0.7.14 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.14)
- [0.7.13 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.13)
- [0.7.12 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.12)
- [0.7.11 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.11)
- [0.7.10 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.10)
- [0.7.9 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.9)
- [0.7.8 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.8)
- [0.7.7 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.7)
- [0.7.6 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.6)
- [0.7.5 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.5)
- [0.7.4 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.4)
- [0.7.3 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.3)
- [0.7.2 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.2)
- [0.7.1 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.1)
- [0.7.0 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.7.0)
- [0.6.1 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.6.1)
- [0.6.0 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.6.0)
- [0.5.0 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.5.0)
- [0.4.1 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.4.1)
- [0.3.3 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.3.3)
- [0.3.2 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.3.2)
- [0.3.1 release](https://github.com/pvi-github/urpm-ng/releases/tag/0.3.1)
